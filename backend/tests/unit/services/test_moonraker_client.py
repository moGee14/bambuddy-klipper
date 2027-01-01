"""Unit tests for MoonrakerClient (no network: httpx.MockTransport)."""

import json

import httpx
import pytest

from backend.app.services.moonraker import MoonrakerClient, MoonrakerError


def _status(state="standby", progress=0.0, filename="", duration=0.0):
    return {
        "result": {
            "status": {
                "print_stats": {
                    "state": state,
                    "filename": filename,
                    "print_duration": duration,
                    "info": {"current_layer": 3, "total_layer": 10},
                },
                "display_status": {"progress": progress},
                "extruder": {"temperature": 215.2, "target": 220.0},
                "heater_bed": {"temperature": 60.0, "target": 60.0},
            }
        }
    }


def _status_sequence(replies):
    """Handler that serves successive status replies and an empty object list (no features)."""

    def handler(request):
        if request.url.path == "/printer/objects/list":
            return httpx.Response(200, json={"result": {"objects": []}})
        return httpx.Response(200, json=next(replies))

    return handler


def _client(handler, **kw):
    return MoonrakerClient("10.0.0.5", api_key="k", transport=httpx.MockTransport(handler), **kw)


def test_poll_maps_state_and_values():
    c = _client(lambda r: httpx.Response(200, json=_status("printing", 0.25, "part.gcode", 600)))
    st = c.poll_once()
    assert st.connected and st.state == "RUNNING"
    assert st.progress == 25.0
    assert st.subtask_name == "part"
    assert st.remaining_time == 30  # 600 s at 25 % -> 1800 s left
    assert (st.layer_num, st.total_layers) == (3, 10)
    assert st.temperatures["nozzle"] == 215.2 and st.temperatures["bed_target"] == 60.0


def test_api_key_header_sent():
    seen = {}

    def handler(r):
        seen["key"] = r.headers.get("x-api-key")
        return httpx.Response(200, json=_status())

    _client(handler).poll_once()
    assert seen["key"] == "k"


def test_transitions_fire_callbacks():
    replies = iter([_status("standby"), _status("printing", 0.1, "a.gcode", 10), _status("complete", 1.0, "a.gcode", 99)])
    started, done = [], []
    c = _client(
        _status_sequence(replies),
        on_print_start=started.append,
        on_print_complete=done.append,
    )
    for _ in range(3):
        c.poll_once()
    assert started[0]["filename"] == "a.gcode"
    assert done[0]["status"] == "completed"


def test_pause_resume_does_not_refire_start():
    replies = iter([_status("printing"), _status("paused"), _status("printing")])
    started = []
    c = _client(_status_sequence(replies), on_print_start=started.append)
    for _ in range(3):
        c.poll_once()
    assert len(started) == 1


def test_upload_and_start(tmp_path):
    f = tmp_path / "x.gcode"
    f.write_text("G28\n")
    calls = []

    def handler(r):
        calls.append((r.method, r.url.path, r.content))
        if r.url.path == "/server/files/upload":
            return httpx.Response(201, json={"item": {"path": "x.gcode"}, "print_started": False})
        return httpx.Response(200, json={"result": "ok"})

    c = _client(handler)
    assert c.upload_file(f)["item"]["path"] == "x.gcode"
    assert b'name="root"' in calls[0][2] and b"gcodes" in calls[0][2]
    assert c.start_print("x.gcode") is True
    assert json.loads(calls[1][2]) == {"filename": "x.gcode"}


def test_command_failure_returns_false_and_upload_raises(tmp_path):
    c = _client(lambda r: httpx.Response(400, json={"error": "busy"}))
    assert c.stop_print() is False
    f = tmp_path / "x.gcode"
    f.write_text("G28\n")
    with pytest.raises(MoonrakerError):
        c.upload_file(f)


def test_unreachable_sets_offline():
    def handler(r):
        raise httpx.ConnectError("down")

    c = _client(handler)
    c.state.connected = True
    with pytest.raises(httpx.ConnectError):
        c.poll_once()
    c._set_offline()
    assert c.state.connected is False


def test_implements_backend_protocol():
    from backend.app.services.printer_backend import PrinterBackend

    assert isinstance(_client(lambda r: httpx.Response(200, json=_status())), PrinterBackend)
