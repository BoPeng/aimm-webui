"""Fixtures: an engine of two tenants' files over a base config, with the demo providers.

The engine is opened (its tenants built, its timers scheduled) but not started: the tests
drive the web UI, which uses the engine directly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
from ai_marketplace_monitor.engine import Engine, EngineOptions, FileSource
from ai_marketplace_monitor.testing import MemoryStore, install_demo_providers
from fastapi.testclient import TestClient

from aimm_webui.auth import Auth
from aimm_webui.logs import LogBroadcastHandler
from aimm_webui.server import create_app

FAST: Dict[str, Any] = {
    "poll_interval": 0,
    "notify_settle": 0.005,
    "retry_delay": 0.005,
    "idle_wait": 0.02,
}
BASE = """\
[marketplace.demo]
search_city = "houston"

[ai.demo]

[notification.phone]
type = "demo"
demo_token = "secret-token"
"""


def tenant_file(item: str = "bike", user: str = "me") -> str:
    return f"""\
[item.{item}]
search_phrases = "{item}"

[user]
demo_chat = "{user}"
"""


# the Origin a page of the web UI sends with its web sockets
ORIGIN = {"origin": "http://testserver"}


@pytest.fixture(autouse=True)
def demo_providers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_demo_providers(monkeypatch)
    # never the real ~/.ai-marketplace-monitor
    monkeypatch.setenv("AIMM_HOME", str(tmp_path / "home"))
    for name in (
        "AIMM_WEBUI_AUTH",
        "AIMM_WEBUI_PASSWORD",
        "AIMM_WEBUI_USERNAME",
        "AIMM_ENABLE_VNC",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    path = tmp_path / "config"
    path.mkdir()
    (path / "config.toml").write_text(BASE)
    (path / "alice.toml").write_text(tenant_file("bike", "alice"))
    (path / "bob.toml").write_text(tenant_file("guitar", "bob"))
    return path


@pytest.fixture
def engine(config_dir: Path) -> Iterator[Engine]:
    source = FileSource(
        config_dir / "config.toml", [config_dir / "alice.toml", config_dir / "bob.toml"]
    )
    engine = Engine(source, EngineOptions(**FAST), store=MemoryStore())
    engine.open()
    yield engine
    engine.close()


@pytest.fixture
def log_handler() -> LogBroadcastHandler:
    return LogBroadcastHandler(capacity=100)


def signed_in(client: TestClient, **login: str) -> TestClient:
    """The client, signed in, sending its CSRF token with every request."""
    response = client.post("/api/login", json=login)
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    return client


@pytest.fixture
def client(engine: Engine, log_handler: LogBroadcastHandler) -> Iterator[TestClient]:
    with TestClient(create_app(engine, Auth(), log_handler)) as client:
        yield signed_in(client)
