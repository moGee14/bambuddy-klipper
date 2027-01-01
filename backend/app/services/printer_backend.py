"""Vendor-neutral printer backend model.

Bambu (MQTT), Klipper (Moonraker) and later vendors (Creality, Anycubic, ...)
differ in protocol but share what Bambuddy needs: status, job control and a
description of the filament system(s) attached. This module holds the neutral
types; protocol clients return them instead of Bambu-shaped AMS dicts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass
class FilamentSlot:
    """One spool position of a filament unit."""

    index: int  # 0-based within the unit
    present: bool = False
    material: str | None = None  # "PLA", "PETG", ...
    color_hex: str | None = None  # "RRGGBB"
    remaining_percent: float | None = None  # None = not reported by the vendor
    active: bool = False  # currently feeding the toolhead


@dataclass
class FilamentUnit:
    """A multi-spool system: Bambu AMS, Creality CFS, Anycubic ACE Pro, ..."""

    unit_id: int
    kind: str  # "ams", "cfs", "ace_pro", "external" (single external spool)
    slots: list[FilamentSlot] = field(default_factory=list)
    humidity_percent: float | None = None
    temperature_c: float | None = None


@dataclass(frozen=True)
class BackendCapabilities:
    """What a printer backend can do; the UI and queue gate on these flags."""

    upload: bool = True
    start: bool = True
    pause_resume: bool = True
    camera: bool = False
    filament_units: bool = False
    # True when the backend accepts "gcode.3mf" projects; False = plain G-code only.
    project_files: bool = False


@runtime_checkable
class PrinterBackend(Protocol):
    """Interface every protocol client implements for PrinterManager."""

    capabilities: BackendCapabilities

    def connect(self) -> None: ...
    def disconnect(self) -> None: ...
    def start_print(self, filename: str, plate_id: int = 1, **options) -> bool: ...
    def stop_print(self) -> bool: ...
    def filament_units(self) -> list[FilamentUnit]: ...
