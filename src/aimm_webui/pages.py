"""Pages that plugins add to the web UI (``Provider.web_pages``), and the browser view.

A page is any object with a ``path`` (its URL is ``/pages/<path>``) and a ``title`` (its
link in the header). A page that has a ``router`` (a FastAPI ``APIRouter``) is served by it,
under ``/pages/<path>``; the web UI serves the others itself: the browser view (path
``browser``, declared by aimm-browser), or a short note that the page has nothing to show yet.

The browser view shows aimm's Chromium, e.g. to finish a marketplace's login check. Chromium
runs as a window on the machine aimm runs on; to see it in the web UI that machine needs a VNC
server showing the window (as aimm's Docker image has) and noVNC:

- ``AIMM_ENABLE_VNC=1`` turns the view on;
- ``AIMM_NOVNC_DIR``: noVNC's files (default ``/usr/share/novnc``), served at ``/vnc``;
- ``AIMM_VNC_HOST`` and ``AIMM_VNC_PORT``: the VNC server (default ``127.0.0.1:5900``),
  which ``/ws/vnc`` connects the page to.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping

from ai_marketplace_monitor.plugins import provider_classes
from fastapi import WebSocket, WebSocketDisconnect

BROWSER = "browser"
VNC_URL = "/vnc/vnc.html?path=ws/vnc&autoconnect=1&resize=scale"


def web_pages() -> List[Any]:
    """The pages of the installed providers, each path once."""
    found: Dict[str, Any] = {}
    for cls in provider_classes():
        for page in cls.web_pages():
            path = str(getattr(page, "path", "")).strip("/")
            if path and path not in found:
                found[path] = page
    return list(found.values())


@dataclass
class VncSettings:
    novnc_dir: Path
    host: str = "127.0.0.1"
    port: int = 5900

    @classmethod
    def from_environment(
        cls: type["VncSettings"], environ: Mapping[str, str] | None = None
    ) -> "VncSettings | None":
        """The VNC bridge's settings; None unless it is turned on and noVNC is there."""
        environ = os.environ if environ is None else environ
        if environ.get("AIMM_ENABLE_VNC") != "1":
            return None
        novnc = Path(environ.get("AIMM_NOVNC_DIR", "/usr/share/novnc"))
        if not novnc.is_dir():
            return None
        return cls(
            novnc,
            environ.get("AIMM_VNC_HOST", "127.0.0.1"),
            int(environ.get("AIMM_VNC_PORT", "5900")),
        )


def page_url(page: Any, vnc: VncSettings | None) -> str:
    path = str(page.path).strip("/")
    return VNC_URL if path == BROWSER and vnc is not None else f"/pages/{path}"


def placeholder(page: Any) -> str:
    """The HTML of a page that the web UI cannot show (yet)."""
    title = html.escape(str(getattr(page, "title", page.path)))
    if str(page.path).strip("/") == BROWSER:
        text = (
            "aimm's browser runs as a window on the machine where aimm runs: look for it "
            "there. To see it here, run aimm where a VNC server shows that window, with "
            "noVNC, and set AIMM_ENABLE_VNC=1 (aimm's Docker image does)."
        )
    else:
        text = "This page has nothing to show in this version of the web UI."
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title></head>"
        f"<body style='font-family:sans-serif;max-width:40em;margin:3em auto'>"
        f"<h1>{title}</h1><p>{html.escape(text)}</p><p><a href='/'>Back to aimm</a></p>"
        f"</body></html>"
    )


def vnc_subprotocol(header: str | None) -> str | None:
    """The web socket subprotocol noVNC asks for ("binary"), only if it asks."""
    if not header:
        return None
    requested = {part.strip().lower() for part in header.split(",")}
    return "binary" if "binary" in requested else None


async def bridge_vnc(websocket: WebSocket, vnc: VncSettings) -> None:
    """Connect an accepted web socket to the VNC server, both ways, until one side closes."""
    try:
        reader, writer = await asyncio.open_connection(vnc.host, vnc.port)
    except OSError:
        await websocket.close(code=1011)
        return

    async def to_vnc() -> None:
        try:
            while True:
                writer.write(await websocket.receive_bytes())
                await writer.drain()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def to_page() -> None:
        try:
            while chunk := await reader.read(65536):
                await websocket.send_bytes(chunk)
        finally:
            with contextlib.suppress(Exception):
                await websocket.close()

    tasks = {asyncio.create_task(to_vnc()), asyncio.create_task(to_page())}
    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
