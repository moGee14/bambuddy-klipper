"""Read-mostly pass-through to the real printer for slicer agents that need more than
the four classic upload endpoints.

OrcaSlicer's Moonraker/QIDI printer agents additionally call ``/printer/objects/query``,
``/server/files/directory``, ``/server/database/item`` ..., open ``/websocket`` and send
a few ``printer/gcode/script`` commands (QIDI Box slot mapping). Everything that could
bypass Bambuddy's review/queue (starting prints, arbitrary G-code, file writes, restarts,
emergency stop) is refused here; uploads and ``/printer/print/start`` never reach this
module because the gateway handles them itself.
"""

from __future__ import annotations

import json
import re

# GET paths that are safe to relay (prefix match).
READ_PATH_PREFIXES = (
    "/server/info",
    "/server/config",
    "/server/files/list",
    "/server/files/directory",
    "/server/files/metadata",
    "/server/files/roots",
    "/server/files/config/",  # QIDI: officiall_filas_list.cfg; read only
    "/server/database/item",
    "/server/webcams/list",
    "/printer/info",
    "/printer/objects/list",
    "/printer/objects/query",
    "/printer/query_endstops/status",
    "/machine/system_info",
)

# The only G-code scripts a slicer may send: QIDI Box / Polar Cooler settings saved
# before a print (mirrors Orca's QidiPrinterAgent). Anything else is refused.
_SCRIPT_LINE = re.compile(
    r"^SAVE_VARIABLE VARIABLE=(?:enable_box|enable_polar_cooler|value_t\d{1,2}) VALUE=(?:\"'slot\d{1,2}'\"|[01])$"
)

# JSON-RPC methods a slicer may call over the websocket (read only).
READ_RPC_METHODS = (
    "server.info",
    "server.connection.identify",
    "server.files.list",
    "server.files.metadata",
    "server.files.get_directory",
    "server.database.get_item",
    "printer.info",
    "printer.objects.list",
    "printer.objects.query",
    "printer.objects.subscribe",
)


def is_readable_path(path: str) -> bool:
    return ".." not in path and path.startswith(READ_PATH_PREFIXES)


def script_allowed(script: str) -> bool:
    lines = [ln.strip() for ln in script.replace("\r", "").split("\n") if ln.strip()]
    return bool(lines) and all(_SCRIPT_LINE.match(ln) for ln in lines)


def rpc_allowed(message: str) -> bool:
    """True if a client-to-printer websocket frame is a permitted JSON-RPC call."""
    try:
        data = json.loads(message)
    except ValueError:
        return False
    if isinstance(data, dict):
        if data.get("method") == "printer.gcode.script":
            return script_allowed(str((data.get("params") or {}).get("script", "")))
        return data.get("method") in READ_RPC_METHODS
    return False
