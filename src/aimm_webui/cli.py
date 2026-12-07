"""``aimm webui [FILE...] [-r BASE] [--host 127.0.0.1] [--port 8467] [--no-mcp]``: the web UI.

The command is added to aimm's parser by ``add_command``; the server's packages are imported
only when it runs (``run``), so other aimm commands do not wait for them.
"""

from __future__ import annotations

import argparse
from typing import Any

from ai_marketplace_monitor.cli import config_options, tenant_files

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8467


def add_command(commands: Any) -> None:
    """Add ``aimm webui`` to aimm's commands (the ``ai_marketplace_monitor.commands`` hook)."""
    sub = commands.add_parser("webui", help="run the monitor with its web UI")
    tenant_files(sub)
    config_options(sub)
    sub.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"the address to serve the web UI on (default {DEFAULT_HOST}: this computer only;"
        " another address needs a password, see AIMM_WEBUI_AUTH)",
    )
    sub.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help=f"the port (default {DEFAULT_PORT})"
    )
    sub.add_argument(
        "--no-mcp",
        dest="mcp",
        action="store_false",
        help="do not serve the MCP server at /mcp (served when aimm-mcp is installed)",
    )
    sub.set_defaults(func=webui_command)


def webui_command(args: argparse.Namespace) -> int:
    """Run the engine and the web UI until interrupted (``aimm webui``)."""
    from .run import run

    return run(args)
