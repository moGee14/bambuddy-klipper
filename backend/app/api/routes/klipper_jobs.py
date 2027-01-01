"""Uploads held or queued by a Klipper printer's gateway (modes ``review`` / ``queue``)."""

import asyncio
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePrinterPermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.klipper_job import KlipperJob
from backend.app.models.printer import Printer

router = APIRouter(prefix="/klipper-jobs", tags=["klipper-jobs"])


class KlipperJobResponse(BaseModel):
    id: int
    printer_id: int
    filename: str
    size_bytes: int
    print_requested: bool
    status: str
    error: str | None = None

    model_config = {"from_attributes": True}


async def _job_or_404(db: AsyncSession, job_id: int) -> KlipperJob:
    job = await db.get(KlipperJob, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


@router.get("/", response_model=list[KlipperJobResponse])
async def list_jobs(
    printer_id: int | None = None,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_READ),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    query = select(KlipperJob).order_by(KlipperJob.id.desc()).limit(200)
    if printer_id is not None:
        query = query.where(KlipperJob.printer_id == printer_id)
    return (await db.execute(query)).scalars().all()


@router.post("/{job_id}/release", response_model=KlipperJobResponse)
async def release_job(
    job_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Approve a held job: it is sent as soon as the printer is ready."""
    job = await _job_or_404(db, job_id)
    if job.status not in ("held", "failed"):
        raise HTTPException(409, f"Job is {job.status}, not releasable")
    job.status, job.error, job.print_requested = "queued", None, True
    await db.commit()
    await db.refresh(job)
    return job


@router.delete("/{job_id}")
async def delete_job(
    job_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    job = await _job_or_404(db, job_id)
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
    """Confirm the build plate is empty: lets the queue start one job from FINISH/FAILED."""
    from backend.app.services.moonraker_gateway.service import klipper_gateway_service

    if await db.get(Printer, printer_id) is None:
        raise HTTPException(404, "Printer not found")
    if klipper_gateway_service.dispatcher is None:
        raise HTTPException(503, "Job dispatcher not running")
    klipper_gateway_service.dispatcher.confirm_plate_cleared(printer_id)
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
