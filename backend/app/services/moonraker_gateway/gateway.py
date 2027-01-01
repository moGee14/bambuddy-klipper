"""Moonraker-compatible gateway: what a slicer sees instead of the real printer.

OrcaSlicer (src/slic3r/Utils/Moonraker.cpp) needs exactly four endpoints for
a "Klipper" print host:

* ``GET  /server/info``          connection test, needs ``result.klippy_state``
* ``GET  /server/files/roots``   optional; 404 makes Orca fall back to ``gcodes``
* ``POST /server/files/upload``  multipart: root, print, plateindex, file
* ``POST /printer/print/start``  JSON ``{"filename": ...}``, only when the upload
                                 reported neither ``print_started`` nor ``print_queued``

The upload answer is a *bare* JSON object (no ``result`` envelope), as in real
Moonraker. The gateway is policy-free: a ``GatewayHandler`` decides what
happens to a file (forward to the printer, queue it, store it for review).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

from backend.app.services.moonraker.client import MoonrakerClient
from backend.app.services.moonraker_gateway import passthrough

logger = logging.getLogger(__name__)

_ROOT = "gcodes"


@dataclass
class UploadOutcome:
    """What the handler did with an uploaded file."""

    stored_path: str  # storage-relative path reported back as ``item.path``
    started: bool = False  # print is running now
    queued: bool = False  # print waits in Bambuddy's queue / review


class GatewayHandler(Protocol):
    """Policy hooks behind the gateway (one instance per virtual Klipper printer)."""

    def klippy_state(self) -> str: ...

    async def accept_upload(
        self,
        path: Path,
        filename: str,
        print_requested: bool,
        directory: str | None = None,
        plateindex: str | None = None,
    ) -> UploadOutcome: ...

    async def start_print(self, filename: str, plateindex: str | None = None) -> bool: ...


class ForwardingHandler:
    """Pass-through: uploads go straight to the real printer (proxy mode)."""

    def __init__(self, client: MoonrakerClient):
        self._client = client

    def klippy_state(self) -> str:
        try:
            return str(self._client.server_info().get("klippy_state", "disconnected"))
        except Exception:
            return "disconnected"

    async def accept_upload(
        self,
        path: Path,
        filename: str,
        print_requested: bool,
        directory: str | None = None,
        plateindex: str | None = None,
    ) -> UploadOutcome:
        reply = await asyncio.to_thread(
            self._client.upload_file,
            path,
            filename,
            print_after=print_requested,
            directory=directory,
            plateindex=plateindex,
        )
        stored = (reply.get("item") or {}).get("path") or (f"{directory}/{filename}" if directory else filename)
        return UploadOutcome(stored_path=stored, started=bool(reply.get("print_started")))

    async def start_print(self, filename: str, plateindex: str | None = None) -> bool:
        return await asyncio.to_thread(self._client.start_print, filename, plateindex=plateindex)


def _safe_name(raw: str | None) -> str:
    """Reduce an uploaded name to a plain file name (no directories, no traversal)."""
    name = PurePosixPath((raw or "").replace("\\", "/")).name
    if not name or name in (".", ".."):
        raise HTTPException(400, "invalid filename")
    return name


def _safe_relpath(raw: str | None) -> str:
    """Relative path inside the gcodes root: no absolute paths, no ``..``, no empty parts."""
    parts = [p for p in (raw or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise HTTPException(400, "invalid path")
    return "/".join(parts)


def create_gateway_app(
    handler: GatewayHandler,
    api_key: str | None = None,
    upstream: MoonrakerClient | None = None,
) -> FastAPI:
    """Build the gateway app. With ``upstream``, whitelisted read/script calls and the
    websocket are relayed to that printer (see ``passthrough``); without it they 404."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def _auth(request: Request, call_next):
        # Orca sends X-Api-Key on every request when a key is configured.
        if api_key and not hmac.compare_digest(request.headers.get("x-api-key", ""), api_key):
            return JSONResponse({"error": {"code": 401, "message": "Unauthorized"}}, status_code=401)
        return await call_next(request)

    @app.get("/server/info")
    async def server_info():
        if upstream is not None:
            # Relay the real answer: agents read the component list (timelapse, ...) from it.
            try:
                return {"result": await asyncio.to_thread(upstream.server_info)}
            except Exception:
                pass  # printer unreachable: fall through to the synthetic answer
        return {"result": {"klippy_state": handler.klippy_state(), "klippy_connected": True, "components": []}}

    @app.get("/server/files/roots")
    async def roots():
        return {"result": [{"name": _ROOT, "permissions": "rw", "path": _ROOT}]}

    async def _receive_upload(
        file: UploadFile, print_flag: str, plateindex: str | None, subdir: str | None
    ) -> tuple[UploadOutcome, str, int]:
        """Common upload path of the Moonraker and OctoPrint endpoints: every slicer upload,
        whatever its API dialect and whether or not it asks to print, ends in the handler, so
        review and queue modes cannot be bypassed by choosing another endpoint."""
        name = _safe_name(file.filename)
        print_requested = print_flag.strip().lower() == "true"
        directory = _safe_relpath(subdir) if subdir else None
        plate = plateindex.strip() if plateindex and plateindex.strip() else None

        # Spool to a private temp dir under the sanitized name; the handler owns the copy after this.
        with tempfile.TemporaryDirectory(prefix="bb-moonraker-") as tmp:
            spooled = Path(tmp) / name
            with spooled.open("wb") as out:
                shutil.copyfileobj(file.file, out)
            outcome = await handler.accept_upload(spooled, name, print_requested, directory, plate)
            size = spooled.stat().st_size
        return outcome, name, size

    @app.get("/api/version")
    async def octoprint_version():
        # OctoPrint host type in Orca: only checks that "api" exists and, if "text" is given,
        # that it starts with "OctoPrint". Moonraker's own OctoPrint emulation answers alike.
        return {"api": "0.1", "server": "1.5.0", "text": "OctoPrint (Bambuddy Klipper gateway)"}

    @app.post("/api/files/local", status_code=201)
    async def octoprint_upload(
        file: UploadFile = File(...),
        print: str = Form("false"),  # noqa: A002  (name fixed by the OctoPrint API)
        plateindex: str | None = Form(None),
        path: str | None = Form(None),
        select: str | None = Form(None),  # OctoPrint's "select" (load without printing); no meaning here
    ):
        outcome, name, _ = await _receive_upload(file, print, plateindex, path)
        return {
            "files": {
                "local": {"name": name, "path": outcome.stored_path, "origin": "local", "refs": {}},
            },
            "done": True,
            "print_started": outcome.started,
            "print_queued": outcome.queued,
        }

    @app.post("/server/files/upload", status_code=201)
    async def upload(
        file: UploadFile = File(...),
        root: str = Form(_ROOT),
        print: str = Form("false"),  # noqa: A002  (name fixed by the Moonraker API)
        plateindex: str | None = Form(None),
        path: str | None = Form(None),  # target sub-directory (Orca's Moonraker agent sends it)
    ):
        if root != _ROOT:
            raise HTTPException(400, f"unsupported root {root!r}")
        outcome, _, size = await _receive_upload(file, print, plateindex, path)
        # Bare object, as real Moonraker's FileUploadHandler answers.
        return {
            "item": {
                "path": outcome.stored_path,
                "root": _ROOT,
                "size": size,
                "modified": time.time(),
                "permissions": "rw",
            },
            "print_started": outcome.started,
            "print_queued": outcome.queued,
            "action": "create_file",
        }

    @app.post("/printer/print/start")
    async def print_start(request: Request):
        body = await request.json()
        filename = _safe_relpath(body.get("filename") if isinstance(body, dict) else None)
        plateindex = str(body["plateindex"]) if isinstance(body, dict) and body.get("plateindex") else None
        if not await handler.start_print(filename, plateindex):
            raise HTTPException(400, "print could not be started")
        return {"result": "ok"}

    if upstream is not None:
        _add_passthrough(app, upstream, api_key)
    return app


def _upstream_headers(upstream: MoonrakerClient) -> dict:
    key = upstream._http.headers.get("x-api-key")  # the printer's own key, never the gateway's
    return {"X-Api-Key": key} if key else {}


def _add_passthrough(app: FastAPI, upstream: MoonrakerClient, api_key: str | None) -> None:
    @app.get("/{path:path}")
    async def relay_get(path: str, request: Request):
        full = "/" + path
        if not passthrough.is_readable_path(full):
            raise HTTPException(403, "endpoint not available through the gateway")
        url = upstream.base_url + full
        async with httpx.AsyncClient(timeout=15) as http:
            r = await http.get(url, params=request.query_params, headers=_upstream_headers(upstream))
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))

    @app.post("/printer/gcode/script")
    async def relay_script(request: Request):
        body = await request.json()
        script = str(body.get("script", "")) if isinstance(body, dict) else ""
        if not passthrough.script_allowed(script):
            raise HTTPException(403, "G-code script not permitted through the gateway")
        async with httpx.AsyncClient(timeout=15) as http:
            r = await http.post(
                upstream.base_url + "/printer/gcode/script", json={"script": script}, headers=_upstream_headers(upstream)
            )
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))

    @app.websocket("/websocket")
    async def relay_ws(ws: WebSocket):
        if api_key and not hmac.compare_digest(ws.headers.get("x-api-key", ""), api_key):
            await ws.close(code=4401)
            return
        await ws.accept()
        target = upstream.base_url.replace("http", "ws", 1) + "/websocket"
        try:
            async with websockets.connect(target, additional_headers=_upstream_headers(upstream)) as up:

                async def client_to_printer():
                    while True:
                        msg = await ws.receive_text()
                        if passthrough.rpc_allowed(msg):
                            await up.send(msg)
                        else:  # answer like Moonraker would, so the slicer does not hang on the id
                            try:
                                rid = json.loads(msg).get("id")
                            except Exception:
                                rid = None
                            await ws.send_text(
                                json.dumps({"jsonrpc": "2.0", "error": {"code": 403, "message": "not permitted"}, "id": rid})
                            )

                async def printer_to_client():
                    async for msg in up:
                        await ws.send_text(msg if isinstance(msg, str) else msg.decode())

                tasks = [asyncio.create_task(client_to_printer()), asyncio.create_task(printer_to_client())]
                _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
        except (WebSocketDisconnect, OSError, websockets.WebSocketException):
            pass
        finally:
            try:
                await ws.close()
            except RuntimeError:
                pass


class MoonrakerGateway:
    """Runs one gateway app on its own port in a daemon thread."""

    def __init__(
        self,
        handler: GatewayHandler,
        host: str,
        port: int,
        api_key: str | None = None,
        upstream: MoonrakerClient | None = None,
    ):
        self._server = uvicorn.Server(
            uvicorn.Config(create_gateway_app(handler, api_key, upstream), host=host, port=port, log_level="warning")
        )
        self._thread: threading.Thread | None = None
        self.host, self.port = host, port

    def start(self, timeout: float = 5.0) -> None:
        self._thread = threading.Thread(target=self._server.run, name=f"moonraker-gw-{self.port}", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self._server.started:
            raise RuntimeError(f"Moonraker gateway did not start on {self.host}:{self.port}")

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
