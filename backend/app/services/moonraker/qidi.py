"""QIDI Box / external spool read-out from a QIDI printer's Moonraker.

Format taken from QIDI's published config (QIDITECH/QIDI_PLUS4 ``officiall_filas_list.cfg``,
``saved_variables.cfg``) and from OrcaSlicer's ``QidiPrinterAgent.cpp``. It has not been
checked against a real printer; see docs/klipper-hardware-test-list.md.

Data sources (all plain Moonraker reads):

* ``/printer/objects/query?save_variables=variables&multi_color_controller=box,extra
  &box_stepper slotN=runout_button`` (N = 0..15): slot variables and filament presence
* ``/server/files/config/officiall_filas_list.cfg``: ``[colordict]`` (index -> ``#RRGGBB``)
  and ``[filaN]`` sections (index -> material name)

Slot variables: ``box_count`` (1..4 boxes of 4 slots), ``color_slotN`` and ``filament_slotN``
(dictionary indexes on older firmware; newer firmware stores a hex colour list / a string
and reports details under ``multi_color_controller.box``). A slot holds filament when
``box_stepper slotN.runout_button == 0``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote

from backend.app.services.printer_backend import FilamentSlot, FilamentUnit

SLOTS_PER_BOX = 4
MAX_SLOTS = 16


@dataclass
class QidiDictionaries:
    colors: dict[int, str] = field(default_factory=dict)  # index -> "RRGGBB"
    filaments: dict[int, str] = field(default_factory=dict)  # index -> material name


def parse_filament_list(text: str) -> QidiDictionaries:
    """Parse ``officiall_filas_list.cfg`` (INI-like, ``=`` separated, ``#`` comments)."""
    result = QidiDictionaries()
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            section = line.strip("[]").strip()
            continue
        key, sep, value = (p.strip() for p in line.partition("="))
        if not sep:
            continue
        if section == "colordict" and key.isdigit():
            result.colors[int(key)] = value.lstrip("#").upper()
        elif (m := re.fullmatch(r"fila(\d+)", section)) and key == "filament":
            result.filaments[int(m.group(1))] = value
    return result


def slot_query_path() -> str:
    """Moonraker query covering save_variables, the box controller and every slot's runout sensor."""
    path = "/printer/objects/query?save_variables=variables&multi_color_controller=box,extra"
    for i in range(MAX_SLOTS):
        path += f"&{quote(f'box_stepper slot{i}')}=runout_button"
    return path


def build_units(status: dict, dicts: QidiDictionaries) -> list[FilamentUnit]:
    """Turn a ``result.status`` object into one FilamentUnit per QIDI Box, plus the external spool."""
    variables = (status.get("save_variables") or {}).get("variables") or {}
    box_count = max(0, min(int(variables.get("box_count", 1) or 0), MAX_SLOTS // SLOTS_PER_BOX))
    controller = status.get("multi_color_controller") or {}
    box_info = controller.get("box") or {}

    units: list[FilamentUnit] = []
    for box in range(box_count):
        unit = FilamentUnit(unit_id=box, kind="qidi_box")
        for pos in range(SLOTS_PER_BOX):
            i = box * SLOTS_PER_BOX + pos
            runout = (status.get(f"box_stepper slot{i}") or {}).get("runout_button")
            present = runout == 0  # button released = filament inserted
            slot = FilamentSlot(index=pos, present=present)
            if present:
                slot.material, slot.color_hex = _material_and_color(variables, box_info, dicts, i)
            unit.slots.append(slot)
        units.append(unit)

    ext = (controller.get("extra") or {}).get("filament_info")
    if isinstance(ext, dict) and str(ext.get("filament_type", "")).strip():
        colors = ext.get("colors") or ext.get("color") or []
        units.append(
            FilamentUnit(
                unit_id=255,
                kind="external",
                slots=[
                    FilamentSlot(
                        index=0,
                        present=True,
                        material=str(ext["filament_type"]).strip(),
                        color_hex=_first_hex(colors),
                    )
                ],
            )
        )
    return units


def _material_and_color(variables: dict, box_info: dict, dicts: QidiDictionaries, i: int) -> tuple[str, str | None]:
    filament = variables.get(f"filament_slot{i}", 1)
    color = variables.get(f"color_slot{i}", 1)

    material = dicts.filaments.get(filament, "PLA") if isinstance(filament, int) else "PLA"
    if isinstance(filament, str):  # newer firmware: details live in the box controller
        decoded = box_info.get(f"box{i // SLOTS_PER_BOX}_filament_info_{i % SLOTS_PER_BOX}_filament_type")
        if isinstance(decoded, str) and decoded.strip():
            material = decoded.strip()

    if isinstance(color, list):
        hex_color = _first_hex(color)
    elif isinstance(color, int):
        hex_color = dicts.colors.get(color)
    else:
        hex_color = None
    return material, hex_color


def _first_hex(colors) -> str | None:
    if isinstance(colors, list) and colors and isinstance(colors[0], str):
        return colors[0].lstrip("#").upper()[:8] or None
    return None


def polar_cooler_enabled(status: dict) -> bool | None:
    """The ``enable_polar_cooler`` save variable; None when the firmware has none."""
    value = ((status.get("save_variables") or {}).get("variables") or {}).get("enable_polar_cooler")
    return None if value is None else bool(value)
