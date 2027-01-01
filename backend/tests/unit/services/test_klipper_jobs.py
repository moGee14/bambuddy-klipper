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


class _Client:
    def __init__(self, state="IDLE"):
        self.state = SimpleNamespace(connected=True, state=state)
        self.uploads: list[tuple[str, bool]] = []
        self.fail = False
        self.started: list[tuple[str, str | None]] = []

    def server_info(self):
        return {"klippy_state": "ready"}

    def upload_file(self, path: Path, remote_name=None, *, print_after=False, directory=None):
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

    disp = KlipperJobDispatcher(factory, SimpleNamespace(get_client=lambda i: client))
    await disp.dispatch_once()
    assert client.uploads == []  # held jobs are never sent by themselves


@pytest.mark.asyncio
async def test_queue_mode_dispatches_when_idle(env):
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app, "one.gcode")
    disp = KlipperJobDispatcher(factory, SimpleNamespace(get_client=lambda i: client))
    await disp.dispatch_once()
    assert client.uploads == [("one.gcode", False)] and client.started == [("one.gcode", None)]
    (job,) = await _jobs(factory)
    assert job.status == "sent" and not Path(job.stored_path).exists()


@pytest.mark.asyncio
async def test_queue_waits_for_plate_clear_after_finish(env):
    factory, pid = env
    client = _Client("FINISH")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app, "one.gcode")
    _upload(app, "two.gcode")
    disp = KlipperJobDispatcher(factory, SimpleNamespace(get_client=lambda i: client))

    await disp.dispatch_once()
    assert client.uploads == []  # part may still be on the bed

    disp.confirm_plate_cleared(pid)
    await disp.dispatch_once()
    assert client.uploads == [("one.gcode", False)]  # exactly one job per confirmation
    await disp.dispatch_once()
    assert len(client.uploads) == 1

    client.state.state = "RUNNING"
    disp.confirm_plate_cleared(pid)
    await disp.dispatch_once()
    assert len(client.uploads) == 1  # never while printing


@pytest.mark.asyncio
async def test_failed_send_is_recorded_and_retryable(env):
    factory, pid = env
    client = _Client()
    client.fail = True
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app)
    disp = KlipperJobDispatcher(factory, SimpleNamespace(get_client=lambda i: client))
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
    disp = KlipperJobDispatcher(factory, SimpleNamespace(get_client=lambda i: client))
    await disp.dispatch_once()
    assert client.uploads == [("plate.gcode.3mf", False)]
    assert client.started == [("orca/plate.gcode.3mf", "2")]
