"""A config file that is not writable is read-only in the web UI."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest
from conftest import ORIGIN
from fastapi.testclient import TestClient

if os.geteuid() == 0:  # root writes any file
    pytest.skip("permissions do not stop root", allow_module_level=True)


@pytest.fixture
def locked(config_dir: Path) -> Iterator[Path]:
    base = config_dir / "config.toml"
    base.chmod(0o444)
    yield base
    base.chmod(0o644)


def test_the_list_says_which_files_are_read_only(client: TestClient, locked: Path) -> None:
    files = {f["id"]: f["read_only"] for f in client.get("/api/status").json()["config_files"]}
    assert files == {"base": True, "tenant:alice": False, "tenant:bob": False}


def test_a_read_only_file_is_shown_but_not_saved(client: TestClient, locked: Path) -> None:
    shown = client.get("/api/config/file/base").json()
    assert "[ai.demo]" in shown["content"]
    before = locked.read_text()
    response = client.put(
        "/api/config/file/base",
        json={"content": before.replace("[ai.demo]\n", ""), "base_mtime": shown["mtime"]},
        headers=ORIGIN,
    )
    assert response.status_code == 403 and "read-only" in response.json()["error"]
    assert locked.read_text() == before
    # the user's own file still saves
    mine = client.get("/api/config/file/tenant:alice").json()
    response = client.put(
        "/api/config/file/tenant:alice",
        json={"content": mine["content"] + "\n# mine\n", "base_mtime": mine["mtime"]},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.json()


def test_the_chat_does_not_start_on_a_read_only_file(client: TestClient, locked: Path) -> None:
    with client.websocket_connect("/ws/configure?file=base", headers=ORIGIN) as ws:
        message = ws.receive_json()
        assert message["kind"] == "error" and "read-only" in message["text"]
        assert ws.receive_json() == {"type": "done", "exit_code": 1}
