"""Review / queue modes: uploads are held, released and dispatched with plate-clear gating."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.klipper_job import KlipperJob
from backend.app.models.printer import Printer
from backend.app.services.moonraker_gateway import create_gateway_app
from backend.app.services.moonraker_gateway import jobs as jobs_mod
from backend.app.services.moonraker_gateway.jobs import KlipperJobDispatcher, QueueingHandler


class _Manager:
    """printer_manager stand-in: the client and the persistent awaiting-plate-clear flag."""

    def __init__(self, client, awaiting=False):
        self._client, self.awaiting = client, awaiting

    def get_client(self, _printer_id):
        return self._client

    def is_awaiting_plate_clear(self, _printer_id):
        return self.awaiting

    def set_awaiting_plate_clear(self, _printer_id, awaiting):
        self.awaiting = awaiting


class _Client:
    def __init__(self, state="IDLE"):
        self.state = SimpleNamespace(connected=True, state=state)
        self.uploads: list[tuple[str, bool]] = []
        self.fail = False
        self.started: list[tuple[str, str | None]] = []

    def server_info(self):
        return {"klippy_state": "ready"}

    def upload_file(self, path: Path, remote_name=None, *, print_after=False, directory=None, plateindex=None):
        assert path.exists()
        if self.fail:
            raise RuntimeError("printer busy")
        self.uploads.append((remote_name, print_after))
        return {"item": {"path": f"{directory}/{remote_name}" if directory else remote_name}}

    def start_print(self, filename, plateindex=None, **_):
        self.started.append((filename, plateindex))
        return True


@pytest.fixture
async def env(test_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_mod.settings, "base_dir", tmp_path)
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        p = Printer(name="Voron", serial_number="KLIPPER-J", ip_address="10.0.0.9", access_code="", backend_type="klipper")
        db.add(p)
        await db.commit()
        pid = p.id
    return factory, pid


def _upload(app, name="a.gcode", print_flag="true"):
    with TestClient(app) as c:
        return c.post("/server/files/upload", data={"root": "gcodes", "print": print_flag}, files={"file": (name, b"G28\n")}).json()


async def _jobs(factory):
    async with factory() as db:
        return (await db.execute(select(KlipperJob).order_by(KlipperJob.id))).scalars().all()


@pytest.mark.asyncio
async def test_review_mode_holds_until_released(env):
    factory, pid = env
    client = _Client()
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=False))
    body = _upload(app)
    assert body["print_queued"] is True and body["print_started"] is False  # Orca must not call /print/start
    (job,) = await _jobs(factory)
    assert job.status == "held" and Path(job.stored_path).exists()

    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.uploads == []  # held jobs are never sent by themselves


@pytest.mark.asyncio
async def test_queue_mode_dispatches_when_idle(env):
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app, "one.gcode")
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.uploads == [("one.gcode", False)] and client.started == [("one.gcode", None)]
    (job,) = await _jobs(factory)
    assert job.status == "sent" and not Path(job.stored_path).exists()


@pytest.mark.asyncio
async def test_queue_waits_for_plate_clear_after_finish(env):
    factory, pid = env
    client = _Client("FINISH")
    manager = _Manager(client, awaiting=True)  # the finish raised the persistent flag
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app, "one.gcode")
    _upload(app, "two.gcode")
    disp = KlipperJobDispatcher(factory, manager)

    await disp.dispatch_once()
    assert client.uploads == []  # part may still be on the bed

    disp.confirm_plate_cleared(pid)
    assert manager.awaiting is False
    await disp.dispatch_once()
    assert client.uploads == [("one.gcode", False)]  # exactly one job per confirmation
    assert manager.awaiting is True  # the plate is occupied again
    await disp.dispatch_once()
    assert len(client.uploads) == 1

    client.state.state = "RUNNING"
    disp.confirm_plate_cleared(pid)
    await disp.dispatch_once()
    assert len(client.uploads) == 1  # never while printing


@pytest.mark.asyncio
async def test_reported_idle_does_not_release_a_raised_flag(env):
    """Klipper reports standby after a restart; only the persistent flag decides."""
    factory, pid = env
    client = _Client("IDLE")
    manager = _Manager(client, awaiting=True)
    _upload(create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True)), "one.gcode")
    await KlipperJobDispatcher(factory, manager).dispatch_once()
    assert client.uploads == []


@pytest.mark.asyncio
async def test_failed_send_is_recorded_and_retryable(env):
    factory, pid = env
    client = _Client()
    client.fail = True
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app)
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    (job,) = await _jobs(factory)
    assert job.status == "failed" and "busy" in job.error and Path(job.stored_path).exists()


@pytest.mark.asyncio
async def test_plain_upload_then_explicit_start_queues_job(env):
    factory, pid = env
    client = _Client()
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    body = _upload(app, "b.gcode", print_flag="false")
    assert body["print_queued"] is False
    (job,) = await _jobs(factory)
    assert job.status == "held"
    with TestClient(app) as c:
        assert c.post("/printer/print/start", json={"filename": "b.gcode"}).status_code == 200
    (job,) = await _jobs(factory)
    assert job.status == "queued"


@pytest.mark.asyncio
async def test_qidi_agent_flow_directory_and_plateindex(env):
    """Orca's Qidi/Moonraker agent: upload print=false with path=, then start with plateindex."""
    factory, pid = env
    client = _Client()
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    with TestClient(app) as c:
        r = c.post(
            "/server/files/upload",
            data={"root": "gcodes", "print": "false", "path": "orca"},
            files={"file": ("plate.gcode.3mf", b"PK")},
        ).json()
        assert r["item"]["path"] == "orca/plate.gcode.3mf"  # the agent checks exactly this
        assert c.post("/printer/print/start", json={"filename": "orca/plate.gcode.3mf", "plateindex": "2"}).status_code == 200
        assert c.post("/server/files/upload", data={"path": "../x"}, files={"file": ("a.gcode", b"x")}).status_code == 400
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.uploads == [("plate.gcode.3mf", False)]
    assert client.started == [("orca/plate.gcode.3mf", "2")]


def _octoprint_upload(app, name="o.gcode", print_flag="true", path="", plateindex=None):
    data = {"print": print_flag, "path": path}
    if plateindex:
        data["plateindex"] = plateindex
    with TestClient(app) as c:
        return c.post("/api/files/local", data=data, files={"file": (name, b"G28\n")})


@pytest.mark.asyncio
async def test_octoprint_upload_cannot_bypass_review(env):
    """print=true through the OctoPrint endpoint must be held exactly like the Moonraker one."""
    factory, pid = env
    client = _Client()
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=False))
    r = _octoprint_upload(app)
    assert r.status_code == 201 and r.json()["print_queued"] is True and r.json()["print_started"] is False
    (job,) = await _jobs(factory)
    assert job.status == "held"
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.uploads == [] and client.started == []


@pytest.mark.asyncio
async def test_octoprint_upload_queues_and_keeps_plateindex(env):
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    assert _octoprint_upload(app, "p.gcode.3mf", plateindex="3", path="orca").status_code == 201
    (job,) = await _jobs(factory)
    assert job.status == "queued" and job.plateindex == "3" and job.filename == "orca/p.gcode.3mf"
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.started == [("orca/p.gcode.3mf", "3")]


@pytest.mark.asyncio
async def test_octoprint_plain_upload_is_held_in_queue_mode(env):
    """Orca 'Upload' (print=false) only stores the file; it must not start by itself."""
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    body = _octoprint_upload(app, print_flag="false").json()
    assert body["print_queued"] is False
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.uploads == []
