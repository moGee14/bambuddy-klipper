"""POST /printers/ with a Klipper backend (connection probe and connect mocked)."""

from unittest.mock import AsyncMock, patch

import pytest


@pytest.mark.asyncio
async def test_create_klipper_printer_via_api(async_client):
    with (
        patch("backend.app.api.routes.printers.printer_manager") as pm,
        patch("backend.app.api.routes.printers._sync_klipper_gateways", new=AsyncMock()) as sync,
    ):
        pm.test_klipper_connection = AsyncMock(return_value={"success": True, "klippy_state": "ready"})
        pm.connect_printer = AsyncMock(return_value=True)
        r = await async_client.post(
            "/api/v1/printers/",
            json={
                "name": "Voron 2.4",
                "ip_address": "10.42.0.20",
                "backend_type": "klipper",
                "backend_port": 7125,
                "gateway_port": 7201,
                "gateway_api_key": "orca-key",
            },
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["backend_type"] == "klipper" and body["gateway_port"] == 7201
    assert body["serial_number"] == "KLIPPER-10.42.0.20:7125"
    assert "gateway_api_key" not in body  # secret never echoed
    pm.test_klipper_connection.assert_awaited_once()
    sync.assert_awaited()


@pytest.mark.asyncio
async def test_klipper_probe_failure_rejects_printer(async_client):
    with patch("backend.app.api.routes.printers.printer_manager") as pm:
        pm.test_klipper_connection = AsyncMock(return_value={"success": False, "error": "refused"})
        r = await async_client.post(
            "/api/v1/printers/", json={"name": "Dead", "ip_address": "10.42.0.99", "backend_type": "klipper"}
        )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_filament_units_endpoint(async_client, db_session):
    from types import SimpleNamespace

    from backend.app.models.printer import Printer
    from backend.app.services.printer_backend import FilamentSlot, FilamentUnit

    p = Printer(name="Q5", serial_number="KLIPPER-Q5", ip_address="10.0.0.5", access_code="", backend_type="klipper")
    db_session.add(p)
    await db_session.commit()
    fake = SimpleNamespace(
        filament_units=lambda: [FilamentUnit(0, "qidi_box", [FilamentSlot(0, True, "PLA", "5CF30F")])],
        polar_cooler_enabled=lambda: True,
    )
    with patch("backend.app.services.printer_manager.printer_manager.get_client", return_value=fake):
        r = await async_client.get(f"/api/v1/klipper-jobs/printers/{p.id}/filament-units")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["units"][0]["slots"][0]["color_hex"] == "5CF30F" and body["polar_cooler_enabled"] is True
