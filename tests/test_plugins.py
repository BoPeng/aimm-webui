"""Settings > Plugins: listing, installing and uninstalling aimm packages."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from ai_marketplace_monitor.engine import Engine
from conftest import signed_in
from fastapi.testclient import TestClient

from aimm_webui import plugins
from aimm_webui.auth import Auth
from aimm_webui.logs import LogBroadcastHandler
from aimm_webui.plugins import PluginManager, PyPI
from aimm_webui.server import create_app


class FakePyPI(PyPI):
    """PyPI with the versions a test gives."""

    def __init__(self: "FakePyPI", versions: Dict[str, str]) -> None:
        super().__init__()
        self.versions = versions

    def latest(self: "FakePyPI", name: str) -> str | None:
        return self.versions.get(name)


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> List[List[str]]:
    """The commands the manager runs (pip, playwright), which all succeed."""
    ran: List[List[str]] = []

    def run(command: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
        ran.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="ok\n")

    monkeypatch.setattr(plugins.subprocess, "run", run)
    monkeypatch.setattr(plugins.importlib.util, "find_spec", lambda name: None)
    return ran


@pytest.fixture
def manager() -> PluginManager:
    return PluginManager(pypi=FakePyPI({"aimm-ebay": "0.2.0", "aimm-ntfy": "0.1.0"}))


@pytest.fixture
def plugin_client(
    engine: Engine, log_handler: LogBroadcastHandler, manager: PluginManager
) -> Iterator[TestClient]:
    with TestClient(create_app(engine, Auth(), log_handler, plugins=manager)) as client:
        yield signed_in(client)


def wait(manager: PluginManager) -> None:
    for _ in range(100):
        if manager.task.state != "running":
            return
        time.sleep(0.02)


def test_the_catalog_names_every_known_package() -> None:
    names = [p["name"] for p in plugins.catalog()]
    assert {
        "ai-marketplace-monitor",
        "aimm-webui",
        "aimm-mcp",
        "aimm-ebay",
        "aimm-facebook",
    } <= set(names)
    facebook = next(p for p in plugins.catalog() if p["name"] == "aimm-facebook")
    assert facebook["source"].startswith("git+https://")


def test_the_list_marks_what_is_installed_and_what_pypi_has(manager: PluginManager) -> None:
    listing = manager.listing()
    rows = {p["name"]: p for p in listing["plugins"]}
    # aimm and this web UI are installed, and never removed here
    assert (
        rows["ai-marketplace-monitor"]["installed"] and rows["ai-marketplace-monitor"]["protected"]
    )
    assert rows["aimm-webui"]["installed"] and rows["aimm-webui"]["protected"]
    assert rows["aimm-ebay"]["latest"] == "0.2.0" and rows["aimm-ebay"]["on_pypi"]
    assert rows["aimm-pushover"]["on_pypi"] is False
    # an unpublished package installs from its source
    assert rows["aimm-facebook"]["source"] and rows["aimm-facebook"]["latest"] is None
    # outside the Docker image, the page only lists
    assert listing["manage"] is False and "Docker image" in listing["reason"]


def test_without_permission_nothing_is_installed(
    plugin_client: TestClient, commands: List[List[str]]
) -> None:
    response = plugin_client.post("/api/plugins/install", json={"name": "aimm-ebay"})
    assert response.status_code == 409 and "Docker image" in response.json()["detail"]
    assert commands == []


def test_a_package_is_installed_by_name_or_url_and_uninstalled(
    plugin_client: TestClient,
    manager: PluginManager,
    commands: List[List[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIMM_WEBUI_PLUGINS", "1")
    response = plugin_client.post("/api/plugins/install", json={"name": "aimm_ebay"})
    assert response.json() == {"ok": True, "target": "aimm-ebay"}
    wait(manager)
    assert commands[-1][-2:] == ["install", "aimm-ebay"]
    # outside Docker aimm is not restarted: the page says to
    assert manager.task.state == "done"
    listing = plugin_client.get("/api/plugins").json()
    assert listing["manage"] is True and listing["task"]["state"] == "done"

    url = "git+https://github.com/BoPeng/aimm-facebook"
    assert plugin_client.post("/api/plugins/install", json={"url": url}).json()["target"] == url
    wait(manager)
    assert commands[-1][-2:] == ["install", url]

    monkeypatch.setattr(plugins, "installed", lambda: {"aimm-ntfy": "0.1.0"})
    response = plugin_client.post("/api/plugins/uninstall", json={"name": "aimm-ntfy"})
    assert response.status_code == 200
    wait(manager)
    assert commands[-1][-3:] == ["uninstall", "-y", "aimm-ntfy"]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"url": "http://example.com/x.whl"}, "https://"),
        ({"url": "git+https://x; rm -rf /"}, "https://"),
        ({"name": "--index-url=https://evil"}, "not a package name"),
        ({}, "a package name or a URL"),
    ],
)
def test_bad_requests_are_refused(
    plugin_client: TestClient,
    commands: List[List[str]],
    monkeypatch: pytest.MonkeyPatch,
    body: Dict[str, Any],
    error: str,
) -> None:
    monkeypatch.setenv("AIMM_WEBUI_PLUGINS", "1")
    response = plugin_client.post("/api/plugins/install", json=body)
    assert response.status_code == 400 and error in response.json()["detail"]
    assert commands == []


def test_aimm_and_the_web_ui_cannot_be_uninstalled(
    plugin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIMM_WEBUI_PLUGINS", "1")
    for name in ("ai-marketplace-monitor", "aimm-webui"):
        response = plugin_client.post("/api/plugins/uninstall", json={"name": name})
        assert response.status_code == 400 and "cannot be removed" in response.json()["detail"]


def test_in_the_docker_image_aimm_restarts_after_a_change(
    manager: PluginManager, commands: List[List[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIMM_DOCKER", "1")
    restarts: List[Any] = []
    monkeypatch.setattr(plugins, "restart_later", lambda logger: restarts.append(logger))
    manager.install(name="aimm-ebay")
    wait(manager)
    assert manager.task.state == "restarting" and len(restarts) == 1


def test_a_failed_install_says_why(
    manager: PluginManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIMM_WEBUI_PLUGINS", "1")

    def fail(command: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, 1, stdout="ERROR: No matching distribution\n")

    monkeypatch.setattr(plugins.subprocess, "run", fail)
    manager.install(name="aimm-nothing")
    wait(manager)
    assert manager.task.state == "failed" and "No matching distribution" in manager.task.error


def test_the_page_has_the_plugins_tab(plugin_client: TestClient) -> None:
    page = plugin_client.get("/").text
    assert 'data-settings-tab="plugins"' in page and 'id="plugins-url"' in page
    script = (Path(plugins.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
    assert "/api/plugins/install" in script
