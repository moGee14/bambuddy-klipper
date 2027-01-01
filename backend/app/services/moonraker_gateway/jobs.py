"""Uploads for Klipper printers (gateway modes ``review`` and ``queue``) as print-queue items.

The slicer-facing side (``QueueingHandler``) turns an uploaded file into a library file and a
``PrintQueueItem`` (see ``services/klipper_queue``), so it shows on the normal queue page. The
printer-facing side (``KlipperJobDispatcher``) sends those items to the real printer when it is
ready; the Bambu scheduler skips them.

Plate-clear safety: nothing tells Bambuddy that a finished part was removed, and
Klipper's own state cannot be trusted for it (a restart turns ``complete`` into
``standby``, ``cancelled`` reads as idle). The gate is therefore Bambuddy's persistent
"awaiting plate clear" flag (``printer_manager``): it is raised by every sign of a job
(the client reports printing, paused, complete, cancelled, error), survives restarts, and
only an explicit confirmation lowers it. The dispatcher starts a job only when the flag is
down and the printer is connected and not printing; it raises the flag again when it sends
one, so every confirmation releases exactly one job. In doubt it waits.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from backend.app.core.config import settings
from backend.app.models.klipper_job import KlipperJob
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services import klipper_queue
from backend.app.services.moonraker.client import MoonrakerClient
from backend.app.services.moonraker_gateway.gateway import UploadOutcome

logger = logging.getLogger(__name__)

# States a job may be sent from (once the plate is confirmed). RUNNING, PAUSE and unknown never are.
_READY_STATES = {"IDLE", "FINISH", "FAILED"}


def spool_dir(printer_id: int) -> Path:
    path = settings.base_dir / "klipper_jobs" / str(printer_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


class QueueingHandler:
    """Gateway handler that queues uploads instead of forwarding them."""

    def __init__(self, printer_id: int, client: MoonrakerClient, session_factory, *, auto_dispatch: bool):
        self.printer_id = printer_id
        self._client = client
        self._session_factory = session_factory
        self._auto = auto_dispatch  # True = "queue" mode, False = "review" mode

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
        # Review mode: every upload waits for a person. Queue mode: an upload the slicer asked to
        # print is ready at once; a plain upload waits for the slicer's explicit start.
        manual = not (self._auto and print_requested)
        async with self._session_factory() as db:
            await klipper_queue.add_upload_to_queue(
                db, self.printer_id, path, filename, directory=directory, plateindex=plateindex, manual_start=manual
            )
            await db.commit()
        # print_queued=true only when the slicer asked to print: Orca then skips /printer/print/start.
        return UploadOutcome(stored_path=f"{directory}/{filename}" if directory else filename, queued=print_requested)

    async def start_print(self, filename: str, plateindex: str | None = None) -> bool:
        """Explicit start after a plain upload: in queue mode release the newest waiting item of that name."""
        if not self._auto:
            return False  # review mode: only a person releases
        async with self._session_factory() as db:
            ok = await klipper_queue.release_by_filename(db, self.printer_id, filename)
            await db.commit()
        return ok


# How long a started item may show a printer that is not printing before it is closed as failed:
# Klipper needs a moment between the start command and "printing".
_START_GRACE_SECONDS = 30


class KlipperJobDispatcher:
    """Sends queued items to Klipper printers. One instance, one polling task.

    Rules (all of them, every time): the item is pending, not waiting for release
    (``manual_start``), not scheduled for later; the printer is connected and neither printing nor in
    an unknown state; and the build plate is confirmed clear, i.e. the persistent
    awaiting-plate-clear flag is down. In doubt it waits. Each printer gets its items in queue order.
    """

    def __init__(self, session_factory, printer_manager, interval: float = 3.0):
        self._session_factory = session_factory
        self._printer_manager = printer_manager
        self._interval = interval
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="klipper-job-dispatcher")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def confirm_plate_cleared(self, printer_id: int) -> None:
        """The user says the plate is empty: lowers the persistent flag (the only way it goes down)."""
        logger.info("Plate confirmed clear for Klipper printer %s", printer_id)
        self._printer_manager.set_awaiting_plate_clear(printer_id, False)

    async def _loop(self) -> None:
        try:
            await migrate_klipper_jobs(self._session_factory)
        except Exception:
            logger.exception("Moving old Klipper jobs into the queue failed")
        while True:
            try:
                await self.dispatch_once()
            except Exception:
                logger.exception("Klipper job dispatch failed")
            await asyncio.sleep(self._interval)

    async def dispatch_once(self) -> None:
        async with self._session_factory() as db:
            printer_ids = (
                (
                    await db.execute(
                        select(PrintQueueItem.printer_id)
                        .join(Printer, Printer.id == PrintQueueItem.printer_id)
                        .where(Printer.backend_type == "klipper", PrintQueueItem.status.in_(("pending", "printing")))
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
        for printer_id in printer_ids:
            await self._close_finished(printer_id)
            await self._dispatch_printer(printer_id)

    async def _close_finished(self, printer_id: int) -> None:
        """Close the running item when Klipper shows that the print is over and no completion event did.

        A cancelled print is reported as idle, so the normal completion event never comes for it.
        """
        client = self._printer_manager.get_client(printer_id)
        if client is None or not client.state.connected:
            return
        raw = getattr(client, "raw_state", None)
        async with self._session_factory() as db:
            item = (
                (
                    await db.execute(
                        select(PrintQueueItem).where(
                            PrintQueueItem.printer_id == printer_id, PrintQueueItem.status == "printing"
                        )
                    )
                )
                .scalars()
                .first()
            )
            if item is None:
                return
            age = (
                datetime.now(timezone.utc)
                - (
                    item.started_at.replace(tzinfo=timezone.utc)
                    if item.started_at and item.started_at.tzinfo is None
                    else item.started_at or datetime.now(timezone.utc)
                )
            ).total_seconds()
            if raw == "cancelled":
                item.status, item.error_message = "cancelled", None
            elif raw == "standby" and age > _START_GRACE_SECONDS:
                item.status, item.error_message = (
                    "failed",
                    "The printer is no longer printing (Klipper restarted or the job never started)",
                )
            else:
                return
            item.completed_at = datetime.now(timezone.utc)
            await db.commit()
            logger.info("Klipper queue item %s closed as %s (printer reports %s)", item.id, item.status, raw)

    async def _set_reason(self, db, items: list[PrintQueueItem], reason: str | None) -> None:
        changed = False
        for item in items:
            if item.waiting_reason != reason:
                item.waiting_reason = reason
                changed = True
        if changed:
            await db.commit()

    async def _dispatch_printer(self, printer_id: int) -> None:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as db:
            items = (
                (
                    await db.execute(
                        select(PrintQueueItem)
                        .where(
                            PrintQueueItem.printer_id == printer_id,
                            PrintQueueItem.status == "pending",
                            PrintQueueItem.manual_start.is_(False),
                            PrintQueueItem.dispatching_at.is_(None),
                        )
                        .order_by(PrintQueueItem.position, PrintQueueItem.id)
                    )
                )
                .scalars()
                .all()
            )
            due = []
            for item in items:
                sched = item.scheduled_time
                if sched is not None and sched.tzinfo is None:
                    sched = sched.replace(tzinfo=timezone.utc)
                if sched is None or sched <= now:
                    due.append(item)
                elif item.waiting_reason is not None:
                    item.waiting_reason = None  # waits for its time, not for a printer
            if not due:
                await db.commit()
                return

            client = self._printer_manager.get_client(printer_id)
            reason: str | None = None
            if client is None or not client.state.connected:
                reason = "Printer not connected"
            elif client.state.state not in _READY_STATES:
                reason = "Printer is busy" if client.state.state in ("RUNNING", "PAUSE") else "Printer state unknown"
            elif self._printer_manager.is_awaiting_plate_clear(printer_id):
                reason = "Waiting for the build plate to be confirmed clear"
            if reason is not None:
                await self._set_reason(db, due, reason)
                return

            item = due[0]
            await self._set_reason(db, due[1:], "Waiting for the earlier job of this printer")
            # This confirmation is used up by the item about to start; the plate is occupied again
            # from here on (also when the start fails: one more click beats a collision).
            self._printer_manager.set_awaiting_plate_clear(printer_id, True)
            item.dispatching_at = now
            item.waiting_reason = None
            await db.commit()
            item_id = item.id
            library_file = await db.get(LibraryFile, item.library_file_id)
            from backend.app.api.routes.library import to_absolute_path

            stored = to_absolute_path(library_file.file_path) if library_file else None
            directory, _, name = (item.remote_path or (library_file.filename if library_file else "")).rpartition("/")
            plateindex = str(item.plate_id) if item.plate_id else None

        error: str | None = None
        try:
            if stored is None or not stored.exists():
                raise RuntimeError("the file is no longer in the library")
            # Upload first, then start explicitly: the start call carries the plate index of a 3MF,
            # and the file's path as the printer reports it.
            reply = await asyncio.to_thread(client.upload_file, stored, name, directory=directory or None)
            remote = (reply.get("item") or {}).get("path") or (f"{directory}/{name}" if directory else name)
            if not await asyncio.to_thread(client.start_print, remote, plateindex=plateindex):
                raise RuntimeError("printer refused to start the print")
        except Exception as exc:
            error = str(exc)

        async with self._session_factory() as db:
            row = await db.get(PrintQueueItem, item_id)
            if row is not None:
                row.dispatching_at = None
                if error:
                    row.status, row.error_message, row.completed_at = "failed", error, datetime.now(timezone.utc)
                else:
                    row.status, row.started_at = "printing", datetime.now(timezone.utc)
                await db.commit()
        if error:
            logger.warning("Klipper queue item %s for printer %s failed: %s", item_id, printer_id, error)


async def migrate_klipper_jobs(session_factory) -> int:
    """Turn the old ``KlipperJob`` rows (before uploads became queue items) into queue items.

    Idempotent: a migrated row is marked ``migrated`` and never looked at again. Waiting, sending
    and failed rows keep waiting for a person (a send that was interrupted may or may not have
    started); queued rows stay ready. Rows whose spooled file is gone are marked migrated, too.
    """
    moved = 0
    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(KlipperJob)
                    .where(KlipperJob.status.in_(("held", "queued", "sending", "failed")))
                    .order_by(KlipperJob.id)
                )
            )
            .scalars()
            .all()
        )
        for job in rows:
            spooled = Path(job.stored_path)
            if not spooled.exists():
                job.status = "migrated"
                continue
            directory, _, name = job.filename.rpartition("/")
            item = await klipper_queue.add_upload_to_queue(
                db,
                job.printer_id,
                spooled,
                name,
                directory=directory or None,
                plateindex=job.plateindex,
                manual_start=job.status != "queued",
            )
            if job.status == "failed":
                item.status, item.error_message, item.completed_at = "failed", job.error, datetime.now(timezone.utc)
            spooled.unlink(missing_ok=True)
            job.status = "migrated"
            moved += 1
        await db.commit()
    if moved:
        logger.info("Moved %d Klipper upload(s) into the print queue", moved)
    return moved
