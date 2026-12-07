"""The plugins' pages, and the browser view's VNC bridge."""

from __future__ import annotations

import socket
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Sequence

import pytest
from ai_marketplace_monitor.engine import Engine
from ai_marketplace_monitor.testing import DemoMarketplace
from conftest import ORIGIN, signed_in
from fastapi import APIRouter
from fastapi.testclient import TestClient

from aimm_webui.auth import Auth
from aimm_webui.logs import LogBroadcastHandler
from aimm_webui.pages import VNC_URL, VncSettings
from aimm_webui.server import create_app


@dataclass(frozen=True)
class Page:
    path: str
    title: str
    router: Any = None


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> None:
    router = APIRouter()

    @router.get("/hello")
    async def hello() -> dict:
        return {"hello": "world"}

    found = (Page("browser", "Browser"), Page("stats", "Stats", router))

    def web_pages(cls: type) -> Sequence[Any]:
        return found

    monkeypatch.setattr(DemoMarketplace, "web_pages", classmethod(web_pages))


def test_pages(engine: Engine, pages: None) -> None:
    with TestClient(create_app(engine, Auth(), LogBroadcastHandler())) as client:
        listed = signed_in(client).get("/api/status").json()["pages"]
        assert listed == [
            {"path": "browser", "title": "Browser", "url": "/pages/browser"},
            {"path": "stats", "title": "Stats", "url": "/pages/stats"},
        ]
        assert "AIMM_ENABLE_VNC" in client.get("/pages/browser").text
        assert client.get("/pages/stats/hello").json() == {"hello": "world"}


@pytest.fixture
def vnc_server() -> Iterator[int]:
    """A TCP server that sends back what it receives, as a VNC server would answer."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def echo() -> None:
        conn, _ = server.accept()
        with conn:
            while data := conn.recv(1024):
                conn.sendall(data.upper())

    thread = threading.Thread(target=echo, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    server.close()


def test_vnc_bridge(engine: Engine, pages: None, vnc_server: int, tmp_path: Path) -> None:
    (tmp_path / "vnc.html").write_text("<html>noVNC</html>")
    vnc = VncSettings(tmp_path, "127.0.0.1", vnc_server)
    with TestClient(create_app(engine, Auth(), LogBroadcastHandler(), vnc=vnc)) as client:
        status = signed_in(client).get("/api/status").json()
        assert status["pages"][0]["url"] == VNC_URL
        assert "noVNC" in client.get("/vnc/vnc.html").text
        with client.websocket_connect("/ws/vnc", headers=ORIGIN, subprotocols=["binary"]) as ws:
            ws.send_bytes(b"rfb")
            assert ws.receive_bytes() == b"RFB"


def test_vnc_settings(tmp_path: Path) -> None:
    assert VncSettings.from_environment({}) is None
    assert (
        VncSettings.from_environment({"AIMM_ENABLE_VNC": "1", "AIMM_NOVNC_DIR": "/nope"}) is None
    )
    found = VncSettings.from_environment(
        {"AIMM_ENABLE_VNC": "1", "AIMM_NOVNC_DIR": str(tmp_path), "AIMM_VNC_PORT": "5901"}
    )
    assert found == VncSettings(tmp_path, "127.0.0.1", 5901)
