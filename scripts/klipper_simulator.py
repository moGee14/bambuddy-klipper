#!/usr/bin/env python3
"""Moonraker/Klipper simulator for developing and testing Bambuddy's Klipper support.

Serves the Moonraker endpoints Bambuddy and OrcaSlicer use and keeps a small Klipper
state machine behind them, so controls can be exercised without a printer:

  * objects: print_stats, display_status, virtual_sdcard, extruder, heater_bed, toolhead,
    gcode_move, fan, and optionally exclude_object and one light object
  * G-code via /printer/gcode/script: M104 M140 M106 M107 M220 SET_PIN SET_LED
    EXCLUDE_OBJECT G28 G91 G1 G90 (the rest is accepted and ignored)
  * test helpers: /sim/finish /sim/restart /sim/error /sim/offline?on= /sim/start-local?name=
  * uploads (/server/files/upload, /api/files/local), /printer/print/start|pause|resume|cancel

Run:  python scripts/klipper_simulator.py --port 7125 --light output_pin:chamber_light \
          --objects cube,sphere
      --light none | output_pin:NAME | neopixel:NAME | led:NAME   (default output_pin:chamber_light)
      --objects a,b,c   labelled objects for [exclude_object]; omit for a printer without it
      --print-seconds N duration of a simulated print (default 120); progress, layers and heating follow real time
      --layers N        layers per print (default 50)
      --rgb-only        LED light without white channel (refuses WHITE=)
      --api-key KEY     require X-Api-Key
"""

from __future__ import annotations

import argparse
import math
import re
import time
from dataclasses import dataclass, field
from urllib.parse import unquote

import uvicorn
from fastapi.responses import JSONResponse
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile


@dataclass
class SimState:
    light: str | None = "output_pin chamber_light"  # full Klipper object name or None
    extra_lights: list[str] = field(default_factory=list)  # more light-capable objects (ambiguity tests)
    object_names: list[str] = field(default_factory=list)  # [exclude_object] configured when non-empty
    state: str = "standby"
    filename: str = ""
    progress: float = 0.0
    nozzle: float = 25.0
    nozzle_target: float = 0.0
    bed: float = 25.0
    bed_target: float = 0.0
    fan: float = 0.0
    speed_factor: float = 1.0
    excluded: list[str] = field(default_factory=list)
    on: dict[str, bool] = field(default_factory=dict)  # light object name -> switched on
    files: dict[str, bytes] = field(default_factory=dict)
    scripts: list[str] = field(default_factory=list)  # every G-code script received, for tests
    started: list[str] = field(default_factory=list)
    homed: str = ""
    print_seconds: float = 0.0  # time spent printing (paused time does not count)
    total_seconds: float = 120.0  # a print takes this long in the simulator
    total_layers: int = 50
    last_tick: float = field(default_factory=time.monotonic)
    offline: bool = False  # every request fails with 503 (connection loss)
    rgb_only: bool = False  # LED strip without white channel: color_data has 3 values, WHITE= is refused
    z: float = 10.0

    @property
    def lights(self) -> list[str]:
        return ([self.light] if self.light else []) + self.extra_lights

    @property
    def light_on(self) -> bool:
        """State of the primary light (or of any light when there is no primary)."""
        return self.on.get(self.light, False) if self.light else any(self.on.values())


def _objects_list(sim: SimState) -> list[str]:
    objs = ["print_stats", "display_status", "virtual_sdcard", "extruder", "heater_bed", "toolhead", "gcode_move", "fan"]
    if sim.object_names:
        objs.append("exclude_object")
    objs.extend(sim.lights)
    return objs


def _tick(sim: SimState) -> None:
    """Advance time: print progress while printing, heaters toward their targets."""
    now = time.monotonic()
    dt, sim.last_tick = now - sim.last_tick, now
    if sim.state == "printing":
        sim.print_seconds += dt
        sim.progress = min(1.0, sim.print_seconds / sim.total_seconds)
        if sim.progress >= 1.0:
            sim.state = "complete"
    for attr, target in (("nozzle", sim.nozzle_target), ("bed", sim.bed_target)):
        current = getattr(sim, attr)
        rate = 5.0 * dt if target > current else 1.0 * dt  # heats faster than it cools
        goal = target if target > 0 else 25.0
        setattr(sim, attr, min(goal, current + rate) if goal > current else max(goal, current - rate))


def _status(sim: SimState) -> dict:
    _tick(sim)
    has_job = sim.state in ("printing", "paused", "complete")
    layer = max(1, min(sim.total_layers, math.ceil(sim.progress * sim.total_layers))) if has_job else 0
    status = {
        "print_stats": {
            "state": sim.state,
            "filename": sim.filename,
            "print_duration": sim.print_seconds,
            "info": {"total_layer": sim.total_layers if has_job else None, "current_layer": layer if has_job else None},
        },
        "display_status": {"progress": sim.progress},
        "virtual_sdcard": {"progress": sim.progress},
        "extruder": {"temperature": sim.nozzle, "target": sim.nozzle_target},
        "heater_bed": {"temperature": sim.bed, "target": sim.bed_target},
        "toolhead": {"homed_axes": sim.homed, "position": [0, 0, sim.z, 0]},
        "gcode_move": {"speed_factor": sim.speed_factor},
        "fan": {"speed": sim.fan},
    }
    if sim.object_names:
        status["exclude_object"] = {
            "objects": [{"name": n, "center": [50.0 + 40 * i, 60.0], "polygon": []} for i, n in enumerate(sim.object_names)],
            "excluded_objects": list(sim.excluded),
            "current_object": None,
        }
    for name in sim.lights:
        is_on = sim.on.get(name, False)
        status[name] = (
            {"value": 1.0 if is_on else 0.0}
            if name.split(" ", 1)[0] == "output_pin"
            else {"color_data": [[float(is_on)] * (3 if sim.rgb_only else 4)]}
        )
    return status


class KlipperError(Exception):
    """A G-code command Klipper refuses; answered the way Moonraker does ({"error": {...}})."""


def _run_script(sim: SimState, script: str) -> None:
    for raw in script.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        sim.scripts.append(line)
        word, *rest = line.split()
        args = dict(p.split("=", 1) for p in rest if "=" in p)
        params = {p[0].upper(): p[1:] for p in rest if len(p) > 1 and "=" not in p}
        if word == "M104":
            sim.nozzle_target = float(params.get("S", 0))
        elif word == "M140":
            sim.bed_target = float(params.get("S", 0))
        elif word == "M106":
            sim.fan = min(1.0, float(params.get("S", 255)) / 255)
        elif word == "M107":
            sim.fan = 0.0
        elif word == "M220":
            sim.speed_factor = float(params.get("S", 100)) / 100
        elif word == "SET_PIN" and (obj := f"output_pin {args.get('PIN')}") in sim.lights:
            sim.on[obj] = float(args.get("VALUE", 0)) > 0
        elif word == "SET_LED" and any(o.split(" ", 1)[1] == args.get("LED") for o in sim.lights):
            obj = next(o for o in sim.lights if o.split(" ", 1)[1] == args.get("LED"))
            if sim.rgb_only and "WHITE" in args:
                raise KlipperError("Unknown parameter 'WHITE' for an RGB LED")
            sim.on[obj] = any(float(args.get(c, 0)) > 0 for c in ("RED", "GREEN", "BLUE", "WHITE"))
        elif word == "EXCLUDE_OBJECT":
            if not sim.object_names:
                raise KlipperError("Unknown command: EXCLUDE_OBJECT")
            name = args.get("NAME", "").strip('"')
            if name not in sim.object_names:
                raise KlipperError(f"Unknown object {name}")
            if name not in sim.excluded:
                sim.excluded.append(name)
        elif word == "G28":
            sim.homed = "xyz"
        elif word == "G1" and "Z" in params and sim.homed != "xyz":
            raise KlipperError("Must home axis first: 0.000 0.000 0.000 [0.000]")
        elif word == "G1" and "Z" in params:
            sim.z += float(params["Z"])


def create_app(sim: SimState, api_key: str | None = None) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(KlipperError)
    async def _klipper_error(_request: Request, exc: KlipperError):
        return JSONResponse(status_code=400, content={"error": {"code": 400, "message": f"Error: {exc}"}})
    app.state.sim = sim

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if sim.offline and not request.url.path.startswith("/sim/"):
            from fastapi.responses import JSONResponse

            return JSONResponse({"error": {"code": 503, "message": "Service Unavailable"}}, status_code=503)
        if api_key and request.headers.get("x-api-key") != api_key:
            from fastapi.responses import JSONResponse

            return JSONResponse({"error": {"code": 401, "message": "Unauthorized"}}, status_code=401)
        return await call_next(request)

    @app.get("/server/info")
    async def info():
        return {"result": {"klippy_state": "ready", "klippy_connected": True, "components": []}}

    @app.get("/printer/objects/list")
    async def objects():
        return {"result": {"objects": _objects_list(sim)}}

    @app.get("/printer/objects/query")
    async def query(request: Request):
        wanted = [unquote(k) for k in request.query_params.keys()]
        full = _status(sim)
        return {"result": {"eventtime": time.time(), "status": {k: v for k, v in full.items() if k in wanted}}}

    @app.post("/printer/gcode/script")
    async def script(body: dict):
        _run_script(sim, str(body.get("script", "")))
        return {"result": "ok"}

    async def _store(file: UploadFile, print_flag: str, path: str | None) -> dict:
        name = f"{path}/{file.filename}" if path else file.filename
        sim.files[name] = await file.read()
        started = print_flag.lower() == "true"
        if started:
            _begin(name)
        return {"item": {"path": name, "root": "gcodes"}, "print_started": started, "print_queued": False}

    def _begin(name: str) -> None:
        sim.state, sim.filename, sim.progress, sim.excluded = "printing", name, 0.0, []
        sim.print_seconds, sim.last_tick = 0.0, time.monotonic()
        sim.started.append(name)

    @app.post("/server/files/upload", status_code=201)
    async def upload(file: UploadFile = File(...), print: str = Form("false"), path: str | None = Form(None), root: str = Form("gcodes"), plateindex: str | None = Form(None)):  # noqa: A002
        return await _store(file, print, path or None)

    @app.get("/api/version")
    async def version():
        return {"api": "0.1", "server": "1.5.0", "text": "OctoPrint (Klipper simulator)"}

    @app.post("/api/files/local", status_code=201)
    async def octo_upload(file: UploadFile = File(...), print: str = Form("false"), path: str | None = Form(None)):  # noqa: A002
        reply = await _store(file, print, path or None)
        return {"files": {"local": {"name": file.filename, "path": reply["item"]["path"]}}, "done": True}

    @app.post("/printer/print/start")
    async def start(body: dict):
        if body["filename"] not in sim.files:
            raise HTTPException(404, "File not found")
        _begin(body["filename"])
        return {"result": "ok"}

    for action, new_state in (("pause", "paused"), ("resume", "printing"), ("cancel", "cancelled")):

        def _make(new_state=new_state):
            async def handler():
                _tick(sim)  # bring progress up to date before the state changes
                sim.state = new_state
                return {"result": "ok"}

            return handler

        app.post(f"/printer/print/{action}")(_make())

    @app.post("/sim/finish")  # test helper: end the running print
    async def finish():
        sim.state, sim.progress = "complete", 1.0
        return {"ok": True}

    @app.post("/sim/restart")  # Klipper restart: a finished or cancelled print is forgotten ("standby")
    async def restart():
        sim.state, sim.filename, sim.progress, sim.print_seconds = "standby", "", 0.0, 0.0
        sim.homed = ""
        return {"ok": True}

    @app.post("/sim/error")  # Klipper shut down with an error
    async def error():
        sim.state = "error"
        return {"ok": True}

    @app.post("/sim/offline")  # /sim/offline?on=true|false: every other request answers 503
    async def offline(on: bool = True):
        sim.offline = on
        return {"ok": True}

    @app.post("/sim/start-local")  # a print started at the printer itself (touchscreen, Mainsail)
    async def start_local(name: str = "local.gcode"):
        _begin(name)
        return {"ok": True}

    return app


def _parse_light(text: str) -> str | None:
    if text == "none":
        return None
    kind, _, name = text.partition(":")
    if kind not in ("output_pin", "neopixel", "led", "dotstar") or not name:
        raise SystemExit(f"invalid --light {text!r}; use none, output_pin:NAME or neopixel:NAME")
    return f"{kind} {name}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104
    parser.add_argument("--port", type=int, default=7125)
    parser.add_argument("--light", default="output_pin:chamber_light")
    parser.add_argument("--rgb-only", action="store_true", help="LED light without white channel")
    parser.add_argument("--objects", default="", help="comma separated names; empty = no [exclude_object]")
    parser.add_argument("--print-seconds", type=float, default=120.0, help="duration of a simulated print")
    parser.add_argument("--layers", type=int, default=50)
    parser.add_argument("--api-key", default=None)
    args = parser.parse_args()
    sim = SimState(light=_parse_light(args.light), object_names=[o for o in re.split(r"\s*,\s*", args.objects) if o], rgb_only=args.rgb_only,
                   total_seconds=args.print_seconds, total_layers=args.layers)
    uvicorn.run(create_app(sim, args.api_key), host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
