"""The MCP server at /mcp (aimm-mcp), with and without it installed."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator

import httpx
import pytest
from aimm_core.engine import Engine
from fastapi.testclient import TestClient

from aimm_webui import mcp_server
from aimm_webui.auth import Auth
from aimm_webui.logs import LogBroadcastHandler
from aimm_webui.server import create_app

needs_mcp = pytest.mark.skipif(mcp_server.mcp_module() is None, reason="needs aimm-mcp")

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _aimm() -> str:
    found = shutil.which("aimm", path=str(Path(sys.executable).parent))
    if found is None:
        pytest.skip("aimm is not installed beside this Python")
    return found


def token_file() -> Path:
    return Path(os.environ["AIMM_HOME"]) / "mcp-token"


def rpc(response: Any) -> Dict[str, Any]:
    """The JSON-RPC message of a response: JSON, or the data of an SSE event."""
    if response.headers["content-type"].startswith("application/json"):
        return response.json()
    lines = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")]
    return json.loads(lines[-1])


@pytest.fixture
def mcp_client(engine: Engine, log_handler: LogBroadcastHandler) -> Iterator[TestClient]:
    # TestClient's Host is "testserver", as behind a proxy
    mount = mcp_server.mcp_mount(
        engine,
        log_handler,
        host="127.0.0.1",
        behind_proxy=True,
        logger=logging.getLogger("aimm"),
    )
    assert mount is not None
    app = create_app(engine, Auth(), log_handler, urls=["http://127.0.0.1:8467"], mcp=mount)
    # entering the client runs the app's lifespan: the MCP session manager
    with TestClient(app) as client:
        yield client


@needs_mcp
def test_mcp_needs_its_token_not_the_web_uis(mcp_client: TestClient) -> None:
    refused = mcp_client.post("/mcp", json=INITIALIZE, headers=ACCEPT)
    assert refused.status_code == 401
    # signed in to the web UI does not help
    mcp_client.post("/api/login", json={})
    assert mcp_client.post("/mcp", json=INITIALIZE, headers=ACCEPT).status_code == 401
    wrong = {**ACCEPT, "Authorization": "Bearer nope"}
    assert mcp_client.post("/mcp", json=INITIALIZE, headers=wrong).status_code == 401
    path = token_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@needs_mcp
def test_mcp_answers_through_the_web_ui(mcp_client: TestClient, engine: Engine) -> None:
    token = token_file().read_text().strip()
    headers = {**ACCEPT, "Authorization": f"Bearer {token}"}
    opened = mcp_client.post("/mcp", json=INITIALIZE, headers=headers)
    assert opened.status_code == 200, opened.text
    assert "running monitor" in rpc(opened)["result"]["instructions"]
    headers["mcp-session-id"] = opened.headers["mcp-session-id"]
    headers["mcp-protocol-version"] = "2025-06-18"
    mcp_client.post(
        "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers
    )
    listed = rpc(
        mcp_client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=headers
        )
    )
    names = {t["name"] for t in listed["result"]["tools"]}
    assert {"monitor_status", "search_now", "list_sections", "list_evaluations"} <= names
    called = rpc(
        mcp_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "pause_monitor", "arguments": {"tenant": "bob"}},
            },
            headers=headers,
        )
    )
    assert not called["result"]["isError"], called
    # the web UI's engine
    assert engine.is_paused("bob") and not engine.is_paused("alice")


@needs_mcp
def test_status_says_how_to_connect(mcp_client: TestClient) -> None:
    mcp = mcp_client.get("/api/status").json()["mcp"]
    token = token_file().read_text().strip()
    assert mcp["url"] == "http://127.0.0.1:8467/mcp"
    assert mcp["token_file"] == str(token_file())
    assert mcp["connect"].startswith("claude mcp add --transport http aimm ")
    assert token not in json.dumps(mcp)


def test_without_aimm_mcp(
    monkeypatch: pytest.MonkeyPatch, engine: Engine, log_handler: LogBroadcastHandler
) -> None:
    monkeypatch.setattr(mcp_server, "mcp_module", lambda: None)
    assert (
        mcp_server.mcp_mount(
            engine, log_handler, host="127.0.0.1", behind_proxy=False, logger=engine.logger
        )
        is None
    )
    with TestClient(create_app(engine, Auth(), log_handler)) as client:
        assert client.get("/api/status").json()["mcp"] is None
        assert client.post("/mcp", json=INITIALIZE, headers=ACCEPT).status_code in (404, 405)
        assert client.get("/api/health").json() == {"ok": True}


@needs_mcp
@pytest.mark.parametrize("no_mcp", [False, True])
def test_aimm_webui_serves_mcp(tmp_path: Path, no_mcp: bool) -> None:
    """The real command: /mcp answers (its lifespan runs in uvicorn), unless --no-mcp."""
    home = tmp_path  # aimm's home: its config.toml, and the MCP token
    config = tmp_path / "config.toml"
    config.write_text("[monitor]\n")
    port = _free_port()
    env = {**os.environ, "AIMM_HOME": str(tmp_path), "HOME": str(tmp_path)}
    env.pop("AIMM_WEBUI_AUTH", None)
    command = [_aimm(), "webui", "--port", str(port)]
    process = subprocess.Popen(
        command + (["--no-mcp"] if no_mcp else []),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 30
        while True:
            try:
                httpx.get(f"{url}/api/health", timeout=1)
                break
            except httpx.TransportError:
                if time.time() > deadline or process.poll() is not None:
                    raise
                time.sleep(0.2)
        status = httpx.get(f"{url}/api/status", timeout=5).json()
        if no_mcp:
            assert status["mcp"] is None and not (home / "mcp-token").exists()
            assert httpx.post(f"{url}/mcp", json=INITIALIZE, timeout=5).status_code in (404, 405)
        else:
            assert status["mcp"]["url"] == f"{url}/mcp"
            token = (home / "mcp-token").read_text().strip()
            headers = {**ACCEPT, "Authorization": f"Bearer {token}"}
            opened = httpx.post(f"{url}/mcp", json=INITIALIZE, headers=headers, timeout=5)
            assert opened.status_code == 200, opened.text
            assert rpc(opened)["result"]["serverInfo"]["name"] == "aimm"
    finally:
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=30)
    assert process.returncode == 0, output
    assert "Traceback" not in output
    if no_mcp:
        assert "[MCP]" not in output
    else:
        assert "[MCP] The MCP server is at" in output and "mcp-token" in output
        assert token not in output
