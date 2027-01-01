"""The printer-card controls against a Klipper (Moonraker) simulator, over the real HTTP routes.

Real PrinterManager + MoonrakerClient + simulator (scripts/klipper_simulator.py) on a local port.
"""

import importlib.util
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from backend.app.models.printer import Printer
from backend.app.services.printer_manager import printer_manager

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

_SIM_PATH = Path(__file__).resolve().parents[3] / "scripts" / "klipper_simulator.py"
_spec = importlib.util.spec_from_file_location("klipper_simulator", _SIM_PATH)
sim_mod = importlib.util.module_from_spec(_spec)
sys.modules["klipper_simulator"] = sim_mod  # dataclasses resolves annotations through sys.modules
_spec.loader.exec_module(sim_mod)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def start_sim():
    servers = []

    def _start(**kwargs):
        sim = sim_mod.SimState(**kwargs)
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(sim_mod.create_app(sim), host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.02)
        servers.append((server, thread))
        return sim, port

    yield _start
    for server, thread in servers:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture
async def connect(db_session, start_sim):
    """Create a Klipper printer row, connect it through the real manager, return (printer, sim)."""
    connected = []

    async def _connect(light_object=None, **sim_kwargs):
        sim, port = start_sim(**sim_kwargs)
        printer = Printer(
            name=f"K{port}", serial_number=f"KLIPPER-127.0.0.1:{port}", ip_address="127.0.0.1", access_code="",
            backend_type="klipper", backend_port=port, klipper_light_object=light_object,
        )
        db_session.add(printer)
        await db_session.commit()
        await printer_manager.connect_printer(printer)
        client = printer_manager.get_client(printer.id)
        for _ in range(50):  # first poll happens in the client thread
            if client.state.connected and client.state.backend_features:
                break
            time.sleep(0.05)
        connected.append(printer.id)
        return printer, sim

    yield _connect
    for pid in connected:
        printer_manager.disconnect_printer(pid)


def _url(printer, path):
    return f"/api/v1/printers/{printer.id}/{path}"


async def _status(client, printer):
    printer_manager.request_status_update(printer.id)
    r = await client.get(_url(printer, "status"))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("light", ["output_pin:chamber_light", "neopixel:case_lamp"])
async def test_light_on_and_off(async_client, connect, light):
    kind, name = light.split(":")
    printer, sim = await connect(light=f"{kind} {name}")
    assert (await _status(async_client, printer))["features"]["light"] == f"{kind} {name}"

    assert (await async_client.post(_url(printer, "chamber-light?on=true"))).status_code == 200
    assert sim.light_on is True
    assert (await _status(async_client, printer))["chamber_light"] is True

    assert (await async_client.post(_url(printer, "chamber-light?on=false"))).status_code == 200
    assert (await _status(async_client, printer))["chamber_light"] is False


async def test_no_light_object_gives_501_and_no_feature(async_client, connect):
    printer, _ = await connect(light=None)
    assert (await _status(async_client, printer))["features"]["light"] is None
    assert (await async_client.post(_url(printer, "chamber-light?on=true"))).status_code == 501


async def test_ambiguous_light_needs_the_users_choice(async_client, connect, db_session):
    """Two light-like objects: nothing is guessed, candidates are offered, the user's pick works."""
    printer, sim = await connect(light=None, extra_lights=["output_pin lamp_a", "output_pin lamp_b"])
    feats = (await _status(async_client, printer))["features"]
    assert feats["light"] is None
    assert feats["light_candidates"] == ["output_pin lamp_a", "output_pin lamp_b"]
    assert (await async_client.post(_url(printer, "chamber-light?on=true"))).status_code == 501

    # the user picks one (edit printer) -> client reconnects with the override
    r = await async_client.patch(f"/api/v1/printers/{printer.id}", json={"klipper_light_object": "output_pin lamp_b"})
    assert r.status_code == 200, r.text
    client = printer_manager.get_client(printer.id)
    for _ in range(50):
        if client.state.connected and client.state.backend_features:
            break
        time.sleep(0.05)
    assert (await _status(async_client, printer))["features"]["light"] == "output_pin lamp_b"
    assert (await async_client.post(_url(printer, "chamber-light?on=true"))).status_code == 200
    assert sim.on == {"output_pin lamp_b": True}


async def test_print_speed_percent(async_client, connect):
    printer, sim = await connect(light=None)
    assert (await async_client.post(_url(printer, "print-speed?percent=130"))).status_code == 200
    assert sim.speed_factor == 1.3
    assert (await _status(async_client, printer))["speed_percent"] == 130
    # Bambu-style levels are refused for Klipper, and the percentage for Bambu printers is refused below
    assert (await async_client.post(_url(printer, "print-speed?mode=3"))).status_code == 400
    assert (await async_client.post(_url(printer, "print-speed?percent=5"))).status_code == 422


async def test_temperatures_and_fan(async_client, connect):
    printer, sim = await connect(light=None)
    assert (await async_client.post(_url(printer, "temperature/nozzle?target=215"))).status_code == 200
    assert (await async_client.post(_url(printer, "temperature/bed?target=60"))).status_code == 200
    assert (sim.nozzle_target, sim.bed_target) == (215, 60)
    assert (await async_client.post(_url(printer, "fan-speed?fan=part&speed=50"))).status_code == 200
    assert round(sim.fan, 2) == 0.5
    assert (await async_client.post(_url(printer, "fan-speed?fan=aux&speed=50"))).status_code == 501  # no such fan


async def test_home_then_jog(async_client, connect):
    printer, sim = await connect(light=None)
    refused = await async_client.post(_url(printer, "bed-jog?distance=5"))  # not homed: Klipper refuses
    assert refused.status_code == 400
    assert "Must home axis first" in refused.json()["detail"]  # Klipper's own words reach the user
    assert (await async_client.post(_url(printer, "home-axes?axes=all"))).status_code == 200
    assert sim.homed == "xyz"
    assert (await async_client.post(_url(printer, "bed-jog?distance=5"))).status_code == 200
    assert (await async_client.post(_url(printer, "xy-jog?x=10&y=-10"))).status_code == 200


async def test_skip_objects_via_exclude_object(async_client, connect, start_sim):
    printer, sim = await connect(light=None, object_names=["cube", "sphere"])
    sim.state, sim.filename = "printing", "two.gcode"
    client = printer_manager.get_client(printer.id)
    client.poll_once()

    assert (await _status(async_client, printer))["features"]["exclude_object"] is True
    listed = (await async_client.get(_url(printer, "print/objects"))).json()
    assert [o["name"] for o in listed["objects"]] == ["cube", "sphere"]
    assert listed["is_printing"] is True and listed["skipped_count"] == 0

    cube_id = listed["objects"][0]["id"]
    r = await async_client.post(_url(printer, "print/skip-objects"), json=[cube_id])
    assert r.status_code == 200, r.text
    assert sim.excluded == ["cube"]
    listed = (await async_client.get(_url(printer, "print/objects"))).json()
    assert [o["skipped"] for o in listed["objects"]] == [True, False]


async def test_printer_without_exclude_object_lists_nothing(async_client, connect):
    printer, _ = await connect(light=None)
    listed = (await async_client.get(_url(printer, "print/objects"))).json()
    assert listed["objects"] == []
    assert (await _status(async_client, printer))["features"]["exclude_object"] is False


@pytest.mark.parametrize("rgb_only", [True, False])
async def test_led_light_without_white_channel_still_lights(async_client, connect, rgb_only):
    """RGB-only strips refuse WHITE=; "on" must still light them, with or without known channels."""
    printer, sim = await connect(light="neopixel case_lamp", light_object="neopixel case_lamp", rgb_only=rgb_only)
    assert (await async_client.post(_url(printer, "chamber-light?on=true"))).status_code == 200
    assert sim.light_on is True
    assert "WHITE" not in sim.scripts[-1] or not rgb_only
    assert (await async_client.post(_url(printer, "chamber-light?on=false"))).status_code == 200
    assert sim.light_on is False


async def test_led_light_retries_without_white_when_channels_unknown(async_client, connect):
    printer, sim = await connect(light="neopixel case_lamp", light_object="neopixel case_lamp", rgb_only=True)
    printer_manager.get_client(printer.id)._light_white = None  # as before the first colour data arrived
    assert (await async_client.post(_url(printer, "chamber-light?on=true"))).status_code == 200
    assert sim.light_on is True
    assert "WHITE" in sim.scripts[-2] and "WHITE" not in sim.scripts[-1]  # refused, then RGB only


async def test_simulated_print_advances_with_layers_and_finishes(async_client, connect, start_sim):
    printer, sim = await connect(light=None, total_seconds=2.0, total_layers=10)
    sim.files["cube.gcode"] = b"G28"
    import httpx

    port = printer.backend_port
    httpx.post(f"http://127.0.0.1:{port}/printer/print/start", json={"filename": "cube.gcode"})
    seen = []
    for _ in range(60):
        st = await _status(async_client, printer)
        seen.append((st["state"], st["progress"], st["layer_num"], st["total_layers"]))
        if st["state"] == "FINISH":
            break
        time.sleep(0.2)
    assert seen[-1][0] == "FINISH" and seen[-1][1] == 100
    running = [x for x in seen if x[0] == "RUNNING"]
    assert running and all(x[3] == 10 for x in running)
    assert len({x[1] for x in running}) > 1  # progress moved on its own
    assert max(x[2] for x in running) >= 2
