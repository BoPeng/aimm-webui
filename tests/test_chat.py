"""The configure chat over /ws/configure, with a fake aimm-configure that follows its interface."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest
from aimm_core.engine import Engine
from conftest import ORIGIN, tenant_file
from fastapi.testclient import TestClient


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Install a fake aimm_configure; the calls of its chat()."""
    found: List[Dict[str, Any]] = []

    async def chat(
        file: Path, ui: Any, *, base: Path | None = None, logger: Any = None, layer: bool = False
    ) -> bool:
        found.append({"file": file, "base": base})
        await ui.say("Hello! What do you want to find?", "assistant")
        what = await ui.ask("You")
        if not await ui.confirm(f"Search for {what}?"):
            await ui.say("Nothing changed.")
            return False
        file.write_text(tenant_file(what, "alice"))
        await ui.say("Saved.", "success")
        return True

    module = types.ModuleType("aimm_configure")
    module.chat = chat  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "aimm_configure", module)
    return found


def _until(ws: Any, kind: str) -> Dict[str, Any]:
    while True:
        message = ws.receive_json()
        if message["type"] == kind:
            return message


def test_chat_edits_a_tenant_file(
    client: TestClient, calls: List[Dict[str, Any]], engine: Engine, config_dir: Path
) -> None:
    assert client.get("/api/status").json()["configure"] is True
    with client.websocket_connect("/ws/configure?file=tenant:alice", headers=ORIGIN) as ws:
        hello = ws.receive_json()
        assert hello == {
            "type": "message",
            "kind": "assistant",
            "text": "Hello! What do you want to find?",
            "markdown": True,
        }
        assert ws.receive_json() == {"type": "prompt", "prompt_type": "text", "prompt": "You"}
        ws.send_json({"type": "answer", "value": "kayak"})
        prompt = ws.receive_json()
        assert prompt["prompt_type"] == "confirm" and prompt["prompt"] == "Search for kayak?"
        ws.send_json({"type": "answer", "value": True})
        # the file changed: the page is told before the next message
        assert ws.receive_json() == {"type": "config_saved"}
        assert ws.receive_json()["text"] == "Saved."
        done = ws.receive_json()
        assert done == {"type": "done", "exit_code": 0, "saved": True, "cancelled": False}
    assert calls == [{"file": config_dir / "alice.toml", "base": config_dir / "config.toml"}]
    # the engine read the file again
    assert list(engine.tenants["alice"].config.item_targets) == ["kayak"]


def test_chat_on_the_base_has_no_base(client: TestClient, calls: List[Dict[str, Any]]) -> None:
    with client.websocket_connect("/ws/configure", headers=ORIGIN) as ws:
        _until(ws, "prompt")
        ws.send_json({"type": "answer", "value": "drum"})
        _until(ws, "prompt")
        ws.send_json({"type": "answer", "value": "no"})
        assert _until(ws, "message")["text"] == "Nothing changed."
        assert _until(ws, "done")["saved"] is False
    assert calls[0]["base"] is None


def test_ending_the_chat(client: TestClient, calls: List[Dict[str, Any]]) -> None:
    with client.websocket_connect("/ws/configure?file=tenant:bob", headers=ORIGIN) as ws:
        _until(ws, "prompt")
        ws.send_json({"type": "cancel"})
        done = _until(ws, "done")
    assert done["cancelled"] is True and done["saved"] is False


def test_unknown_file(client: TestClient, calls: List[Dict[str, Any]]) -> None:
    with client.websocket_connect("/ws/configure?file=tenant:carol", headers=ORIGIN) as ws:
        assert ws.receive_json()["kind"] == "error"
        assert ws.receive_json()["exit_code"] == 1
    assert calls == []


def test_without_aimm_configure(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "aimm_configure", None)  # import fails
    assert client.get("/api/status").json()["configure"] is False
    with client.websocket_connect("/ws/configure", headers=ORIGIN) as ws:
        message = ws.receive_json()
        assert message["kind"] == "error" and "pip install aimm-configure" in message["text"]
        assert ws.receive_json()["exit_code"] == 1


def test_an_older_aimm_configure(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # 0.1.1's chat: it knows nothing of --config files, or of read-only ones
    async def chat(file: Path, ui: Any, *, base: Path | None = None, logger: Any = None) -> bool:
        raise AssertionError("not to be called")

    module = types.ModuleType("aimm_configure")
    module.chat = chat  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "aimm_configure", module)
    with client.websocket_connect("/ws/configure", headers=ORIGIN) as ws:
        message = ws.receive_json()
        assert message["kind"] == "error" and 'aimm-configure>=0.1.2"' in message["text"]
        assert ws.receive_json()["exit_code"] == 1


def test_a_failing_chat(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def chat(file: Path, ui: Any, **_: Any) -> bool:
        raise RuntimeError("no AI service")

    module = types.ModuleType("aimm_configure")
    module.chat = chat  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "aimm_configure", module)
    with client.websocket_connect("/ws/configure", headers=ORIGIN) as ws:
        assert "no AI service" in ws.receive_json()["text"]
        assert ws.receive_json()["exit_code"] == 1
