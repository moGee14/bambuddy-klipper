"""Klipper printers: build-plate confirmation and filament units.

Uploads of the gateway modes ``review`` / ``queue`` are ordinary print-queue items (``/queue``).
"""

import asyncio
import logging
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePrinterPermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.printer import Printer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/klipper-jobs", tags=["klipper-jobs"])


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
