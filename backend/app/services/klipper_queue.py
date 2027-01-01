"""Klipper uploads as ordinary print-queue items.

A file a slicer uploads to a Klipper printer's gateway (modes ``review`` / ``queue``) becomes a
library file (raw G-code, with preview and print data read from the slicer's comments) and a
``PrintQueueItem`` for that printer. The Bambu scheduler never sees these items (see
``klipper_printer_filter``); ``KlipperJobDispatcher`` sends them, with the build-plate gate.
"""

from __future__ import annotations

import logging
import re
import shutil
import uuid
from pathlib import Path

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer

logger = logging.getLogger(__name__)

# G-code comments are read from the start (slicer header, thumbnails) and the end
# (OrcaSlicer / PrusaSlicer print their settings and totals there).
_HEAD_BYTES = 256 * 1024
_TAIL_BYTES = 256 * 1024

_DURATION = re.compile(r"(\d+(?:\.\d+)?)\s*([dhms])")
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def klipper_printer_filter():
    """SQL condition: the item is not for a Klipper printer (Bambu scheduler selection).

    Items without a printer (model-based) are Bambu jobs by definition: Klipper uploads are
    always pinned to their printer.
    """
    klipper_ids = select(Printer.id).where(Printer.backend_type == "klipper")
    return or_(PrintQueueItem.printer_id.is_(None), PrintQueueItem.printer_id.not_in(klipper_ids))


def _seconds(text: str) -> int | None:
    """``1d 2h 3m 4s`` / ``13m 58s`` -> seconds."""
    total = sum(float(n) * _UNIT_SECONDS[u] for n, u in _DURATION.findall(text))
    return int(total) if total > 0 else None


def _floats(text: str) -> list[float]:
    out = []
    for part in re.split(r"[;,\s]+", text.strip()):
        try:
            out.append(float(part))
        except ValueError:
            continue
    return out


def parse_gcode_metadata(path: Path) -> dict:
    """Print time, filament and geometry from the slicer's G-code comments.

    Understands OrcaSlicer / BambuStudio / PrusaSlicer / SuperSlicer (``; key = value`` blocks),
    and Cura's ``;TIME:``. Returns the keys of the library's ``file_metadata`` that the queue
    shows; what the file does not say is left out.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            head = fh.read(_HEAD_BYTES)
            tail = b""
            if size > _HEAD_BYTES:
                fh.seek(max(_HEAD_BYTES, size - _TAIL_BYTES))
                tail = fh.read()
    except OSError:
        return {}
    lines = (head + b"\n" + tail).decode("utf-8", errors="ignore").splitlines()

    found: dict[str, str] = {}
    cura_time: int | None = None
    for raw in lines:
        line = raw.strip()
        if not line.startswith(";") or line.startswith("; thumbnail") or len(line) > 400:
            continue
        body = line.lstrip(";").strip()
        if body.startswith("TIME:"):  # Cura: seconds
            try:
                cura_time = int(float(body[5:]))
            except ValueError:
                pass
            continue
        key, sep, value = body.partition("=")
        if not sep:
            key, sep, value = body.partition(":")
        if sep:
            found.setdefault(key.strip().lower(), value.strip())

    meta: dict = {}
    seconds = None
    for key in ("estimated printing time (normal mode)", "model printing time", "total estimated time"):
        if key in found and (seconds := _seconds(found[key])):
            break
    meta_time = seconds or cura_time
    if meta_time:
        meta["print_time_seconds"] = meta_time

    for key in ("filament used [g]", "total filament weight [g]", "total filament used [g]"):
        if key in found and (grams := sum(_floats(found[key]))) > 0:
            meta["filament_used_grams"] = round(grams, 2)
            break
    if "filament_type" in found:
        types = [t for t in (x.strip() for x in found["filament_type"].split(";")) if t]
        if types:
            meta["filament_type"] = ", ".join(dict.fromkeys(types))
    if "filament_colour" in found:
        colours = [c for c in (x.strip().strip('"') for x in found["filament_colour"].split(";")) if c]
        if colours:
            meta["filament_color"] = ",".join(dict.fromkeys(colours))
    for src, dst in (("layer_height", "layer_height"), ("nozzle_diameter", "nozzle_diameter")):
        if src in found and (values := _floats(found[src])):
            meta[dst] = values[0]
    if "printer_model" in found and found["printer_model"]:
        meta["sliced_for_model"] = found["printer_model"]
    return meta


async def add_upload_to_queue(
    db: AsyncSession,
    printer_id: int,
    source: Path,
    filename: str,
    *,
    directory: str | None,
    plateindex: str | None,
    manual_start: bool,
) -> PrintQueueItem:
    """Store the uploaded file in the library and queue it for a Klipper printer.

    ``manual_start`` True = waits for release (review mode, or an upload the slicer did not ask to
    print). The caller commits.
    """
    from backend.app.api.routes.library import (
        extract_gcode_thumbnail,
        get_library_files_dir,
        get_library_thumbnails_dir,
        to_relative_path,
    )
    from backend.app.services.queue_position import next_queue_position

    suffix = ".gcode.3mf" if filename.lower().endswith(".gcode.3mf") else Path(filename).suffix or ".gcode"
    stored = get_library_files_dir() / f"{uuid.uuid4().hex}{suffix}"
    shutil.copyfile(source, stored)

    is_gcode = not filename.lower().endswith(".3mf")
    meta = parse_gcode_metadata(stored) if is_gcode else {}
    # No ``print_name``: the startup migration strips it from every library file, so the queue would
    # show the name without the extension before a restart and with it afterwards. The file name
    # (as for every other library file) is the one stable label.
    thumbnail = None
    if is_gcode and (png := extract_gcode_thumbnail(stored)):
        thumb = get_library_thumbnails_dir() / f"{uuid.uuid4().hex}.png"
        thumb.write_bytes(png)
        thumbnail = to_relative_path(thumb)

    library_file = LibraryFile(
        filename=filename,
        file_path=to_relative_path(stored),
        file_type="gcode" if is_gcode else "gcode.3mf",
        file_size=stored.stat().st_size,
        thumbnail_path=thumbnail,
        file_metadata=meta,
        notes=None,
    )
    db.add(library_file)
    await db.flush()

    plate = int(plateindex) if plateindex and str(plateindex).isdigit() else None
    item = PrintQueueItem(
        printer_id=printer_id,
        library_file_id=library_file.id,
        position=await next_queue_position(db),
        manual_start=manual_start,
        status="pending",
        plate_id=plate,
        print_time_seconds=meta.get("print_time_seconds"),
        remote_path=f"{directory}/{filename}" if directory else None,
    )
    db.add(item)
    await db.flush()
    logger.info("Klipper upload %s queued as item %s for printer %s", filename, item.id, printer_id)
    return item


async def release_by_filename(db: AsyncSession, printer_id: int, remote_name: str) -> bool:
    """A plain upload followed by the slicer's explicit start: release the newest waiting item of that name."""
    item = (
        (
            await db.execute(
                select(PrintQueueItem)
                .join(LibraryFile, LibraryFile.id == PrintQueueItem.library_file_id)
                .where(
                    PrintQueueItem.printer_id == printer_id,
                    PrintQueueItem.status == "pending",
                    PrintQueueItem.manual_start.is_(True),
                    or_(
                        PrintQueueItem.remote_path == remote_name,
                        and_(PrintQueueItem.remote_path.is_(None), LibraryFile.filename == remote_name),
                    ),
                )
                .order_by(PrintQueueItem.id.desc())
            )
        )
        .scalars()
        .first()
    )
    if item is None:
        return False
    item.manual_start = False
    return True


async def count_open(db: AsyncSession, printer_id: int) -> int:
    return (
        await db.execute(
            select(func.count(PrintQueueItem.id)).where(
                PrintQueueItem.printer_id == printer_id, PrintQueueItem.status.in_(("pending", "printing"))
            )
        )
    ).scalar_one()
