"""The Klipper job routes, called over the real HTTP stack the way the UI calls them.

Regression: release/delete answered 422 "Field required" because they used the
path-``printer_id`` permission dependency on a ``{job_id}`` route; the unit tests of the
queue never went through the routes, so nothing noticed.
"""

from unittest.mock import patch

import pytest
from httpx import AsyncClient

from backend.app.models.klipper_job import KlipperJob
from backend.app.models.printer import Printer

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

# Exactly what frontend/src/api/client.ts `request()` sends: JSON content type, no body on POST/DELETE.
UI_HEADERS = {"Content-Type": "application/json"}


@pytest.fixture
async def job_factory(db_session, tmp_path):
    printer = Printer(
        name="SV08", serial_number="KLIPPER-JOBS", ip_address="10.0.0.4", access_code="", backend_type="klipper"
    )
    db_session.add(printer)
    await db_session.commit()

    async def _create(status="held", name="wuerfel.gcode"):
        stored = tmp_path / name
        stored.write_text("G28\n")
        job = KlipperJob(printer_id=printer.id, filename=name, stored_path=str(stored), size_bytes=4, status=status)
        db_session.add(job)
        await db_session.commit()
        return job

    _create.printer = printer
    return _create


async def _exercise(client: AsyncClient, factory, headers):
    """List, release, retry, delete and plate-cleared, with the UI's exact requests."""
    pid = factory.printer.id
    held = await factory(status="held")
    failed = await factory(status="failed", name="failed.gcode")
    doomed = await factory(status="held", name="doomed.gcode")

    listed = await client.get(f"/api/v1/klipper-jobs/?printer_id={pid}", headers=headers)
    assert listed.status_code == 200, listed.text
    assert {j["filename"] for j in listed.json()} == {"wuerfel.gcode", "failed.gcode", "doomed.gcode"}

    released = await client.post(f"/api/v1/klipper-jobs/{held.id}/release", headers=headers)
    assert released.status_code == 200, released.text
    assert released.json()["status"] == "queued"

    retried = await client.post(f"/api/v1/klipper-jobs/{failed.id}/release", headers=headers)  # UI "Retry"
    assert retried.status_code == 200 and retried.json()["status"] == "queued"

    deleted = await client.delete(f"/api/v1/klipper-jobs/{doomed.id}", headers=headers)
    assert deleted.status_code == 200, deleted.text

    from backend.app.services.moonraker_gateway.service import KlipperGatewayService

    dispatcher = KlipperGatewayService()
    dispatcher.configure(None, None)  # no session factory: only the dispatcher object is needed
    with patch("backend.app.services.moonraker_gateway.service.klipper_gateway_service", dispatcher):
        cleared = await client.post(f"/api/v1/klipper-jobs/printers/{pid}/plate-cleared", headers=headers)
    await dispatcher.stop_all()
    assert cleared.status_code == 200, cleared.text

    assert (await client.post("/api/v1/klipper-jobs/99999/release", headers=headers)).status_code == 404


async def test_ui_requests_with_auth_disabled(async_client, job_factory):
    await _exercise(async_client, job_factory, UI_HEADERS)


async def _login(client: AsyncClient, admin: dict, name: str, permissions: list[str]) -> dict:
    group = await client.post("/api/v1/groups/", headers=admin, json={"name": f"{name}-g", "permissions": permissions})
    assert group.status_code in (200, 201), group.text
    created = await client.post(
        "/api/v1/users/",
        headers=admin,
        json={"username": name, "password": "Testpass1!", "group_ids": [group.json()["id"]]},
    )
    assert created.status_code in (200, 201), created.text
    login = await client.post("/api/v1/auth/login", json={"username": name, "password": "Testpass1!"})
    return {**UI_HEADERS, "Authorization": f"Bearer {login.json()['access_token']}"}


async def test_ui_requests_with_auth_enabled(async_client, job_factory):
    await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "kadmin", "admin_password": "AdminPass1!"},
    )
    admin = await _login_admin(async_client)
    operator = await _login(async_client, admin, "operator", ["printers:read", "printers:control"])
    viewer = await _login(async_client, admin, "viewer", ["printers:read"])

    held = await job_factory(status="held")
    pid = job_factory.printer.id

    # no credentials: rejected, not a validation error
    assert (await async_client.post(f"/api/v1/klipper-jobs/{held.id}/release", headers=UI_HEADERS)).status_code == 401
    # read-only user can list but not release or delete
    assert (await async_client.get(f"/api/v1/klipper-jobs/?printer_id={pid}", headers=viewer)).status_code == 200
    assert (await async_client.post(f"/api/v1/klipper-jobs/{held.id}/release", headers=viewer)).status_code == 403
    assert (await async_client.delete(f"/api/v1/klipper-jobs/{held.id}", headers=viewer)).status_code == 403

    await _exercise(async_client, job_factory, operator)


async def _login_admin(client: AsyncClient) -> dict:
    login = await client.post("/api/v1/auth/login", json={"username": "kadmin", "password": "AdminPass1!"})
    return {**UI_HEADERS, "Authorization": f"Bearer {login.json()['access_token']}"}
