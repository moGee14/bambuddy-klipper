"""End to end: Orca-style requests -> gateway -> MoonrakerClient -> simulated printer.

The simulated printer is a real HTTP server with the Moonraker endpoints Bambuddy
uses, so the whole chain (multipart upload, JSON start, auth) runs over sockets.
"""

import socket

import httpx
import pytest
from fastapi import FastAPI, File, Form, UploadFile

from backend.app.services.moonraker import MoonrakerClient
from backend.app.services.moonraker_gateway import (
    ForwardingHandler,
    MoonrakerGateway,
    UploadOutcome,
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeMoonraker:
    """Minimal Moonraker: records uploads and print starts."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.started: list[str] = []
        self.app = FastAPI()

        @self.app.get("/server/info")
        async def info():
            return {"result": {"klippy_state": "ready"}}

        @self.app.post("/server/files/upload", status_code=201)
        async def upload(file: UploadFile = File(...), root: str = Form("gcodes"), print: str = Form("false")):  # noqa: A002
            self.files[file.filename] = await file.read()
            if print == "true":
                self.started.append(file.filename)
            return {"item": {"path": file.filename}, "print_started": print == "true", "print_queued": False}

        @self.app.post("/printer/print/start")
        async def start(body: dict):
            self.started.append(body["filename"])
            return {"result": "ok"}


@pytest.fixture
def chain():
    fake = _FakeMoonraker()
    fake_port, gw_port = _free_port(), _free_port()
    from backend.app.services.moonraker_gateway.gateway import uvicorn

    fake_server = uvicorn.Server(uvicorn.Config(fake.app, host="127.0.0.1", port=fake_port, log_level="warning"))
    import threading
    import time

    t = threading.Thread(target=fake_server.run, daemon=True)
    t.start()
    while not fake_server.started:
        time.sleep(0.02)

    client = MoonrakerClient("127.0.0.1", fake_port)
    gw = MoonrakerGateway(ForwardingHandler(client), "127.0.0.1", gw_port, api_key="secret")
    gw.start()
    yield fake, f"http://127.0.0.1:{gw_port}"
    gw.stop()
    fake_server.should_exit = True
    t.join(timeout=5)
    client.disconnect()


H = {"X-Api-Key": "secret"}


def test_orca_connection_test(chain):
    _, url = chain
    r = httpx.get(f"{url}/server/info", headers=H)
    assert r.json()["result"]["klippy_state"] == "ready"
    assert httpx.get(f"{url}/server/files/roots", headers=H).json()["result"][0]["name"] == "gcodes"


def test_auth_required(chain):
    _, url = chain
    assert httpx.get(f"{url}/server/info").status_code == 401
    assert httpx.get(f"{url}/server/info", headers={"X-Api-Key": "wrong"}).status_code == 401


def test_orca_upload_and_print(chain):
    """Orca's exact request shape: multipart root/print/plateindex/file."""
    fake, url = chain
    r = httpx.post(
        f"{url}/server/files/upload",
        headers=H,
        data={"root": "gcodes", "print": "true", "plateindex": "1"},
        files={"file": ("part.gcode", b"G28\nG1 X10\n")},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["item"]["path"] == "part.gcode" and body["print_started"] is True
    assert "result" not in body  # bare object, as Orca expects
    assert fake.files["part.gcode"] == b"G28\nG1 X10\n"
    assert fake.started == ["part.gcode"]


def test_upload_without_print_then_explicit_start(chain):
    fake, url = chain
    r = httpx.post(
        f"{url}/server/files/upload", headers=H, data={"root": "gcodes", "print": "false"},
        files={"file": ("a.gcode", b"G28\n")},
    )
    assert r.json()["print_started"] is False and fake.started == []
    assert httpx.post(f"{url}/printer/print/start", headers=H, json={"filename": "a.gcode"}).status_code == 200
    assert fake.started == ["a.gcode"]


def test_path_traversal_is_flattened(chain):
    fake, url = chain
    r = httpx.post(
        f"{url}/server/files/upload", headers=H, data={"print": "false"},
        files={"file": ("../../etc/evil.gcode", b"x")},
    )
    assert r.status_code == 201 and r.json()["item"]["path"] == "evil.gcode"
    assert "evil.gcode" in fake.files


def test_queued_outcome_reports_print_queued():
    """A queueing handler must answer print_queued=true or Orca calls /printer/print/start."""
    from fastapi.testclient import TestClient

    from backend.app.services.moonraker_gateway import create_gateway_app

    class Queueing:
        def klippy_state(self):
            return "ready"

        async def accept_upload(self, path, filename, print_requested, directory=None, plateindex=None):
            return UploadOutcome(stored_path=filename, queued=print_requested)

        async def start_print(self, filename, plateindex=None):
            return False

    c = TestClient(create_gateway_app(Queueing()))
    body = c.post("/server/files/upload", data={"print": "true"}, files={"file": ("q.gcode", b"x")}).json()
    assert body["print_queued"] is True and body["print_started"] is False


# --- OctoPrint host type (OrcaSlicer src/slic3r/Utils/OctoPrint.cpp) -------------------------


def test_octoprint_connection_test_matches_orca(chain):
    """Orca: GET api/version; needs JSON key "api"; "text", if present, must start with "OctoPrint"."""
    _, url = chain
    body = httpx.get(f"{url}/api/version", headers=H).json()
    assert "api" in body and body["text"].startswith("OctoPrint")
    assert httpx.get(f"{url}/api/version").status_code == 401  # key required like everywhere else


def test_octoprint_upload_and_print_forwards(chain):
    """Orca's form: print, path (empty when no sub-directory), file [, plateindex]."""
    fake, url = chain
    r = httpx.post(
        f"{url}/api/files/local",
        headers=H,
        data={"print": "true", "path": ""},
        files={"file": ("benchy.gcode", b"G28\n")},
    )
    assert r.status_code == 201, r.text
    assert r.json()["files"]["local"]["name"] == "benchy.gcode"
    assert fake.files["benchy.gcode"] == b"G28\n"
    assert fake.started == ["benchy.gcode"]


def test_octoprint_upload_without_print_only_stores(chain):
    fake, url = chain
    httpx.post(
        f"{url}/api/files/local", headers=H, data={"print": "false", "path": ""}, files={"file": ("a.gcode", b"x")}
    )
    assert "a.gcode" in fake.files and fake.started == []


def test_octoprint_upload_rejects_traversal(chain):
    _, url = chain
    r = httpx.post(
        f"{url}/api/files/local", headers=H, data={"print": "false", "path": "../../etc"}, files={"file": ("a.gcode", b"x")}
    )
    assert r.status_code == 400
