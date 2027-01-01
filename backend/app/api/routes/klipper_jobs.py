"""Uploads held or queued by a Klipper printer's gateway (modes ``review`` / ``queue``)."""

import asyncio
import logging
from datetime import datetime
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequestPrinterScope, RequirePermissionIfAuthEnabled, RequirePrinterPermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.models.klipper_job import KlipperJob
from backend.app.models.printer import Printer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/klipper-jobs", tags=["klipper-jobs"])


class KlipperJobResponse(BaseModel):
    id: int
    printer_id: int
    filename: str
    size_bytes: int
    print_requested: bool
    status: str
    error: str | None = None
    created_at: datetime | None = None
    # Filled by the list route: printer name and why the job is not printing yet
    printer_name: str | None = None
    waiting_reason: str | None = None
    # The job waits only for the build-plate confirmation (shows the confirm button)
    awaiting_plate_clear: bool = False

    model_config = {"from_attributes": True}


def waiting_reason(job: KlipperJob, awaiting_plate: bool, state, connected: bool) -> str | None:
    """Why a job is not printing yet, in the words the queue page shows.

    ``state`` is the printer's mapped state (IDLE, RUNNING, ...). Mirrors the dispatcher's
    rules: it sends only while connected, not printing, and with the plate confirmed.
    """
    if job.status == "held":
        return "waiting_for_release"
    if job.status != "queued":
        return None
    if not connected:
        return "printer_offline"
    if state in ("RUNNING", "PAUSE"):
        return "printer_busy"
    if state not in ("IDLE", "FINISH", "FAILED"):
        return "printer_state_unknown"
    if awaiting_plate:
        return "waiting_for_plate_clear"
    return "next_in_line"


async def _job_or_404(db: AsyncSession, job_id: int, scope: PrinterScope) -> KlipperJob:
    """The job, or 404 when it does not exist or belongs to a printer outside the caller's scope.

    Job routes have ``{job_id}`` in the path, not ``{printer_id}``, so the path-based
    ``RequirePrinterPermissionIfAuthEnabled`` cannot be used on them (it demands a
    ``printer_id`` parameter and answered 422 "Field required"). The scope is checked here
    against the printer the job belongs to instead.
    """
    job = await db.get(KlipperJob, job_id)
    if job is None or not scope.allows(job.printer_id):
        raise HTTPException(404, "Job not found")
    return job


@router.get("/", response_model=list[KlipperJobResponse])
async def list_jobs(
    printer_id: int | None = None,
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    from backend.app.services.printer_manager import printer_manager

    query = select(KlipperJob).order_by(KlipperJob.id.desc()).limit(200)
    if printer_id is not None:
        printer_scope.ensure(printer_id)
        query = query.where(KlipperJob.printer_id == printer_id)
    if (clause := printer_scope.where_strict(KlipperJob.printer_id)) is not None:
        query = query.where(clause)
    jobs = (await db.execute(query)).scalars().all()
    names = dict((await db.execute(select(Printer.id, Printer.name))).all())
    first_queued: dict[int, int] = {}  # printer id -> id of the job the dispatcher sends next
    for job in sorted(jobs, key=lambda j: j.id):
        if job.status == "queued":
            first_queued.setdefault(job.printer_id, job.id)
    out = []
    for job in jobs:
        status = printer_manager.get_status(job.printer_id)
        reason = waiting_reason(
            job,
            printer_manager.is_awaiting_plate_clear(job.printer_id),
            getattr(status, "state", None),
            bool(getattr(status, "connected", False)),
        )
        if job.status == "queued" and first_queued.get(job.printer_id) != job.id:
            reason = "waiting_in_line"  # another job of this printer is sent first
        item = KlipperJobResponse.model_validate(job)
        item.printer_name = names.get(job.printer_id)
        item.waiting_reason = reason
        item.awaiting_plate_clear = reason == "waiting_for_plate_clear"
        out.append(item)
    return out


@router.post("/{job_id}/release", response_model=KlipperJobResponse)
async def release_job(
    job_id: int,
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    printer_scope: PrinterScope = RequestPrinterScope,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Approve a held job: it is sent as soon as the printer is ready."""
    job = await _job_or_404(db, job_id, printer_scope)
    if job.status not in ("held", "failed"):
        raise HTTPException(409, f"Job is {job.status}, not releasable")
    job.status, job.error, job.print_requested = "queued", None, True
    await db.commit()
    await db.refresh(job)
    return job


@router.delete("/{job_id}")
async def delete_job(
    job_id: int,
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    printer_scope: PrinterScope = RequestPrinterScope,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    job = await _job_or_404(db, job_id, printer_scope)
    if job.status == "sending":
        raise HTTPException(409, "Job is being sent")
    Path(job.stored_path).unlink(missing_ok=True)
    await db.delete(job)
    await db.commit()
    return {"status": "deleted"}


@router.post("/printers/{printer_id}/plate-cleared")
async def plate_cleared(
    printer_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Confirm the build plate is empty: lowers the persistent flag, so the queue may start one job."""
    from backend.app.services.printer_manager import printer_manager

    if await db.get(Printer, printer_id) is None:
        raise HTTPException(404, "Printer not found")
    state = printer_manager.get_status(printer_id)
    if state is not None and state.state in ("RUNNING", "PAUSE"):
        # The plate is in use; a confirmation now would be a misclick and would release the next job.
        raise HTTPException(409, "The printer is printing; the plate cannot be confirmed clear")
    logger.info("Plate confirmed clear for Klipper printer %s via the API", printer_id)
    printer_manager.set_awaiting_plate_clear(printer_id, False)
    return {"status": "ok"}


@router.get("/printers/{printer_id}/filament-units")
async def filament_units(
    printer_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_READ),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Filament systems of a Klipper printer (QIDI Box, external spool) in the vendor-neutral shape."""
    from backend.app.services.printer_manager import printer_manager

    printer = await db.get(Printer, printer_id)
    if printer is None or printer.backend_type != "klipper":
        raise HTTPException(404, "Klipper printer not found")
    client = printer_manager.get_client(printer_id)
    if client is None:
        raise HTTPException(503, "Printer not connected")
    try:
        units = await asyncio.to_thread(client.filament_units)
        polar = await asyncio.to_thread(client.polar_cooler_enabled)
    except Exception as exc:
        raise HTTPException(502, f"Printer did not answer: {exc}") from exc
    return {"units": [asdict(u) for u in units], "polar_cooler_enabled": polar}
