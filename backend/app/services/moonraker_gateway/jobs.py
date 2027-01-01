"""Held / queued uploads for Klipper printers (gateway modes ``review`` and ``queue``).

The slicer-facing side (``QueueingHandler``) spools an uploaded file to disk and
records a ``KlipperJob``. The printer-facing side (``KlipperJobDispatcher``) sends
queued jobs to the real printer when it is ready.

Plate-clear safety: after a print Klipper stays in ``complete`` (FINISH) until the
next job, and nothing tells Bambuddy the part was removed. The dispatcher therefore
starts the next job by itself only from IDLE. From FINISH/FAILED it waits until
someone calls ``confirm_plate_cleared`` (API or UI), which releases exactly one job.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from pathlib import Path

from sqlalchemy import select

from backend.app.core.config import settings
from backend.app.models.klipper_job import KlipperJob
from backend.app.services.moonraker.client import MoonrakerClient
from backend.app.services.moonraker_gateway.gateway import UploadOutcome

logger = logging.getLogger(__name__)

_READY_STATES = {"IDLE"}
_NEEDS_PLATE_CLEAR = {"FINISH", "FAILED"}


def spool_dir(printer_id: int) -> Path:
    path = settings.base_dir / "klipper_jobs" / str(printer_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


class QueueingHandler:
    """Gateway handler that stores uploads instead of forwarding them."""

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
        # uuid prefix: two uploads of "part.gcode" must not overwrite each other
        target = spool_dir(self.printer_id) / f"{uuid.uuid4().hex[:8]}-{filename}"
        await asyncio.to_thread(shutil.copyfile, path, target)
        status = "queued" if (self._auto and print_requested) else "held"
        async with self._session_factory() as db:
            db.add(
                KlipperJob(
                    printer_id=self.printer_id,
                    filename=f"{directory}/{filename}" if directory else filename,
                    stored_path=str(target),
                    size_bytes=target.stat().st_size,
                    print_requested=print_requested,
                    plateindex=plateindex,
                    status=status,
                )
            )
            await db.commit()
        # print_queued=true only when the slicer asked to print: Orca then skips /printer/print/start.
        return UploadOutcome(stored_path=f"{directory}/{filename}" if directory else filename, queued=print_requested)

    async def start_print(self, filename: str, plateindex: str | None = None) -> bool:
        """Explicit start after a plain upload: release the newest held job of that name."""
        async with self._session_factory() as db:
            job = (
                await db.execute(
                    select(KlipperJob)
                    .where(
                        KlipperJob.printer_id == self.printer_id,
                        KlipperJob.filename == filename,
                        KlipperJob.status == "held",
                    )
                    .order_by(KlipperJob.id.desc())
                )
            ).scalars().first()
            if job is None:
                return False
            job.print_requested = True
            job.plateindex = plateindex
            if self._auto:
                job.status = "queued"
            await db.commit()
        return True


class KlipperJobDispatcher:
    """Sends queued jobs to idle printers. One instance, one polling task."""

    def __init__(self, session_factory, printer_manager, interval: float = 3.0):
        self._session_factory = session_factory
        self._printer_manager = printer_manager
        self._interval = interval
        self._task: asyncio.Task | None = None
        self._plate_cleared: set[int] = set()  # printer ids released for one dispatch from FINISH/FAILED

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
        self._plate_cleared.add(printer_id)

    async def _loop(self) -> None:
        while True:
            try:
                await self.dispatch_once()
            except Exception:
                logger.exception("Klipper job dispatch failed")
            await asyncio.sleep(self._interval)

    async def dispatch_once(self) -> None:
        async with self._session_factory() as db:
            printer_ids = (
                await db.execute(select(KlipperJob.printer_id).where(KlipperJob.status == "queued").distinct())
            ).scalars().all()
        for printer_id in printer_ids:
            await self._dispatch_printer(printer_id)

    async def _dispatch_printer(self, printer_id: int) -> None:
        client = self._printer_manager.get_client(printer_id)
        if client is None or not client.state.connected:
            return
        state = client.state.state
        if state in _NEEDS_PLATE_CLEAR:
            if printer_id not in self._plate_cleared:
                return
        elif state not in _READY_STATES:
            return  # printing, paused or unknown

        async with self._session_factory() as db:
            job = (
                await db.execute(
                    select(KlipperJob)
                    .where(KlipperJob.printer_id == printer_id, KlipperJob.status == "queued")
                    .order_by(KlipperJob.id)
                )
            ).scalars().first()
            if job is None:
                return
            job.status = "sending"
            await db.commit()
            job_id, stored, plateindex = job.id, Path(job.stored_path), job.plateindex
            directory, _, name = job.filename.rpartition("/")

        self._plate_cleared.discard(printer_id)
        error: str | None = None
        try:
            # Upload first, then start explicitly: the start call carries the plate index of a 3MF,
            # and the file's path as the printer reports it.
            reply = await asyncio.to_thread(client.upload_file, stored, name, directory=directory or None)
            remote = (reply.get("item") or {}).get("path") or (f"{directory}/{name}" if directory else name)
            if not await asyncio.to_thread(client.start_print, remote, plateindex=plateindex):
                raise RuntimeError("printer refused to start the print")
        except Exception as exc:
            error = str(exc)

        async with self._session_factory() as db:
            row = await db.get(KlipperJob, job_id)
            row.status = "failed" if error else "sent"
            row.error = error
            await db.commit()
        if error:
            logger.warning("Klipper job %s for printer %s failed: %s", job_id, printer_id, error)
        else:
            stored.unlink(missing_ok=True)  # the printer has the file now
