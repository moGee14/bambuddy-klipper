"""Moonraker (Klipper) client.

Mirrors the subset of ``BambuMQTTClient``'s surface that ``PrinterManager``
uses (``connect``/``disconnect``/``state``/start/stop/pause/resume), so a
Klipper printer can later be registered next to Bambu printers.

Transport is plain HTTP polling of ``/printer/objects/query``: one request
per cycle, no WebSocket state to recover after a Wi-Fi drop on the printer
AP. The poll loop runs in a daemon thread because ``PrinterManager`` treats
clients as synchronous objects with callbacks.

Moonraker API reference: https://moonraker.readthedocs.io/en/latest/web_api/
"""

from __future__ import annotations

import logging
import threading
from urllib.parse import quote
from collections.abc import Callable
from pathlib import Path

import httpx

from backend.app.services.bambu_mqtt import PrinterState
from backend.app.services.moonraker import features as kfeatures
from backend.app.services.moonraker import qidi
from backend.app.services.printer_backend import BackendCapabilities, FilamentUnit

logger = logging.getLogger(__name__)

# Klipper ``print_stats.state`` -> Bambu ``gcode_state`` vocabulary, so the
# rest of Bambuddy (queue, archive, notifications) needs no Klipper special case.
_STATE_MAP = {
    "standby": "IDLE",
    "printing": "RUNNING",
    "paused": "PAUSE",
    "complete": "FINISH",
    "error": "FAILED",
    "cancelled": "IDLE",
}

# Objects requested per poll. Missing objects (e.g. no heated bed) are simply
# absent from the reply; the parser tolerates that.
_QUERY_OBJECTS = "print_stats&display_status&virtual_sdcard&extruder&heater_bed&toolhead&gcode_move&exclude_object&fan"


class MoonrakerError(RuntimeError):
    """Moonraker rejected a request or could not be reached."""


class UnsupportedOperation(AttributeError, NotImplementedError):
    """A Bambu-only feature (AMS, chamber light, HMS, ...) was requested from a Klipper printer.

    Also an ``AttributeError`` on purpose: ``getattr(client, "name", default)`` keeps working
    for code that probes optional Bambu features, while the API layer maps the exception
    to HTTP 501 instead of an unhandled 500.
    """


def _error_text(resp: httpx.Response) -> str:
    """Klipper's message from a Moonraker error body ({"error": {"message": ...}}), else the raw body."""
    try:
        err = resp.json().get("error")
        message = err.get("message") if isinstance(err, dict) else err
        if message:
            # Moonraker wraps Klipper errors as "Error: Must home axis first: 0.000"; drop the prefix.
            return str(message).removeprefix("Error: ").strip()
    except (ValueError, AttributeError):
        pass
    return f"HTTP {resp.status_code}: {resp.text[:200]}"


class MoonrakerClient:
    # Plain G-code upload/start; filament systems are vendor add-ons still to be mapped.
    capabilities = BackendCapabilities(camera=False, filament_units=True, project_files=False)

    def __init__(
        self,
        host: str,
        port: int = 7125,
        api_key: str | None = None,
        *,
        poll_interval: float = 2.0,
        timeout: float = 10.0,
        on_state_change: Callable[[PrinterState], None] | None = None,
        on_print_start: Callable[[dict], None] | None = None,
        on_print_complete: Callable[[dict], None] | None = None,
        transport: httpx.BaseTransport | None = None,
        light_object: str | None = None,
        on_plate_occupied: Callable[[str], None] | None = None,
    ):
        self.base_url = f"http://{host}:{port}"
        self._light_override = light_object or None
        # Message of the last failed Moonraker call (Klipper's own wording, e.g. "Must home axis first")
        self.last_error: str | None = None
        # Raw print_stats.state as Klipper names it ("standby", "printing", "complete", "cancelled", ...).
        # Unlike the mapped state this keeps "cancelled" apart from "standby". None = not seen yet.
        self.raw_state: str | None = None
        # Called (with a reason) whenever a part may be on the build plate; see _check_plate_occupied.
        self._on_plate_occupied = on_plate_occupied
        # Whether the light object has a white channel (RGBW); None until its colour data was seen
        self._light_white: bool | None = None
        self._features: kfeatures.KlipperFeatures | None = None  # detected on first successful poll
        self._names_by_id: dict[int, str] = {}  # skip-object ids -> Klipper object names
        self.poll_interval = poll_interval
        self.state = PrinterState(ftp_supported=False)
        self._on_state_change = on_state_change
        self._on_print_start = on_print_start
        self._on_print_complete = on_print_complete
        headers = {"X-Api-Key": api_key} if api_key else {}
        # ``transport`` is injectable so tests run without a network.
        self._http = httpx.Client(base_url=self.base_url, headers=headers, timeout=timeout, transport=transport)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ lifecycle

    def connect(self) -> None:
        """Start the poll thread (idempotent)."""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"moonraker-{self.base_url}", daemon=True)
        self._thread.start()

    def disconnect(self, timeout: float = 0) -> None:
        """Stop polling. ``timeout`` is accepted for parity with BambuMQTTClient and ignored."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.poll_interval + 1)
            self._thread = None
        self._http.close()
        self.state.connected = False

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # one failed poll must not kill the loop
                logger.debug("Moonraker poll %s failed: %s", self.base_url, exc)
                self._set_offline()
            self._stop.wait(self.poll_interval)

    def _set_offline(self) -> None:
        if self.state.connected:
            self.state.connected = False
            self._notify_state()

    # ------------------------------------------------------------------ status

    def poll_once(self) -> PrinterState:
        """Query Moonraker once and update ``self.state``. Raises on transport errors."""
        if self._features is None:
            try:
                objects = self._objects()
            except (KeyError, TypeError, MoonrakerError):
                objects = []  # Klipper not ready (or an unusual server): retry on the next poll
            if objects:
                self._features = kfeatures.detect_features(objects, self._light_override)
                self.state.backend_features = self._features.as_dict()
        query = _QUERY_OBJECTS
        if self._features and self._features.light:
            query += "&" + quote(self._features.light)
        status = self._get(f"/printer/objects/query?{query}")["result"]["status"]
        previous = self.state.state
        previous_raw = self.raw_state
        self._apply_status(status)
        self._check_plate_occupied(previous_raw, self.raw_state)
        self.state.connected = True
        self._notify_state()
        self._fire_transitions(previous, self.state.state)
        return self.state

    def _apply_status(self, status: dict) -> None:
        st = self.state
        stats = status.get("print_stats", {})
        self.raw_state = stats.get("state") or self.raw_state
        st.state = _STATE_MAP.get(stats.get("state", ""), "unknown")
        filename = stats.get("filename") or None
        st.gcode_file = filename
        st.current_print = filename
        st.subtask_name = Path(filename).stem if filename else None

        info = stats.get("info") or {}
        st.layer_num = int(info.get("current_layer") or 0)
        st.total_layers = int(info.get("total_layer") or 0)

        # display_status.progress (M73-aware) wins; virtual_sdcard.progress is the file-position fallback.
        progress = status.get("display_status", {}).get("progress")
        if progress is None:
            progress = status.get("virtual_sdcard", {}).get("progress", 0.0)
        st.progress = round(float(progress or 0.0) * 100, 1)

        # Remaining time: extrapolate from elapsed print time and progress.
        duration = float(stats.get("print_duration") or 0.0)
        frac = float(progress or 0.0)
        st.remaining_time = int(duration * (1 - frac) / frac / 60) if st.state == "RUNNING" and frac > 0.01 else 0

        temps: dict = {}
        if "extruder" in status:
            temps["nozzle"] = status["extruder"].get("temperature", 0.0)
            temps["nozzle_target"] = status["extruder"].get("target", 0.0)
        if "heater_bed" in status:
            temps["bed"] = status["heater_bed"].get("temperature", 0.0)
            temps["bed_target"] = status["heater_bed"].get("target", 0.0)
        st.temperatures = temps
        st.raw_data = status

        # Speed factor (M220) as percent; the card shows and sets a percentage for Klipper.
        factor = (status.get("gcode_move") or {}).get("speed_factor")
        if factor is not None:
            st.speed_percent = round(float(factor) * 100)

        # Part cooling fan: Klipper reports 0..1, Bambu's field is a 0..15 scale the UI converts.
        fan = (status.get("fan") or {}).get("speed")
        if fan is not None:
            st.cooling_fan_speed = round(float(fan) * 15)

        feats = self._features
        if feats and feats.light:
            state = kfeatures.read_light_state(feats.light, status)
            if state is not None:
                st.chamber_light = state
            channels = kfeatures.light_channels(feats.light, status)
            if channels is not None:
                self._light_white = channels >= 4

        # Objects the slicer labelled for [exclude_object]: map to Bambuddy's skip-object model.
        if feats and feats.exclude_object:
            printable, skipped = kfeatures.parse_exclude_object(status)
            if st.state in ("RUNNING", "PAUSE") or printable:
                st.printable_objects = printable
                st.skipped_objects = skipped
                self._names_by_id = {i: o["name"] for i, o in printable.items()}

    def _check_plate_occupied(self, previous: str | None, current: str | None) -> None:
        """Tell the owner when a part may be on the plate, whatever the reported state says.

        Klipper forgets a finished print on restart (``complete`` becomes ``standby``) and
        reports ``cancelled`` like idle, so the reported state cannot decide whether the
        plate is free. Instead every sign of a job raises the owner's persistent
        "awaiting plate clear" flag, and only an explicit confirmation lowers it:

        * ``printing`` / ``paused``: on every poll (a confirmation during a print does not stick);
        * ``complete`` / ``cancelled`` / ``error``: when entered, and when first seen
          (Bambuddy started after the print ended; asking again is the safe side).
        Anything else, including ``standby`` after a restart, changes nothing.
        """
        if self._on_plate_occupied is None or current is None:
            return
        if current in ("printing", "paused"):
            self._on_plate_occupied(f"print {current}")
        elif current in ("complete", "cancelled", "error") and current != previous:
            self._on_plate_occupied(f"print {current}" + (" (first seen)" if previous is None else ""))

    def _fire_transitions(self, previous: str, current: str) -> None:
        if previous == current:
            return
        payload = {"filename": self.state.gcode_file, "subtask_name": self.state.subtask_name}
        if current == "RUNNING" and previous != "PAUSE" and self._on_print_start:
            self._on_print_start(payload)
        elif current in ("FINISH", "FAILED") and previous in ("RUNNING", "PAUSE") and self._on_print_complete:
            self._on_print_complete({**payload, "status": "completed" if current == "FINISH" else "failed"})

    def _notify_state(self) -> None:
        if self._on_state_change:
            self._on_state_change(self.state)

    # ------------------------------------------------------------------ commands

    def upload_file(
        self,
        path: Path,
        remote_name: str | None = None,
        *,
        print_after: bool = False,
        directory: str | None = None,
        plateindex: str | None = None,
    ) -> dict:
        """Upload G-code into the ``gcodes`` root (optionally a sub-directory).
        Returns Moonraker's reply (``item.path`` etc.)."""
        form = {"root": "gcodes", "print": "true" if print_after else "false"}
        if directory:
            form["path"] = directory
        if plateindex:  # plate of a 3MF to print; servers without 3MF support ignore it
            form["plateindex"] = plateindex
        with path.open("rb") as fh:
            resp = self._http.post(
                "/server/files/upload",
                data=form,
                files={"file": (remote_name or path.name, fh)},
            )
        return self._check(resp)

    def start_print(self, filename: str, plate_id: int = 1, *, plateindex: str | None = None, **_bambu_options) -> bool:
        """Start ``filename`` (a path inside the ``gcodes`` root).

        ``plate_id`` and the Bambu-only keyword options (AMS mapping, calibration
        flags, ...) are accepted so ``PrinterManager.start_print`` can call every
        client alike; they have no Klipper meaning and are ignored.
        """
        body = {"filename": filename}
        if plateindex:  # QIDI's Moonraker prints plate N of a 3MF
            body["plateindex"] = plateindex
        return self._post("/printer/print/start", body)

    # --- Interface parity with BambuMQTTClient -------------------------------------------
    # PrinterManager and the routes call these on every client. Klipper has no MQTT log,
    # no AMS drying and no upload-silence problem, so they are harmless no-ops.

    last_connect_error: str | None = None
    last_connect_error_name: str | None = None
    logging_enabled = False

    def begin_upload(self) -> None:
        pass

    def end_upload(self) -> None:
        pass

    def mark_power_off(self) -> bool:
        """Smart plug cut the power: show the printer offline at once; the next poll corrects it."""
        was_connected = self.state.connected
        self.state.connected = False
        self.state.state = "unknown"
        return was_connected

    def request_status_update(self) -> bool:
        try:
            self.poll_once()
            return True
        except Exception:
            return False

    def enable_logging(self, enabled: bool = True) -> None:
        pass

    def get_logs(self) -> list:
        return []

    def clear_logs(self) -> None:
        pass

    def send_drying_command(self, *_args, **_kwargs) -> bool:
        return False  # no filament dryer on a plain Klipper printer

    # --- Controls the card offers for Klipper -----------------------------------------------

    def _require(self, ok: bool, what: str) -> None:
        if not ok:
            raise UnsupportedOperation(f"{what} is not available on this Klipper printer")

    def set_chamber_light(self, on: bool) -> bool:
        feats = self._features
        self._require(bool(feats and feats.light), "A light")
        # Channels are known from the LED's colour data. Unknown: try with white first and,
        # should Klipper refuse it, again with RGB only.
        if self._light_white is not None:
            return self.send_gcode(kfeatures.light_gcode(feats.light, on, white=self._light_white))
        if self.send_gcode(kfeatures.light_gcode(feats.light, on, white=True)):
            return True
        return self.send_gcode(kfeatures.light_gcode(feats.light, on, white=False))

    def set_print_speed_percent(self, percent: int) -> bool:
        """Speed factor in percent (``M220``); 100 = as sliced."""
        return self.send_gcode(f"M220 S{int(percent)}")

    def set_nozzle_temperature(self, target: int, nozzle: int = 0) -> bool:
        return self.send_gcode(f"M104 S{int(target)}")

    def set_bed_temperature(self, target: int) -> bool:
        self._require(bool(self._features and self._features.heated_bed), "A heated bed")
        return self.send_gcode(f"M140 S{int(target)}")

    def set_fan_speed(self, fan_id: int, pwm_speed: int) -> bool:
        """Part cooling fan only (Bambu fan id 1); ``pwm_speed`` is 0..255."""
        self._require(fan_id == 1 and bool(self._features and self._features.part_fan), "This fan")
        return self.send_gcode(f"M106 S{int(pwm_speed)}" if pwm_speed > 0 else "M107")

    def skip_objects(self, object_ids: list[int]) -> bool:
        """Exclude objects from the running print (``EXCLUDE_OBJECT``); ids as in ``printable_objects``."""
        self._require(bool(self._features and self._features.exclude_object), "Object exclusion")
        names = [self._names_by_id[i] for i in object_ids if i in self._names_by_id]
        if len(names) != len(object_ids):
            return False
        return all(self.send_gcode(f'EXCLUDE_OBJECT NAME="{name}"') for name in names)

    def refresh_objects(self) -> None:
        """Re-read the exclude_object state now (the card opens the skip dialog)."""
        self.poll_once()

    @property
    def features(self) -> kfeatures.KlipperFeatures:
        return self._features or kfeatures.KlipperFeatures()

    def send_gcode(self, script: str) -> bool:
        """Run G-code on the printer (jog, home, ...): Moonraker's ``/printer/gcode/script``."""
        return self._post("/printer/gcode/script", {"script": script})

    def __getattr__(self, name: str):
        # Reached only for attributes the client does not define, i.e. Bambu-only features.
        if name.startswith("__"):
            raise AttributeError(name)
        raise UnsupportedOperation(f"{name!r} is not supported for Klipper printers")

    def check_staleness(self) -> bool:
        """Interface parity with BambuMQTTClient: polling already flips ``connected``."""
        return self.state.connected

    def pause_print(self) -> bool:
        return self._post("/printer/print/pause")

    def resume_print(self) -> bool:
        return self._post("/printer/print/resume")

    def stop_print(self) -> bool:
        return self._post("/printer/print/cancel")

    def emergency_stop(self) -> bool:
        return self._post("/printer/emergency_stop")

    def filament_units(self) -> list[FilamentUnit]:
        """Filament systems behind this printer, read from its Klipper objects.

        Only QIDI Box is mapped so far (detected by the ``multi_color_controller``
        object); generic Klipper has none. Creality CFS and Anycubic ACE plug in here.
        """
        if "multi_color_controller" not in self._objects():
            return []
        status = self._get(qidi.slot_query_path())["result"]["status"]
        try:
            text = self._http.get("/server/files/config/officiall_filas_list.cfg")
            dicts = qidi.parse_filament_list(text.text if text.status_code == 200 else "")
        except httpx.HTTPError:
            dicts = qidi.QidiDictionaries()
        return qidi.build_units(status, dicts)

    def polar_cooler_enabled(self) -> bool | None:
        """QIDI Polar Cooler setting (``enable_polar_cooler`` save variable); None if not a QIDI printer."""
        if "save_variables" not in self._objects():
            return None
        status = self._get("/printer/objects/query?save_variables=variables")["result"]["status"]
        return qidi.polar_cooler_enabled(status)

    def _objects(self) -> list[str]:
        return self._get("/printer/objects/list")["result"]["objects"]

    def server_info(self) -> dict:
        return self._get("/server/info")["result"]

    # ------------------------------------------------------------------ http helpers

    def _get(self, url: str) -> dict:
        return self._check(self._http.get(url))

    def _post(self, url: str, json: dict | None = None) -> bool:
        try:
            self._check(self._http.post(url, json=json))
            self.last_error = None
            return True
        except (MoonrakerError, httpx.HTTPError) as exc:
            logger.warning("Moonraker %s%s failed: %s", self.base_url, url, exc)
            self.last_error = str(exc)
            return False

    @staticmethod
    def _check(resp: httpx.Response) -> dict:
        if resp.status_code >= 400:
            raise MoonrakerError(_error_text(resp))
        return resp.json()
