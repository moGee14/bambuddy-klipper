"""Lifecycle of the per-printer Moonraker gateways.

Every active Klipper printer with a ``gateway_port`` gets one listener on that
port; slicers in the company VLAN use ``<bambuddy-host>:<gateway_port>`` as
their Klipper print host while the real printer stays on the RPi's AP.

Uploads are forwarded to the real printer (``ForwardingHandler``). A queueing
handler that hooks into Bambuddy's print queue replaces it later without
touching this lifecycle code.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from backend.app.models.printer import Printer
from backend.app.services.moonraker_gateway.gateway import ForwardingHandler, MoonrakerGateway
from backend.app.services.moonraker_gateway.jobs import KlipperJobDispatcher, QueueingHandler

logger = logging.getLogger(__name__)


class KlipperGatewayService:
    def __init__(self) -> None:
        self._session_factory = None
        self._printer_manager = None
        self._gateways: dict[int, tuple[tuple, MoonrakerGateway]] = {}  # printer_id -> (config, gateway)
        self._lock = asyncio.Lock()
        self.dispatcher: KlipperJobDispatcher | None = None

    def configure(self, session_factory, printer_manager) -> None:
        self._session_factory = session_factory
        self._printer_manager = printer_manager
        self.dispatcher = KlipperJobDispatcher(session_factory, printer_manager)
        self.dispatcher.start()

    async def sync(self) -> None:
        """Reconcile running gateways with the printers table (idempotent)."""
        if not self._session_factory:
            return
        async with self._lock:
            async with self._session_factory() as db:
                rows = (
                    (
                        await db.execute(
                            select(Printer).where(
                                Printer.backend_type == "klipper",
                                Printer.is_active == True,  # noqa: E712
                                Printer.gateway_port.is_not(None),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            wanted = {p.id: p for p in rows}

            for printer_id in list(self._gateways):
                config, gateway = self._gateways[printer_id]
                p = wanted.get(printer_id)
                if p is None or self._config(p) != config:
                    await asyncio.to_thread(gateway.stop)
                    del self._gateways[printer_id]

            for printer_id, p in wanted.items():
                if printer_id in self._gateways:
                    continue
                client = self._printer_manager.get_client(printer_id)
                if client is None:
                    logger.warning("Klipper gateway for printer %s: printer not connected yet, skipped", printer_id)
                    continue
                if p.gateway_mode == "forward":
                    handler = ForwardingHandler(client)
                else:
                    handler = QueueingHandler(
                        printer_id, client, self._session_factory, auto_dispatch=p.gateway_mode == "queue"
                    )
                gateway = MoonrakerGateway(handler, "0.0.0.0", p.gateway_port, p.gateway_api_key or None, upstream=client)  # noqa: S104
                try:
                    await asyncio.to_thread(gateway.start)
                except Exception as exc:  # port taken etc.: the printer itself keeps working
                    logger.error("Klipper gateway for printer %s on port %s failed: %s", printer_id, p.gateway_port, exc)
                    continue
                self._gateways[printer_id] = (self._config(p), gateway)
                logger.info("Klipper gateway for %r listening on :%s", p.name, p.gateway_port)

    @staticmethod
    def _config(p: Printer) -> tuple:
        return (p.gateway_port, p.gateway_api_key, p.gateway_mode, p.ip_address, p.backend_port, p.access_code)

    async def stop_all(self) -> None:
        if self.dispatcher:
            await self.dispatcher.stop()
        async with self._lock:
            for _, gateway in self._gateways.values():
                await asyncio.to_thread(gateway.stop)
            self._gateways.clear()


klipper_gateway_service = KlipperGatewayService()
