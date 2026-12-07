"""The MCP server at ``/mcp`` (aimm-mcp, when it is installed), beside the web UI.

aimm-mcp is optional: without it, or with ``aimm webui --no-mcp``, there is no ``/mcp``. With
it, ``/mcp`` serves aimm's tools to an MCP client (Claude Code, Codex, ...) over the web UI's
engine and log, behind aimm-mcp's own bearer token (``$AIMM_HOME/mcp-token``): the web UI's
sign-in, its cookies and a reverse proxy's login do not apply to it.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any

from ai_marketplace_monitor.engine import Engine

from .logs import LogBroadcastHandler

__all__ = ["mcp_module", "mcp_mount"]


def mcp_module() -> Any:
    """aimm-mcp, or None if it is not installed."""
    try:
        return importlib.import_module("aimm_mcp")
    except ImportError:
        return None


def mcp_mount(
    engine: Engine,
    log_handler: LogBroadcastHandler,
    *,
    host: str,
    behind_proxy: bool,
    logger: logging.Logger,
) -> Any:
    """aimm-mcp's ``/mcp`` (its ``Mount``) over the engine; None without aimm-mcp.

    Behind a reverse proxy, which sends its own Host header, the Host and Origin are not
    checked (the token still is).
    """
    module = mcp_module()
    if module is None:
        return None
    try:
        return module.http_mount(
            engine,
            log_handler,
            host=host,
            check_host=False if behind_proxy else None,
            logger=logger,
        )
    except Exception as e:  # e.g. the token cannot be written: the web UI runs without it
        logger.error(f"[MCP] The MCP server cannot be served: {e}")
        return None
