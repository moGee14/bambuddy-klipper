"""The Klipper queue items over the real HTTP stack, with the requests the UI sends.

Uploads of a Klipper printer are ordinary queue items; these tests go through the routes the queue
page and the printer card use (list, release, delete, plate-cleared), with and without
authentication. Regression background: a route once answered 422 "Field required" because it used
the path-``printer_id`` permission dependency on an item route; service-level tests never saw it.
"""

from unittest.mock import patch

import pytest
from httpx import AsyncClient

from backend.app.core.config import settings
from backend.app.models.printer import Printer
from backend.app.services import klipper_queue

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

# Exactly what frontend/src/api/client.ts `request()` sends: JSON content type, no body on POST/DELETE.
UI_HEADERS = {"Content-Type": "application/json"}


@pytest.fixture
async def job_factory(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "archive_dir", tmp_path / "archive")
    printer = Printer(
        name="SV08", serial_number="KLIPPER-JOBS", ip_address="10.0.0.4", access_code="", backend_type="klipper"
    )
    db_session.add(printer)
    await db_session.commit()

    async def _create(manual_start=True, name="wuerfel.gcode"):
        stored = tmp_path / name
        stored.write_text("G28\n")
        item = await klipper_queue.add_upload_to_queue(
            db_session, printer.id, stored, name, directory=None, plateindex=None, manual_start=manual_start
        )
        await db_session.commit()
        return item

    _create.printer = printer
    return _create


async def _exercise(client: AsyncClient, factory, headers):
    """List, release, delete and plate-cleared, with the UI's exact requests."""
    pid = factory.printer.id
    held = await factory(manual_start=True)
    doomed = await factory(manual_start=True, name="doomed.gcode")

    listed = await client.get(f"/api/v1/queue/?printer_id={pid}", headers=headers)
    assert listed.status_code == 200, listed.text
    assert {j["library_file_name"] for j in listed.json()} == {"wuerfel.gcode", "doomed.gcode"}

    released = await client.post(f"/api/v1/queue/{held.id}/start", headers=headers)
    assert released.status_code == 200, released.text
    assert released.json()["manual_start"] is False and released.json()["status"] == "pending"

    deleted = await client.delete(f"/api/v1/queue/{doomed.id}", headers=headers)
    assert deleted.status_code == 200, deleted.text

    # Klipper items stay on their printer
    moved = await client.patch(f"/api/v1/queue/{held.id}", headers=headers, json={"target_model": "X1C"})
    assert moved.status_code == 400

    from backend.app.services.moonraker_gateway.service import KlipperGatewayService

    dispatcher = KlipperGatewayService()
    dispatcher.configure(None, None)  # no session factory: only the dispatcher object is needed
    with patch("backend.app.services.moonraker_gateway.service.klipper_gateway_service", dispatcher):
        cleared = await client.post(f"/api/v1/klipper-jobs/printers/{pid}/plate-cleared", headers=headers)
    await dispatcher.stop_all()
    assert cleared.status_code == 200, cleared.text

    assert (await client.post("/api/v1/queue/99999/start", headers=headers)).status_code == 404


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
    viewer = await _login(async_client, admin, "viewer", ["printers:read", "queue:read_all"])

    waiting = await job_factory(manual_start=True)
    pid = job_factory.printer.id

    # no credentials: rejected, not a validation error
    assert (
        await async_client.post(f"/api/v1/klipper-jobs/printers/{pid}/plate-cleared", headers=UI_HEADERS)
    ).status_code == 401
    # a read-only user can list but not confirm the plate
    assert (await async_client.get(f"/api/v1/queue/?printer_id={pid}", headers=viewer)).status_code == 200
    assert (
        await async_client.post(f"/api/v1/klipper-jobs/printers/{pid}/plate-cleared", headers=viewer)
    ).status_code == 403

    # ... and cannot release a waiting item either
    assert (await async_client.post(f"/api/v1/queue/{waiting.id}/start", headers=viewer)).status_code == 403

    await _exercise(async_client, job_factory, admin)


async def _login_admin(client: AsyncClient) -> dict:
    login = await client.post("/api/v1/auth/login", json={"username": "kadmin", "password": "AdminPass1!"})
    return {**UI_HEADERS, "Authorization": f"Bearer {login.json()['access_token']}"}
