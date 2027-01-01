"""The build-plate gate of Klipper printers, exercised against the simulator.

Whatever Klipper reports ("standby" after a restart, "cancelled" like idle), the gate is
Bambuddy's persistent awaiting-plate-clear flag: every sign of a job raises it, only the
explicit confirmation lowers it, and the queue starts a job only while it is down.
In doubt the queue waits.
"""

import asyncio
import importlib.util
import logging
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.core.config import settings
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services import klipper_queue
from backend.app.services.moonraker_gateway.jobs import KlipperJobDispatcher
from backend.app.services.printer_manager import printer_manager

_SIM = Path(__file__).resolve().parents[3] / "scripts" / "klipper_simulator.py"
_spec = importlib.util.spec_from_file_location("klipper_simulator", _SIM)
sim_mod = importlib.util.module_from_spec(_spec)
sys.modules["klipper_simulator"] = sim_mod
_spec.loader.exec_module(sim_mod)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def rig(db_session, test_engine, tmp_path, monkeypatch):
    """A connected simulated printer, a dispatcher, and helpers to step time."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(settings, "archive_dir", tmp_path / "archive")  # library files of the queued uploads
    # The flag is persisted and read back through the app's session factory: point it at the test database.
    monkeypatch.setattr("backend.app.core.database.async_session", factory)
    sim = sim_mod.SimState(light=None, total_seconds=600.0)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(sim_mod.create_app(sim), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)

    printer = Printer(
        name="K",
        serial_number=f"KLIPPER-{port}",
        ip_address="127.0.0.1",
        access_code="",
        backend_type="klipper",
        backend_port=port,
    )
    db_session.add(printer)
    await db_session.commit()
    printer_manager.set_event_loop(asyncio.get_running_loop())  # persistence and broadcasts run on it
    await printer_manager.connect_printer(printer)
    client = printer_manager.get_client(printer.id)
    printer_manager._awaiting_plate_clear.discard(printer.id)  # a fresh printer: nothing seen yet
    dispatcher = KlipperJobDispatcher(factory, printer_manager)

    class Rig:
        pass

    r = Rig()
    r.sim, r.port, r.printer, r.client, r.dispatcher, r.factory, r.tmp = (
        sim,
        port,
        printer,
        client,
        dispatcher,
        factory,
        tmp_path,
    )
    r.pid = printer.id
    r.base = f"http://127.0.0.1:{port}"

    def poll():
        try:
            client.poll_once()
        except Exception:  # offline: the polling thread copes, the test only needs the attempt
            pass

    async def tick():
        """One poll of the printer and one pass of the dispatcher."""
        poll()
        await dispatcher.dispatch_once()
        poll()

    async def queue(name="next.gcode", *, manual_start=False):
        """An upload of the slicer as the gateway stores it: a library file and a queue item."""
        path = tmp_path / name
        path.write_bytes(b"G28\n")
        async with factory() as db:
            await klipper_queue.add_upload_to_queue(
                db, printer.id, path, name, directory=None, plateindex=None, manual_start=manual_start
            )
            await db.commit()

    r.poll, r.tick, r.queue = poll, tick, queue
    r.post = lambda path: httpx.post(r.base + path)
    r.awaiting = lambda: printer_manager.is_awaiting_plate_clear(printer.id)
    yield r
    await asyncio.sleep(
        0.3
    )  # let persistence writes still queued on this loop finish before the next test reuses the id
    printer_manager.disconnect_printer(printer.id)
    server.should_exit = True
    thread.join(timeout=5)


async def _wait_idle(r):
    for _ in range(50):
        r.poll()
        if r.client.state.connected and r.client.raw_state is not None:
            return
        time.sleep(0.05)


async def test_fresh_printer_starts_the_first_job(rig):
    await _wait_idle(rig)
    await rig.queue("first.gcode")
    await rig.tick()
    assert rig.sim.started == ["first.gcode"]
    assert rig.awaiting()  # and the plate is occupied from here on


async def test_finish_then_klipper_restart_keeps_the_next_job_waiting(rig, caplog):
    """The reported bug: job 2 started by itself after Klipper came back as standby."""
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()
    rig.post("/sim/finish")
    rig.poll()
    await rig.queue("two.gcode")
    await rig.tick()
    assert rig.sim.started == ["one.gcode"] and rig.awaiting()

    rig.post("/sim/restart")  # Klipper forgets the finished print: standby
    await rig.tick()
    assert rig.client.state.state == "IDLE"
    assert rig.sim.started == ["one.gcode"]  # reported idle must not release it
    assert rig.awaiting()

    with caplog.at_level(logging.INFO):
        printer_manager.set_awaiting_plate_clear(rig.pid, False)  # the confirmation
    assert "build plate confirmed clear" in caplog.text
    await rig.tick()
    assert rig.sim.started == ["one.gcode", "two.gcode"]


@pytest.mark.parametrize("ending", ["cancel", "error"])
async def test_cancel_and_error_hold_the_queue(rig, ending):
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()
    printer_manager.set_awaiting_plate_clear(rig.pid, False)  # even if someone confirmed during the print
    await rig.tick()
    assert rig.awaiting()  # a running print raises the flag again within a poll

    if ending == "cancel":
        rig.post("/printer/print/cancel")  # Klipper "cancelled" is mapped to IDLE
    else:
        rig.post("/sim/error")
    await rig.queue("two.gcode")
    await rig.tick()
    assert rig.sim.started == ["one.gcode"]


async def test_cancelled_and_restarted_before_bambuddy_polled_again(rig):
    """Cancel and restart between two polls: the print was seen running, so the flag is up."""
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()
    rig.post("/printer/print/cancel")
    rig.post("/sim/restart")
    await rig.queue("two.gcode")
    await rig.tick()
    assert rig.sim.started == ["one.gcode"]


async def test_klipper_restart_in_the_middle_of_a_print(rig):
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()
    rig.post("/sim/restart")  # firmware restart while printing: the part sits on the plate
    await rig.queue("two.gcode")
    await rig.tick()
    assert rig.sim.started == ["one.gcode"] and rig.awaiting()


async def test_print_started_at_the_printer_itself_raises_the_gate(rig):
    await _wait_idle(rig)
    rig.post("/sim/start-local?name=touch.gcode")  # touchscreen / Mainsail, Bambuddy not involved
    rig.poll()
    assert rig.awaiting()
    rig.post("/sim/finish")
    rig.post("/sim/restart")
    await rig.queue("two.gcode")
    await rig.tick()
    assert rig.sim.started == ["touch.gcode"]


async def test_print_from_the_slicer_in_forward_mode_raises_the_gate(rig):
    """Forward mode sends straight to Klipper; the dispatcher never sees the print."""
    await _wait_idle(rig)
    httpx.post(
        rig.base + "/server/files/upload",
        data={"root": "gcodes", "print": "true"},
        files={"file": ("fwd.gcode", b"G28")},
    )
    rig.poll()
    assert rig.sim.started == ["fwd.gcode"] and rig.awaiting()
    rig.post("/sim/finish")
    rig.post("/sim/restart")
    await rig.queue("queued.gcode")
    await rig.tick()
    assert rig.sim.started == ["fwd.gcode"]


async def test_connection_lost_while_the_print_ends(rig):
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()
    rig.post("/sim/offline?on=true")
    rig.post("/sim/finish")
    rig.post("/sim/restart")  # end and restart happen while Bambuddy cannot see the printer
    await rig.queue("two.gcode")
    await rig.tick()  # offline: nothing is sent
    rig.post("/sim/offline?on=false")
    await rig.tick()
    assert rig.sim.started == ["one.gcode"] and rig.awaiting()


async def test_bambuddy_restart_after_the_print_ended(rig):
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()
    rig.post("/sim/finish")
    rig.poll()
    assert rig.awaiting()
    # The app writes the flag to the database whenever it changes (scheduled on the event loop,
    # which the test loop keeps blocked); run that write now.
    await printer_manager._persist_awaiting_plate_clear(rig.pid, rig.awaiting())

    printer_manager._awaiting_plate_clear.clear()  # Bambuddy restarts: memory is gone ...
    await printer_manager.load_awaiting_plate_clear_from_db()  # ... and is read back from the database
    assert rig.awaiting()
    rig.post("/sim/restart")
    await rig.queue("two.gcode")
    await rig.tick()
    assert rig.sim.started == ["one.gcode"]


async def test_bambuddy_starts_while_the_printer_still_shows_complete(rig):
    """Database flag lost or never set, printer in 'complete': seen for the first time, so ask."""
    await _wait_idle(rig)
    rig.post("/sim/start-local?name=old.gcode")
    rig.post("/sim/finish")
    printer_manager._awaiting_plate_clear.discard(rig.pid)
    rig.client.raw_state = None  # as after a Bambuddy restart
    rig.poll()
    assert rig.awaiting()


async def test_confirming_while_printing_is_refused(rig, async_client):
    await _wait_idle(rig)
    rig.post("/sim/start-local?name=busy.gcode")
    rig.poll()
    r = await async_client.post(f"/api/v1/klipper-jobs/printers/{rig.pid}/plate-cleared")
    assert r.status_code == 409
    assert rig.awaiting()


async def test_confirmation_releases_exactly_one_job(rig, async_client):
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()
    rig.post("/sim/finish")
    rig.post("/sim/restart")
    rig.poll()
    await rig.queue("two.gcode")
    await rig.queue("three.gcode")
    await rig.tick()
    assert rig.sim.started == ["one.gcode"]

    r = await async_client.post(f"/api/v1/klipper-jobs/printers/{rig.pid}/plate-cleared")
    assert r.status_code == 200
    await rig.tick()
    assert rig.sim.started == ["one.gcode", "two.gcode"]
    await rig.tick()
    assert rig.sim.started == ["one.gcode", "two.gcode"]  # three waits for the next confirmation


async def test_queue_list_gives_the_reason_each_job_waits(rig, async_client):
    """The queue page shows why a job is not printing: plate, printer busy, place in line, release."""
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()  # one.gcode is sent, the plate is occupied
    await rig.queue("two.gcode")
    await rig.queue("three.gcode")
    await rig.queue("held.gcode", manual_start=True)
    await rig.tick()

    async def reasons():
        body = (await async_client.get("/api/v1/queue/")).json()
        return {
            f"{j['library_file_name']}.gcode": (j["status"], j["waiting_reason"], j["manual_start"])
            for j in body
            if j["status"] == "pending"
        }

    r = await reasons()
    assert r["two.gcode"] == ("pending", "Printer is busy", False)  # one.gcode is printing
    assert r["three.gcode"][1] == "Printer is busy" and r["held.gcode"][2] is True

    rig.post("/sim/finish")
    rig.post("/sim/restart")
    await rig.tick()
    r = await reasons()
    assert r["two.gcode"][1] == "Waiting for the build plate to be confirmed clear"  # idle, but not confirmed

    assert (await async_client.post(f"/api/v1/klipper-jobs/printers/{rig.pid}/plate-cleared")).status_code == 200
    await rig.tick()
    r = await reasons()
    assert "two.gcode" not in r  # started
    await rig.tick()
    assert (await reasons())["three.gcode"][1] == "Printer is busy"


async def test_release_sorting_and_schedule_never_bypass_the_gate(rig, async_client):
    """Every way to move an item (manual start, drag sorting, scheduled time) still needs the confirmation."""
    await _wait_idle(rig)
    await rig.queue("one.gcode")
    await rig.tick()
    rig.post("/sim/finish")
    rig.post("/sim/restart")
    rig.poll()
    assert rig.awaiting()
    await rig.queue("two.gcode", manual_start=True)
    await rig.queue("three.gcode")
    async with rig.factory() as db:
        two, three = (
            (
                await db.execute(
                    select(PrintQueueItem).where(PrintQueueItem.status == "pending").order_by(PrintQueueItem.id)
                )
            )
            .scalars()
            .all()
        )
        two_id, three_id = two.id, three.id

    # manual start of a waiting item
    assert (await async_client.post(f"/api/v1/queue/{two_id}/start")).status_code == 200
    await rig.tick()
    # drag sorting: put the last one first
    assert (
        await async_client.post(
            "/api/v1/queue/reorder", json={"items": [{"id": three_id, "position": 0}, {"id": two_id, "position": 1}]}
        )
    ).status_code == 200
    # a scheduled time that has passed
    await async_client.patch(f"/api/v1/queue/{three_id}", json={"scheduled_time": "2020-01-01T00:00:00"})
    await rig.tick()
    assert rig.sim.started == ["one.gcode"]  # nothing started: the plate is not confirmed

    assert (await async_client.post(f"/api/v1/klipper-jobs/printers/{rig.pid}/plate-cleared")).status_code == 200
    await rig.tick()
    assert rig.sim.started == ["one.gcode", "three.gcode"]  # the sorted order, one job for one confirmation
