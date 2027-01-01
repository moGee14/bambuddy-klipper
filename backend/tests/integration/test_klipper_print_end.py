"""Print start/end on Klipper printers must not run Bambu FTP steps (3MF download, SD cleanup)."""

from unittest.mock import AsyncMock, patch

from backend.app.services.moonraker.client import MoonrakerClient
from backend.app.services.print_storage import REASON_NO_FTPS, print_file_reachable_over_ftp


def test_klipper_state_has_no_ftps_storage():
    client = MoonrakerClient("127.0.0.1", 1)
    verdict = print_file_reachable_over_ftp(client.state)
    assert verdict.reachable is False
    assert verdict.reason == REASON_NO_FTPS


async def _deletes(backend_type: str) -> list:
    """Run the SD cleanup for a finished print and return the files it tried to delete."""
    import logging
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from backend.app.main import _cleanup_sd_card_after_print
    from backend.app.services.bambu_ftp import DeleteResult

    printer = SimpleNamespace(id=1, name="P", ip_address="192.0.2.10", access_code="", model="A1", backend_type=backend_type)
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            MagicMock(scalar_one_or_none=MagicMock(return_value=printer)),
            MagicMock(scalar_one_or_none=MagicMock(return_value="cube.gcode.3mf")),
        ]
    )
    session_ctx = AsyncMock()
    session_ctx.__aenter__ = AsyncMock(return_value=db)
    session_ctx.__aexit__ = AsyncMock(return_value=False)
    manager = MagicMock()
    manager.get_status = MagicMock(return_value=SimpleNamespace(state="FINISH", gcode_file="cube.3mf", subtask_name="cube"))
    delete = AsyncMock(return_value=DeleteResult.DELETED)
    with (
        patch("backend.app.main.async_session", MagicMock(return_value=session_ctx)),
        patch("backend.app.main.printer_manager", manager),
        patch("backend.app.services.bambu_ftp.delete_file_async", delete),
    ):
        await _cleanup_sd_card_after_print(1, "cube", 5, logging.getLogger("t"))
    return delete.await_args_list


async def test_sd_cleanup_skips_klipper_printers():
    assert await _deletes("klipper") == []


async def test_sd_cleanup_still_runs_for_bambu_printers():
    assert await _deletes("bambu") != []
