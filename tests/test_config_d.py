"""Several users, each a file in config.d: the page edits config.toml only."""

from __future__ import annotations

from pathlib import Path

from aimm_core.engine import Engine, EngineOptions, FileSource
from aimm_core.testing import MemoryStore
from conftest import BASE, FAST, signed_in, tenant_file
from fastapi.testclient import TestClient

from aimm_webui.auth import Auth
from aimm_webui.logs import LogBroadcastHandler
from aimm_webui.server import create_app


def test_the_users_are_shown_and_only_config_toml_is_edited(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(BASE)
    (tmp_path / "config.d").mkdir()
    (tmp_path / "config.d" / "alice.toml").write_text(tenant_file("bike", "alice"))
    source = FileSource(tmp_path / "config.toml", directory=tmp_path / "config.d")
    engine = Engine(source, EngineOptions(**FAST), store=MemoryStore())
    engine.open()
    try:
        with TestClient(create_app(engine, Auth(), LogBroadcastHandler())) as client:
            status = signed_in(client).get("/api/status").json()
        assert [f["name"] for f in status["config_files"]] == ["config.toml"]
        # no "default" user: config.toml has no items of its own
        assert [t["name"] for t in status["monitor"]["tenants"]] == ["alice"]
    finally:
        engine.close()
