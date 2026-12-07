"""Running ``aimm webui``: the engine, and the web UI's server in the same asyncio loop.

The engine runs as for ``aimm run``. The log goes to the terminal and the log file as for
``aimm run``, and to the web UI. With aimm-mcp installed (and without ``--no-mcp``), the MCP
server is at ``/mcp`` too.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import socket
from typing import Any, Iterator, List

import uvicorn
from aimm_core.cli import (
    account_name,
    base_config,
    layer_file,
    open_engine,
    run_engine,
    setup_logging,
)
from aimm_core.engine import Engine
from aimm_core.utils import hilight

from .auth import LOOPBACK, Auth, resolve_auth
from .logs import LogBroadcastHandler
from .mcp_server import mcp_mount
from .pages import VncSettings
from .server import create_app


def urls(host: str, port: int) -> List[str]:
    """Where the web UI can be opened."""
    if host in LOOPBACK:
        return [f"http://127.0.0.1:{port}"]
    if host not in ("0.0.0.0", "::"):  # noqa: S104
        return [f"http://{host}:{port}"]
    # every address of this computer
    found = [f"http://127.0.0.1:{port}"]
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            address = str(info[4][0])
            if address not in ("127.0.0.1", "::1"):
                found.append(
                    f"http://[{address}]:{port}" if ":" in address else f"http://{address}:{port}"
                )
    except socket.gaierror:
        pass
    return list(dict.fromkeys(found))


class Server(uvicorn.Server):
    """uvicorn's server, leaving SIGINT and SIGTERM to the engine (``run_engine``)."""

    @contextlib.contextmanager
    def capture_signals(self: "Server") -> Iterator[None]:
        yield


async def serve(server: Server, engine: Engine, logger: logging.Logger) -> None:
    """Serve the web UI; if the server stops (e.g. the port is taken), stop the engine too.

    When the engine stops (``run_engine`` cancels this), the server shuts down in order, its
    lifespan included (the MCP server's sessions), rather than being cancelled.
    """
    task = asyncio.ensure_future(server.serve())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        server.should_exit = True
        await asyncio.gather(task, return_exceptions=True)
        raise
    except SystemExit:  # uvicorn exits when it cannot start
        logger.error(
            f"""{hilight("[WebUI]", "fail")} The web UI could not start on {server.config.host}:{server.config.port}."""
        )
    finally:
        engine.request_stop()


def announce(logger: logging.Logger, auth: Auth, where: List[str]) -> None:
    """Say where the web UI is, and how to sign in."""
    for url in where:
        logger.info(f"""{hilight("[WebUI]", "succ")} The web UI is at {hilight(url)}""")
    if auth.proxy is not None:
        level = logging.INFO if auth.proxy.verified else logging.WARNING
        logger.log(level, f"""{hilight("[WebUI]", "info")} {auth.proxy.describe()}.""")
    elif auth.needs_password:
        where_password = (
            f"the password in {auth.password_file}"
            + (" (generated just now)" if auth.generated else "")
            if auth.password_file is not None
            else "AIMM_WEBUI_PASSWORD"
        )
        logger.info(
            f"""{hilight("[WebUI]", "info")} Sign in as {hilight(str(auth.username))} with {where_password}."""
        )


def announce_mcp(logger: logging.Logger, mcp: Any, url: str) -> None:
    """Say where the MCP server is, and how to connect to it (the token's file, not the token)."""
    info = mcp.info(url)
    logger.info(f"""{hilight("[MCP]", "succ")} The MCP server is at {hilight(info["url"])}""")
    logger.info(
        f"""{hilight("[MCP]", "info")} Its token is in {info["token_file"]}. Connect Claude Code with: {info["connect"]}"""
    )


def run(args: argparse.Namespace) -> int:
    """Run the engine and the web UI until interrupted; the exit code."""
    base = base_config(args.path)
    own = args.layer if args.layer is not None and args.layer.resolve() != base else None
    logger = setup_logging(args.verbose, base.parent, account=account_name(own))
    handler = LogBroadcastHandler()
    logging.getLogger().addHandler(handler)
    try:
        auth = resolve_auth(args.host, base)
    except ValueError as e:
        logger.error(f"""{hilight("[WebUI]", "fail")} {e}""")
        return 1
    # a config that cannot be read is shown, and fixed, on the page; a --config file that
    # is not there yet is made when the page saves it
    try:
        layer = layer_file(args.path, args.layer)
        engine = open_engine(args.path, [], logger, layer=layer, open_broken_base=True)
    except ValueError as e:
        logger.error(f"""{hilight("[Config]", "fail")} {e}""")
        return 1
    snapshot = engine.source.snapshot()
    if not snapshot.tenants and snapshot.error is None:
        logger.info(
            f"""{hilight("[Config]", "info")} Nothing to monitor yet: add an item to {layer or base} in the web UI."""
        )
    where = urls(args.host, args.port)
    mcp = None
    if getattr(args, "mcp", True):
        mcp = mcp_mount(
            engine, handler, host=args.host, behind_proxy=auth.proxy is not None, logger=logger
        )
    app = create_app(
        engine, auth, handler, urls=where, vnc=VncSettings.from_environment(), mcp=mcp
    )
    config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
        # the MCP server's session manager runs in the app's lifespan
        lifespan="on" if mcp is not None else "off",
        # an MCP client's open stream does not hold up stopping
        timeout_graceful_shutdown=3,
    )
    announce(logger, auth, where)
    if mcp is not None:
        announce_mcp(logger, mcp, where[0])
    try:
        asyncio.run(run_engine(engine, serve(Server(config), engine, logger)))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        logger.error(f"""{hilight("[Monitor]", "fail")} {e}""")
        return 1
    return 0
