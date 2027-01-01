"""Pass-through for slicer agents (QIDI/Moonraker agent): reads and Box scripts only."""

import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn
import websockets
from fastapi import FastAPI, Request, WebSocket

from backend.app.services.moonraker import MoonrakerClient
from backend.app.services.moonraker_gateway import ForwardingHandler, MoonrakerGateway
from backend.app.services.moonraker_gateway import passthrough


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fake_printer():
    app = FastAPI()
    app.state.scripts = []

    @app.get("/server/info")
    async def info():
        return {"result": {"klippy_state": "ready", "components": ["timelapse"]}}

    @app.get("/printer/objects/query")
    async def query(request: Request):
        return {"result": {"status": {"save_variables": {"variables": {"box_count": 1, "color_slot0": 3}}}}}

    @app.post("/printer/gcode/script")
    async def script(body: dict):
        app.state.scripts.append(body["script"])
        return {"result": "ok"}

    @app.websocket("/websocket")
    async def ws(sock: WebSocket):
        await sock.accept()
        while True:
            msg = json.loads(await sock.receive_text())
            await sock.send_text(json.dumps({"jsonrpc": "2.0", "result": {"echo": msg["method"]}, "id": msg["id"]}))

    return app


@pytest.fixture
def stack():
    printer = _fake_printer()
    pp, gp = _port(), _port()
    srv = uvicorn.Server(uvicorn.Config(printer, host="127.0.0.1", port=pp, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    while not srv.started:
        time.sleep(0.02)
    client = MoonrakerClient("127.0.0.1", pp)
    gw = MoonrakerGateway(ForwardingHandler(client), "127.0.0.1", gp, api_key="k", upstream=client)
    gw.start()
    yield printer, gp
    gw.stop()
    srv.should_exit = True
    t.join(timeout=5)
    client.disconnect()


H = {"X-Api-Key": "k"}


def test_reads_are_relayed(stack):
    _, gp = stack
    info = httpx.get(f"http://127.0.0.1:{gp}/server/info", headers=H).json()
    assert info["result"]["components"] == ["timelapse"]  # real answer, not the synthetic one
    r = httpx.get(f"http://127.0.0.1:{gp}/printer/objects/query?save_variables=variables", headers=H)
    assert r.json()["result"]["status"]["save_variables"]["variables"]["box_count"] == 1


def test_unlisted_paths_are_refused(stack):
    _, gp = stack
    for path in ("/server/files/gcodes/secret.gcode", "/machine/reboot", "/printer/restart"):
        assert httpx.get(f"http://127.0.0.1:{gp}{path}", headers=H).status_code in (403, 405)


def test_only_box_scripts_pass(stack):
    printer, gp = stack
    ok = "SAVE_VARIABLE VARIABLE=enable_box VALUE=1\nSAVE_VARIABLE VARIABLE=value_t0 VALUE=\"'slot2'\""
    assert httpx.post(f"http://127.0.0.1:{gp}/printer/gcode/script", headers=H, json={"script": ok}).status_code == 200
    assert printer.state.scripts == [ok]
    for bad in ("SDCARD_PRINT_FILE FILENAME=x.gcode", "M104 S300", "SAVE_VARIABLE VARIABLE=enable_box VALUE=1\nG28"):
        r = httpx.post(f"http://127.0.0.1:{gp}/printer/gcode/script", headers=H, json={"script": bad})
        assert r.status_code == 403, bad
    assert len(printer.state.scripts) == 1


@pytest.mark.asyncio
async def test_websocket_relays_reads_and_blocks_writes(stack):
    _, gp = stack
    async with websockets.connect(f"ws://127.0.0.1:{gp}/websocket", additional_headers=H) as ws:
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "printer.objects.query", "params": {}, "id": 1}))
        assert json.loads(await ws.recv())["result"]["echo"] == "printer.objects.query"
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "printer.emergency_stop", "id": 2}))
        denied = json.loads(await ws.recv())
        assert denied["id"] == 2 and denied["error"]["code"] == 403


def test_rpc_allowlist_unit():
    assert passthrough.rpc_allowed('{"method": "server.info", "id": 1}')
    assert not passthrough.rpc_allowed('{"method": "printer.print.start", "id": 1}')
    assert not passthrough.rpc_allowed('{"method": "printer.gcode.script", "params": {"script": "G28"}, "id": 1}')
    assert passthrough.rpc_allowed(
        '{"method": "printer.gcode.script", "params": {"script": "SAVE_VARIABLE VARIABLE=enable_polar_cooler VALUE=0"}, "id": 1}'
    )
    assert not passthrough.rpc_allowed("not json")
