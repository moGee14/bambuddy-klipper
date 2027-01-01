"""Gateway lifecycle: printers table -> running listeners."""

import socket
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.printer import Printer
from backend.app.services.moonraker_gateway.service import KlipperGatewayService


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Client:
    """Stand-in for the PrinterManager's MoonrakerClient."""

    def server_info(self):
        return {"klippy_state": "ready"}


@pytest.mark.asyncio
async def test_sync_starts_updates_and_stops_gateway(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    port = _free_port()
    async with factory() as db:
        p = Printer(
            name="Voron", serial_number="KLIPPER-1", ip_address="127.0.0.1", access_code="",
            backend_type="klipper", gateway_port=port, gateway_api_key="k",
        )
        bambu = Printer(name="X1C", serial_number="X1C1", ip_address="127.0.0.2", access_code="12345678")
        db.add_all([p, bambu])
        await db.commit()
        pid = p.id

    manager = SimpleNamespace(get_client=lambda i: _Client() if i == pid else None)
    svc = KlipperGatewayService()
    svc.configure(factory, manager)
    try:
        await svc.sync()
        assert list(svc._gateways) == [pid]  # the Bambu printer gets no gateway
        r = httpx.get(f"http://127.0.0.1:{port}/server/info", headers={"X-Api-Key": "k"})
        assert r.json()["result"]["klippy_state"] == "ready"
        assert httpx.get(f"http://127.0.0.1:{port}/server/info").status_code == 401

        # deactivating the printer stops the listener
        async with factory() as db:
            row = await db.get(Printer, pid)
            row.is_active = False
            await db.commit()
        await svc.sync()
        assert svc._gateways == {}
    finally:
        await svc.stop_all()
