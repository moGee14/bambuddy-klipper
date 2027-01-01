"""Klipper uploads as print-queue items: review / queue modes, dispatch, plate-clear gating, metadata."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.core.config import settings
from backend.app.models.klipper_job import KlipperJob
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services import klipper_queue
from backend.app.services.moonraker_gateway import create_gateway_app
from backend.app.services.moonraker_gateway.jobs import KlipperJobDispatcher, QueueingHandler, migrate_klipper_jobs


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
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    monkeypatch.setattr(settings, "archive_dir", tmp_path / "archive")
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        p = Printer(
            name="Voron", serial_number="KLIPPER-J", ip_address="10.0.0.9", access_code="", backend_type="klipper"
        )
        db.add(p)
        await db.commit()
        pid = p.id
    return factory, pid


def _upload(app, name="a.gcode", print_flag="true"):
    with TestClient(app) as c:
        return c.post(
            "/server/files/upload", data={"root": "gcodes", "print": print_flag}, files={"file": (name, b"G28\n")}
        ).json()


async def _jobs(factory):
    """The queue items of the Klipper printer, oldest first."""
    async with factory() as db:
        return (await db.execute(select(PrintQueueItem).order_by(PrintQueueItem.id))).scalars().all()


async def _library(factory, item):
    async with factory() as db:
        return await db.get(LibraryFile, item.library_file_id)


@pytest.mark.asyncio
async def test_review_mode_holds_until_released(env):
    factory, pid = env
    client = _Client()
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=False))
    body = _upload(app)
    assert body["print_queued"] is True and body["print_started"] is False  # Orca must not call /print/start
    (item,) = await _jobs(factory)
    assert item.status == "pending" and item.manual_start is True and item.printer_id == pid
    assert (await _library(factory, item)).file_type == "gcode"

    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.uploads == []  # waiting items are never sent by themselves


@pytest.mark.asyncio
async def test_queue_mode_dispatches_when_idle(env):
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app, "one.gcode")
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.uploads == [("one.gcode", False)] and client.started == [("one.gcode", None)]
    (item,) = await _jobs(factory)
    assert item.status == "printing" and item.started_at is not None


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
    assert {i.waiting_reason for i in await _jobs(factory)} == {"Waiting for the build plate to be confirmed clear"}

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
async def test_queue_order_follows_position(env):
    """Drag-sorting in the queue page changes ``position``; the dispatcher honours it."""
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app, "first.gcode")
    _upload(app, "second.gcode")
    async with factory() as db:
        first, second = (await db.execute(select(PrintQueueItem).order_by(PrintQueueItem.id))).scalars().all()
        first.position, second.position = 2, 1
        await db.commit()
    await KlipperJobDispatcher(factory, _Manager(client)).dispatch_once()
    assert [u[0] for u in client.uploads] == ["second.gcode"]


@pytest.mark.asyncio
async def test_scheduled_item_waits_for_its_time(env):
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app, "later.gcode")
    async with factory() as db:
        item = (await db.execute(select(PrintQueueItem))).scalars().one()
        item.scheduled_time = datetime.now(timezone.utc) + timedelta(hours=1)
        await db.commit()
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    assert client.uploads == []
    async with factory() as db:
        item = (await db.execute(select(PrintQueueItem))).scalars().one()
        item.scheduled_time = datetime.now(timezone.utc) - timedelta(minutes=1)
        await db.commit()
    await disp.dispatch_once()
    assert len(client.uploads) == 1


@pytest.mark.asyncio
async def test_failed_send_is_recorded(env):
    factory, pid = env
    client = _Client()
    client.fail = True
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app)
    await KlipperJobDispatcher(factory, _Manager(client)).dispatch_once()
    (item,) = await _jobs(factory)
    assert item.status == "failed" and "busy" in item.error_message and item.dispatching_at is None


@pytest.mark.asyncio
async def test_plain_upload_then_explicit_start_releases_item(env):
    factory, pid = env
    client = _Client()
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    body = _upload(app, "b.gcode", print_flag="false")
    assert body["print_queued"] is False
    (item,) = await _jobs(factory)
    assert item.manual_start is True
    with TestClient(app) as c:
        assert c.post("/printer/print/start", json={"filename": "b.gcode"}).status_code == 200
    (item,) = await _jobs(factory)
    assert item.manual_start is False and item.status == "pending"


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
        assert (
            c.post("/printer/print/start", json={"filename": "orca/plate.gcode.3mf", "plateindex": "2"}).status_code
            == 200
        )
        assert (
            c.post("/server/files/upload", data={"path": "../x"}, files={"file": ("a.gcode", b"x")}).status_code == 400
        )
    await KlipperJobDispatcher(factory, _Manager(client)).dispatch_once()
    assert client.uploads == [("plate.gcode.3mf", False)]
    assert client.started[0][0] == "orca/plate.gcode.3mf"


def _octoprint_upload(app, name="o.gcode", print_flag="true", path="", plateindex=None):
    data = {"print": print_flag, "path": path}
    if plateindex:
        data["plateindex"] = plateindex
    with TestClient(app) as c:
        return c.post("/api/files/local", data=data, files={"file": (name, b"G28\n")})


@pytest.mark.asyncio
async def test_octoprint_upload_cannot_bypass_review(env):
    """print=true through the OctoPrint endpoint must wait exactly like the Moonraker one."""
    factory, pid = env
    client = _Client()
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=False))
    r = _octoprint_upload(app)
    assert r.status_code == 201 and r.json()["print_queued"] is True and r.json()["print_started"] is False
    (item,) = await _jobs(factory)
    assert item.manual_start is True
    await KlipperJobDispatcher(factory, _Manager(client)).dispatch_once()
    assert client.uploads == [] and client.started == []


@pytest.mark.asyncio
async def test_octoprint_upload_queues_and_keeps_plateindex(env):
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    assert _octoprint_upload(app, "p.gcode.3mf", plateindex="3", path="orca").status_code == 201
    (item,) = await _jobs(factory)
    assert item.manual_start is False and item.plate_id == 3 and item.remote_path == "orca/p.gcode.3mf"
    await KlipperJobDispatcher(factory, _Manager(client)).dispatch_once()
    assert client.started == [("orca/p.gcode.3mf", "3")]


@pytest.mark.asyncio
async def test_octoprint_plain_upload_is_held_in_queue_mode(env):
    """Orca 'Upload' (print=false) only stores the file; it must not start by itself."""
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    assert _octoprint_upload(app, print_flag="false").json()["print_queued"] is False
    await KlipperJobDispatcher(factory, _Manager(client)).dispatch_once()
    assert client.uploads == []


@pytest.mark.asyncio
async def test_cancelled_print_closes_the_item(env):
    factory, pid = env
    client = _Client("IDLE")
    app = create_gateway_app(QueueingHandler(pid, client, factory, auto_dispatch=True))
    _upload(app)
    disp = KlipperJobDispatcher(factory, _Manager(client))
    await disp.dispatch_once()
    client.raw_state = "cancelled"  # Klipper reports a cancelled print as idle
    await disp.dispatch_once()
    (item,) = await _jobs(factory)
    assert item.status == "cancelled" and item.completed_at is not None


GCODE = (
    b"; generated by OrcaSlicer 2.3.0\nG28\nG1 X10\n"
    b"; estimated printing time (normal mode) = 1h 2m 3s\n"
    b"; total filament weight [g] : 12.5\n; filament_type = PLA\n; filament_colour = #00FFFF\n"
    b"; layer_height = 0.2\n; nozzle_diameter = 0.4\n"
)


@pytest.mark.asyncio
async def test_upload_carries_print_data_from_gcode_header(env):
    factory, pid = env
    app = create_gateway_app(QueueingHandler(pid, _Client(), factory, auto_dispatch=False))
    with TestClient(app) as c:
        c.post("/server/files/upload", data={"print": "true"}, files={"file": ("cube.gcode", GCODE)})
    (item,) = await _jobs(factory)
    meta = (await _library(factory, item)).file_metadata
    assert item.print_time_seconds == 3723
    assert meta["filament_used_grams"] == 12.5 and meta["filament_type"] == "PLA" and "print_name" not in meta


@pytest.mark.asyncio
async def test_old_klipper_jobs_move_into_the_queue(env, tmp_path):
    factory, pid = env
    held, done = tmp_path / "held.gcode", tmp_path / "queued.gcode"
    held.write_bytes(GCODE)
    done.write_bytes(GCODE)
    async with factory() as db:
        db.add_all(
            [
                KlipperJob(printer_id=pid, filename="held.gcode", stored_path=str(held), status="held"),
                KlipperJob(printer_id=pid, filename="orca/queued.gcode", stored_path=str(done), status="queued"),
                KlipperJob(printer_id=pid, filename="gone.gcode", stored_path=str(tmp_path / "gone"), status="held"),
            ]
        )
        await db.commit()
    assert await migrate_klipper_jobs(factory) == 2
    assert await migrate_klipper_jobs(factory) == 0  # idempotent
    items = await _jobs(factory)
    assert [(i.manual_start, i.remote_path) for i in items] == [(True, None), (False, "orca/queued.gcode")]
    assert not held.exists() and not done.exists()


@pytest.mark.asyncio
async def test_bambu_scheduler_selection_never_returns_klipper_items(env):
    """The scheduler's pending-item queries carry this filter: Klipper items are the dispatcher's."""
    factory, pid = env
    app = create_gateway_app(QueueingHandler(pid, _Client(), factory, auto_dispatch=True))
    _upload(app, "k.gcode")
    async with factory() as db:
        bambu = Printer(name="X1C", serial_number="01S00A", ip_address="10.0.0.5", access_code="12345678")
        db.add(bambu)
        await db.flush()
        lib = LibraryFile(filename="b.3mf", file_path="x", file_type="3mf", file_size=1)
        db.add(lib)
        await db.flush()
        db.add(PrintQueueItem(printer_id=bambu.id, library_file_id=lib.id, status="pending", position=5))
        db.add(
            PrintQueueItem(printer_id=None, target_model="X1C", library_file_id=lib.id, status="pending", position=6)
        )
        await db.commit()
        picked = (
            (
                await db.execute(
                    select(PrintQueueItem)
                    .where(PrintQueueItem.status == "pending")
                    .where(klipper_queue.klipper_printer_filter())
                )
            )
            .scalars()
            .all()
        )
    assert sorted(i.position for i in picked) == [5, 6]  # model-targeted items (no printer yet) still pass


@pytest.mark.asyncio
async def test_job_name_survives_the_startup_migration(env):
    """The name in the queue must not change when the app restarts and its migrations run."""
    from backend.app.api.routes.print_queue import _library_display_name
    from backend.app.core.database import _migrate_drop_library_print_name  # noqa: PLC2701

    factory, pid = env
    app = create_gateway_app(QueueingHandler(pid, _Client(), factory, auto_dispatch=False))
    _upload(app, "d1.gcode")
    (item,) = await _jobs(factory)
    before = _library_display_name(await _library(factory, item))
    async with factory() as db:
        conn = await db.connection()
        await _migrate_drop_library_print_name(conn)
        await db.commit()
    assert _library_display_name(await _library(factory, item)) == before == "d1.gcode"
