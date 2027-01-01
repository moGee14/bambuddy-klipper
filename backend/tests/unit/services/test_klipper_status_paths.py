"""A Klipper client must survive every code path that was written for BambuMQTTClient.

Regression for: GET /printers/{id}/status raised AttributeError ``_drying_targets`` for a
Klipper printer (PrinterManager.get_drying_targets reached into a Bambu-only attribute).
"""

import httpx
import pytest

from backend.app.models.printer import Printer
from backend.app.services.moonraker import MoonrakerClient
from backend.app.services.printer_manager import PrinterInfo, printer_manager, printer_state_to_dict


def _printing_reply(_request):
    return httpx.Response(
        200,
        json={
            "result": {
                "status": {
                    "print_stats": {"state": "printing", "filename": "benchy.gcode", "print_duration": 120.0, "info": {}},
                    "display_status": {"progress": 0.4},
                    "extruder": {"temperature": 210.0, "target": 215.0},
                    "heater_bed": {"temperature": 60.0, "target": 60.0},
                }
            }
        },
    )


@pytest.fixture
async def klipper_printer(db_session, monkeypatch):
    printer = Printer(
        name="SV08", serial_number="KLIPPER-10.0.0.3:7125", ip_address="10.0.0.3", access_code="", backend_type="klipper"
    )
    db_session.add(printer)
    await db_session.commit()

    client = MoonrakerClient("10.0.0.3", transport=httpx.MockTransport(_printing_reply))
    client.poll_once()
    monkeypatch.setitem(printer_manager._clients, printer.id, client)
    monkeypatch.setitem(printer_manager._models, printer.id, None)
    monkeypatch.setitem(printer_manager._printer_info, printer.id, PrinterInfo(printer.name, printer.serial_number))
    return printer


@pytest.mark.asyncio
async def test_status_endpoint_works_for_klipper(async_client, klipper_printer):
    r = await async_client.get(f"/api/v1/printers/{klipper_printer.id}/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["connected"] is True and body["state"] == "RUNNING"
    assert body["progress"] == 40.0 and body["current_print"] == "benchy.gcode"


@pytest.mark.asyncio
async def test_printer_list_and_all_statuses(async_client, klipper_printer):
    assert (await async_client.get("/api/v1/printers/")).status_code == 200
    assert printer_manager.get_all_statuses()[klipper_printer.id].state == "RUNNING"
    assert printer_manager.get_drying_targets(klipper_printer.id) is None
    assert printer_manager.is_connected(klipper_printer.id) is True


@pytest.mark.asyncio
async def test_websocket_payload_builds(klipper_printer):
    state = printer_manager.get_status(klipper_printer.id)
    payload = printer_state_to_dict(
        state, klipper_printer.id, printer_manager.get_model(klipper_printer.id), printer_manager.get_drying_targets(klipper_printer.id)
    )
    assert payload["state"] == "RUNNING"


@pytest.mark.asyncio
async def test_manager_calls_that_assume_a_bambu_client(klipper_printer):
    pid = klipper_printer.id
    with printer_manager.uploading(pid):  # begin_upload / end_upload
        pass
    assert printer_manager.is_logging_enabled(pid) is False
    assert printer_manager.get_logs(pid) == []
    assert printer_manager.send_drying_command(pid, 0, 55, 240) is False
    assert printer_manager.mark_printer_offline(pid) is None or True  # must not raise
    printer_manager.disconnect_printer(pid, timeout=2)  # Bambu-style call with timeout
    assert printer_manager.get_client(pid) is None


@pytest.mark.asyncio
async def test_delete_klipper_printer_via_api(async_client, klipper_printer):
    r = await async_client.delete(f"/api/v1/printers/{klipper_printer.id}")
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_bambu_only_feature_answers_501_not_500(async_client, klipper_printer):
    r = await async_client.post(f"/api/v1/printers/{klipper_printer.id}/hms/clear")
    assert r.status_code == 501, r.text
    assert "not supported for Klipper" in r.json()["detail"]


@pytest.mark.asyncio
async def test_light_without_light_object_answers_501(async_client, klipper_printer):
    r = await async_client.post(f"/api/v1/printers/{klipper_printer.id}/chamber-light?on=true")
    assert r.status_code == 501, r.text
    assert "light" in r.json()["detail"].lower()


def test_optional_attribute_probes_still_work(klipper_printer):
    client = printer_manager.get_client(klipper_printer.id)
    assert getattr(client, "no_such_bambu_field", "fallback") == "fallback"
    assert not hasattr(client, "set_airduct_mode")  # Bambu-only


@pytest.mark.asyncio
async def test_send_gcode_and_pause_use_moonraker(klipper_printer):
    calls = []

    def handler(request):
        calls.append((request.url.path, request.content))
        return httpx.Response(200, json={"result": "ok"})

    client = MoonrakerClient("10.0.0.3", transport=httpx.MockTransport(handler))
    assert client.send_gcode("G28") is True
    assert client.pause_print() is True
    assert [c[0] for c in calls] == ["/printer/gcode/script", "/printer/print/pause"]
