"""What a Klipper printer can do, derived from its Klipper objects.

Klipper printers differ: one has a chamber LED on an ``output_pin``, another on a
``neopixel``, many have none; ``[exclude_object]`` is optional. The card therefore shows
only controls the printer actually has. Detection uses ``/printer/objects/list``; the
light object can be chosen by the user when the guess is ambiguous.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

# Klipper object types that can drive a light, and how each is switched.
_LED_TYPES = ("neopixel", "led", "dotstar", "pca9533", "pca9632")
_PIN_TYPES = ("output_pin",)
_LIGHT_TYPES = _LED_TYPES + _PIN_TYPES
_LIGHT_NAME = re.compile(r"light|lamp|led|illum|chamber", re.IGNORECASE)


@dataclass
class KlipperFeatures:
    light: str | None = None  # full Klipper object name, e.g. "output_pin chamber_light"
    light_candidates: list[str] = field(default_factory=list)  # every light-capable object found
    exclude_object: bool = False  # [exclude_object] configured: objects can be skipped
    part_fan: bool = False  # [fan]: M106 works
    heated_bed: bool = False
    chamber_sensor: bool = False  # a chamber temperature_sensor exists (display only)

    def as_dict(self) -> dict:
        return asdict(self)


def detect_features(objects: list[str], light_override: str | None = None) -> KlipperFeatures:
    """Derive the feature set from ``printer/objects/list``.

    The light is chosen in this order: the user's explicit object (if it exists), else the
    only object whose name looks like a light, else none (the UI then offers the candidates).
    """
    present = set(objects)
    candidates = sorted(o for o in present if o.split(" ", 1)[0] in _LIGHT_TYPES and " " in o)
    named = [o for o in candidates if _LIGHT_NAME.search(o.split(" ", 1)[1])]

    if light_override and light_override in present:
        light = light_override
    elif len(named) == 1:
        light = named[0]
    else:
        light = None

    return KlipperFeatures(
        light=light,
        light_candidates=candidates,
        exclude_object="exclude_object" in present,
        part_fan="fan" in present,
        heated_bed="heater_bed" in present,
        chamber_sensor=any(o.startswith("temperature_sensor ") and "chamber" in o.lower() for o in present),
    )


def light_gcode(obj: str, on: bool, white: bool = True) -> str:
    """G-code that switches the light object on or off.

    LEDs get every colour channel set, so "on" is white light also on strips without a white
    chip (red + green + blue). ``white=False`` leaves ``WHITE`` out for RGB-only strips.
    """
    kind, _, name = obj.partition(" ")
    if kind in _PIN_TYPES:
        return f"SET_PIN PIN={name} VALUE={1 if on else 0}"
    level = 1 if on else 0
    channels = f"RED={level} GREEN={level} BLUE={level}" + (f" WHITE={level}" if white else "")
    return f"SET_LED LED={name} {channels} TRANSMIT=1"


def light_channels(obj: str, status: dict) -> int | None:
    """Colour channels per LED (3 = RGB, 4 = RGBW) from ``color_data``; None if not reported."""
    colors = (status.get(obj) or {}).get("color_data")
    if isinstance(colors, list):
        for px in colors:
            if isinstance(px, list) and px:
                return len(px)
    return None


def read_light_state(obj: str, status: dict) -> bool | None:
    """Current on/off state of the light object from a ``printer/objects/query`` status."""
    data = status.get(obj)
    if not isinstance(data, dict):
        return None
    if "value" in data:  # output_pin
        return bool(data["value"])
    colors = data.get("color_data")  # neopixel & co: list of [r, g, b, (w)] per LED
    if isinstance(colors, list):
        return any(any(ch for ch in px) for px in colors if isinstance(px, list))
    return None


def parse_exclude_object(status: dict) -> tuple[dict[int, dict], list[int]]:
    """``exclude_object`` status -> (printable objects, skipped ids) in Bambuddy's shape.

    Bambuddy identifies objects by integer; Klipper by name. The id is the 1-based
    position in Klipper's object list, which stays fixed for the duration of a print.
    Returns ``({id: {"name", "x", "y"}}, [skipped ids])``.
    """
    data = status.get("exclude_object") or {}
    printable: dict[int, dict] = {}
    by_name: dict[str, int] = {}
    for index, obj in enumerate(data.get("objects") or [], start=1):
        name = str(obj.get("name", f"Object {index}"))
        center = obj.get("center") or [None, None]
        printable[index] = {"name": name, "x": center[0], "y": center[1]}
        by_name[name] = index
    skipped = [by_name[n] for n in (data.get("excluded_objects") or []) if n in by_name]
    return printable, skipped
