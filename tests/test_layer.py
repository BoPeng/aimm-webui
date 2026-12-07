"""``aimm webui --config FILE``: your file is edited, config.toml under it is only read."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Dict, Iterator

import pytest
from aimm_core.cli import parser
from aimm_core.engine import Engine, EngineOptions, FileSource
from aimm_core.testing import MemoryStore
from conftest import BASE, FAST, ORIGIN, signed_in
from fastapi.testclient import TestClient

from aimm_webui import chat
from aimm_webui.auth import Auth
from aimm_webui.logs import LogBroadcastHandler
from aimm_webui.server import create_app

MINE = '[item.bike]\nsearch_phrases = "bike"\n\n[user]\ndemo_chat = "me"\n'


@pytest.fixture
def files(tmp_path: Path) -> Path:
    (tmp_path / "config.toml").write_text(BASE)
    (tmp_path / "mine.toml").write_text(MINE)
    return tmp_path


@pytest.fixture
def client(files: Path) -> Iterator[TestClient]:
    source = FileSource(files / "config.toml", layer=files / "mine.toml")
    engine = Engine(source, EngineOptions(**FAST), store=MemoryStore())
    engine.open()
    with TestClient(create_app(engine, Auth(), LogBroadcastHandler())) as found:
        yield signed_in(found)
    engine.close()


def put(client: TestClient, file_id: str, content: str) -> object:
    shown = client.get(f"/api/config/file/{file_id}").json()
    return client.put(
        f"/api/config/file/{file_id}",
        json={"content": content, "base_mtime": shown["mtime"]},
        headers=ORIGIN,
    )


def test_two_files_and_only_yours_can_change(client: TestClient, files: Path) -> None:
    listed = client.get("/api/status").json()["config_files"]
    assert [(f["id"], f["name"], f["read_only"]) for f in listed] == [
        ("base", "config.toml", True),
        ("config", "mine.toml", False),
    ]
    before = (files / "config.toml").read_text()
    response = put(client, "base", "[ai.demo]\n")
    assert response.status_code == 403  # type: ignore[attr-defined]
    assert (files / "config.toml").read_text() == before


def test_your_file_may_hold_a_password(client: TestClient, files: Path) -> None:
    mine = MINE + '\n[notification.mine]\ntype = "demo"\ndemo_token = "my-secret"\n'
    response = put(client, "config", mine)
    assert response.status_code == 200, response.json()  # type: ignore[attr-defined]
    assert "my-secret" in (files / "mine.toml").read_text()
    assert "my-secret" not in client.get("/api/config/file/config").json()["content"]


def test_the_chat_edits_your_file_over_the_base(
    client: TestClient, files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: Dict[str, object] = {}

    class Configure:
        @staticmethod
        async def chat(file: Path, ui: object, **options: object) -> bool:
            seen.update(file=file, **options)
            await asyncio.sleep(0)
            return False

    monkeypatch.setattr(chat, "configure_module", lambda: Configure)
    with client.websocket_connect("/ws/configure?file=config", headers=ORIGIN) as ws:
        assert ws.receive_json()["type"] == "done"
    assert (seen["file"], seen["base"], seen["layer"]) == (
        files / "mine.toml",
        files / "config.toml",
        True,
    )


def test_the_command_takes_one_file_with_config() -> None:
    args = parser().parse_args(["webui", "--config", "mine.toml"])
    assert args.layer == Path("mine.toml") and not hasattr(args, "tenants")
    with pytest.raises(SystemExit):
        parser().parse_args(["webui", "alice.toml"])
