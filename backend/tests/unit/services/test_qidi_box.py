"""QIDI Box read-out from Moonraker data (shapes taken from QIDI's config and Orca's agent)."""

import httpx

from backend.app.services.moonraker import MoonrakerClient
from backend.app.services.moonraker import qidi

CFG = """
[fila1]
filament = PLA
type = PLA
[fila6]
filament = PETG Tough
type = PETG
[colordict]
1 = #FAFAFA
4 = #5CF30F
"""


def _status():
    return {
        "save_variables": {"variables": {"box_count": 1, "filament_slot0": 1, "color_slot0": 4,
                                           "filament_slot1": 6, "color_slot1": 1,
                                           "filament_slot2": "plain", "color_slot2": ["#ff0000", "#00ff00"]}},
        "multi_color_controller": {
            "box": {"box0_filament_info_2_filament_type": "PETG-CF"},
            "extra": {"filament_info": {"filament_type": "ABS"}},
        },
        "box_stepper slot0": {"runout_button": 0},
        "box_stepper slot1": {"runout_button": 0},
        "box_stepper slot2": {"runout_button": 0},
        "box_stepper slot3": {"runout_button": 1},  # empty
    }


def test_parse_dictionaries():
    d = qidi.parse_filament_list(CFG)
    assert d.colors == {1: "FAFAFA", 4: "5CF30F"}
    assert d.filaments == {1: "PLA", 6: "PETG Tough"}


def test_build_units_maps_slots():
    units = qidi.build_units(_status(), qidi.parse_filament_list(CFG))
    box, ext = units
    assert box.kind == "qidi_box" and len(box.slots) == 4
    s0, s1, s2, s3 = box.slots
    assert (s0.material, s0.color_hex, s0.present) == ("PLA", "5CF30F", True)
    assert (s1.material, s1.color_hex) == ("PETG Tough", "FAFAFA")
    assert (s2.material, s2.color_hex) == ("PETG-CF", "FF0000")  # newer firmware form
    assert s3.present is False and s3.material is None
    assert ext.kind == "external" and ext.slots[0].material == "ABS"


def test_query_path_covers_all_slots():
    path = qidi.slot_query_path()
    assert path.count("runout_button") == 16 and "box_stepper%20slot15=runout_button" in path


def test_polar_cooler_flag():
    assert qidi.polar_cooler_enabled({"save_variables": {"variables": {"enable_polar_cooler": 1}}}) is True
    assert qidi.polar_cooler_enabled({"save_variables": {"variables": {}}}) is None


def test_client_reads_box_end_to_end():
    def handler(r: httpx.Request):
        if r.url.path == "/printer/objects/list":
            return httpx.Response(200, json={"result": {"objects": ["multi_color_controller", "print_stats"]}})
        if r.url.path == "/printer/objects/query":
            return httpx.Response(200, json={"result": {"status": _status()}})
        if r.url.path.endswith("officiall_filas_list.cfg"):
            return httpx.Response(200, text=CFG)
        return httpx.Response(404)

    units = MoonrakerClient("10.0.0.7", transport=httpx.MockTransport(handler)).filament_units()
    assert [u.kind for u in units] == ["qidi_box", "external"]


def test_generic_klipper_has_no_units():
    def handler(r):
        return httpx.Response(200, json={"result": {"objects": ["print_stats"]}})

    assert MoonrakerClient("10.0.0.8", transport=httpx.MockTransport(handler)).filament_units() == []


def test_polar_cooler_read_via_client():
    def handler(r: httpx.Request):
        if r.url.path == "/printer/objects/list":
            return httpx.Response(200, json={"result": {"objects": ["save_variables"]}})
        return httpx.Response(200, json={"result": {"status": {"save_variables": {"variables": {"enable_polar_cooler": 1}}}}})

    assert MoonrakerClient("10.0.0.7", transport=httpx.MockTransport(handler)).polar_cooler_enabled() is True
