from __future__ import annotations

import csv
import io
import logging
from pathlib import Path
from typing import Any, Dict

import pytest
from ai_marketplace_monitor.engine import Engine
from ai_marketplace_monitor.evaluations import EvaluationRecord, record_evaluation
from conftest import ORIGIN, tenant_file
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from aimm_webui.logs import LogBroadcastHandler


def test_health_needs_no_session(client: TestClient) -> None:
    client.cookies.clear()
    assert client.get("/api/health").json() == {"ok": True}


def test_index_and_static(client: TestClient) -> None:
    assert "AI Marketplace Monitor" in client.get("/").text
    assert client.get("/static/app.js").status_code == 200


def test_status(client: TestClient) -> None:
    status = client.get("/api/status").json()
    tenants = {t["name"]: t for t in status["monitor"]["tenants"]}
    assert set(tenants) == {"alice", "bob"}
    alice = tenants["alice"]
    assert alice["running"] and not alice["paused"] and alice["error"] is None
    assert alice["items"] == ["bike"] and alice["file"] == "tenant:alice"
    assert any(t["kind"] == "search" for t in alice["timers"])
    assert [f["id"] for f in status["config_files"]] == ["base", "tenant:alice", "tenant:bob"]
    assert status["monitor"]["paused"] is False
    assert status["open"] is True
    assert {"name": "ai-marketplace-monitor", "version": status["version"]} in status["versions"]


def test_pause_and_resume(client: TestClient, engine: Engine) -> None:
    assert client.post("/api/monitor/pause").json()["paused"] is True
    assert engine.is_paused()
    assert client.post("/api/monitor/resume").json()["paused"] is False
    response = client.post("/api/monitor/pause", json={"tenant": "bob"}).json()
    assert engine.is_paused("bob") and not engine.is_paused("alice")
    assert {t["name"]: t["paused"] for t in response["tenants"]} == {"alice": False, "bob": True}
    client.post("/api/monitor/resume", json={"tenant": "bob"})
    assert not engine.is_paused("bob")
    assert client.post("/api/monitor/pause", json={"tenant": "carol"}).status_code == 404


def test_changes_need_the_csrf_token(client: TestClient, engine: Engine) -> None:
    token = client.headers.pop("X-CSRF-Token")
    assert client.post("/api/monitor/pause").status_code == 403
    assert not engine.is_paused()
    client.headers["X-CSRF-Token"] = token
    assert client.post("/api/monitor/pause").status_code == 200


def test_search_now(client: TestClient) -> None:
    fired = client.post("/api/monitor/search", json={"tenant": "alice"}).json()["searches"]
    assert fired == ["search:bike:demo"]
    assert len(client.post("/api/monitor/search").json()["searches"]) == 2


def _record(
    engine: Engine, tenant: str, listing: str, stage: str, rating: int | None, **kw: str
) -> None:
    values: Dict[str, Any] = {
        "item": "bike",
        "marketplace": "demo",
        "url": f"https://demo.example/item/{listing}",
        "title": f"Bike {listing}",
        "price": "$100",
        "location": "Houston, TX",
        "seller": "Pat",
        "condition": "used",
        "ai_comment": "",
        "reason": "",
        **kw,
    }
    store = engine.tenants[tenant].store
    record_evaluation(
        store,
        EvaluationRecord(
            time=store.now() - int(listing), id=listing, stage=stage, rating=rating, **values
        ),
    )


def test_evaluations(client: TestClient, engine: Engine) -> None:
    _record(engine, "alice", "1", "notified", 5, ai_comment="great deal")
    _record(engine, "alice", "2", "rejected", 2)
    _record(engine, "alice", "3", "excluded", None, reason="=keyword")
    _record(engine, "bob", "4", "notified", 4, item="guitar")
    data = client.get("/api/evaluations", params={"tenant": "alice"}).json()
    assert [r["id"] for r in data["records"]] == ["1", "2", "3"]
    assert data["total"] == 3 and data["items"] == ["bike"]
    assert {r["tenant"] for r in data["records"]} == {"alice"}
    every = client.get("/api/evaluations").json()
    assert every["total"] == 4 and every["items"] == ["bike", "guitar"]
    by_rating = client.get("/api/evaluations", params={"sort": "rating", "order": "asc"}).json()
    assert [r["id"] for r in by_rating["records"]] == ["2", "4", "1", "3"]
    assert [
        r["id"] for r in client.get("/api/evaluations", params={"min_rating": 4}).json()["records"]
    ] == ["1", "4"]
    assert [
        r["id"] for r in client.get("/api/evaluations", params={"q": "GREAT"}).json()["records"]
    ] == ["1"]
    assert client.get("/api/evaluations", params={"stage": "lost"}).status_code == 400
    assert client.get("/api/evaluations", params={"tenant": "carol"}).status_code == 404

    response = client.get("/api/evaluations.csv", params={"tenant": "alice", "stage": "excluded"})
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert len(rows) == 1 and rows[0]["reason"] == "'=keyword"  # not a formula

    found = list(csv.DictReader(io.StringIO(client.get("/api/found.csv").text)))
    assert sorted(r["url"][-1] for r in found) == ["1", "4"]


def test_config_files_mask_secrets(client: TestClient, config_dir: Path) -> None:
    base = client.get("/api/config/file/base").json()
    assert "secret-token" not in base["content"]
    assert 'demo_token = "<REDACTED>"' in base["content"]
    assert base["has_masked_secrets"]
    assert [s["name"] for s in base["sections"]] == [
        "marketplace.demo",
        "ai.demo",
        "notification.phone",
    ]
    # saving the masked text keeps the secret
    content = base["content"].replace('"houston"', '"austin"')
    saved = client.put(
        "/api/config/file/base", json={"content": content, "base_mtime": base["mtime"]}
    )
    assert saved.status_code == 200, saved.text
    on_disk = (config_dir / "config.toml").read_text()
    assert 'demo_token = "secret-token"' in on_disk and '"austin"' in on_disk
    assert client.get("/api/config/file/nope").status_code == 404


def test_put_tenant_file_reloads_the_engine(
    client: TestClient, engine: Engine, config_dir: Path
) -> None:
    alice = client.get("/api/config/file/tenant:alice").json()
    content = tenant_file("scooter", "alice")
    response = client.put(
        "/api/config/file/tenant:alice", json={"content": content, "base_mtime": alice["mtime"]}
    )
    assert response.status_code == 200, response.text
    assert (config_dir / "alice.toml").read_text() == content
    assert list(engine.tenants["alice"].config.item_targets) == ["scooter"]
    tenants = {t["name"]: t for t in response.json()["monitor"]["tenants"]}
    assert tenants["alice"]["items"] == ["scooter"]


def test_put_rejects_wrong_configs(client: TestClient, config_dir: Path) -> None:
    before = (config_dir / "alice.toml").read_text()
    # a tenant's file never sets a secret
    secret = before + '\n[notification.mine]\ntype = "demo"\ndemo_token = "x"\n'
    response = client.put("/api/config/file/tenant:alice", json={"content": secret})
    assert response.status_code == 400
    assert "secret" in response.json()["error"]
    syntax = client.put("/api/config/file/tenant:alice", json={"content": "[item.x"})
    assert syntax.status_code == 400 and "TOML" in syntax.json()["error"]
    unknown = client.put(
        "/api/config/file/tenant:alice",
        json={"content": '[item.x]\nsearch_phrases = "x"\nmarketplace = "nope"\n'},
    )
    assert unknown.status_code == 400
    assert (config_dir / "alice.toml").read_text() == before
    # a base that breaks a tenant is not saved either
    broken = client.put(
        "/api/config/file/base", json={"content": "[monitor]\nno_such_option = 1\n"}
    )
    assert broken.status_code == 400 and "no_such_option" in broken.json()["error"]


def test_put_refuses_a_file_changed_on_disk(client: TestClient, config_dir: Path) -> None:
    alice = client.get("/api/config/file/tenant:alice").json()
    path = config_dir / "alice.toml"
    path.write_text(path.read_text() + "\n")
    stale = alice["mtime"] - 10
    response = client.put(
        "/api/config/file/tenant:alice", json={"content": alice["content"], "base_mtime": stale}
    )
    assert response.status_code == 409


def test_validate(client: TestClient) -> None:
    ok = client.post(
        "/api/config/validate", json={"file": "tenant:bob", "content": tenant_file("drum")}
    )
    assert ok.json() == {"valid": True, "error": None}
    bad = client.post(
        "/api/config/validate", json={"file": "tenant:bob", "content": "[monitor]\nx = 1\n"}
    )
    assert bad.json()["valid"] is False and "user section" in bad.json()["error"]


def test_log_records(client: TestClient, log_handler: LogBroadcastHandler) -> None:
    logger = logging.getLogger("aimm.alice")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(log_handler)
    try:
        logger.info("[bold]Searching[/bold] for bike, api_key=abcdefghijklmnop")
        records = client.get("/api/logs").json()["records"]
        assert records[-1]["message"] == "Searching for bike, api_key=***REDACTED***"
        assert records[-1]["tenant"] == "alice"
        assert client.get("/api/logs", params={"level": "ERROR"}).json()["records"] == []
        assert client.get("/api/logs", params={"tenant": "bob"}).json()["records"] == []
        with client.websocket_connect("/ws/stream", headers=ORIGIN) as ws:
            assert ws.receive_json()["type"] == "hello"
            logger.warning("Quota is used up")
            message = ws.receive_json()
            assert message["type"] == "log"
            assert message["record"]["message"] == "Quota is used up"
            assert message["record"]["level"] == "WARNING"
    finally:
        logger.removeHandler(log_handler)


def test_web_sockets_need_the_web_uis_origin(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect(
            "/ws/stream", headers={"origin": "http://evil.example"}
        ) as ws:
            ws.receive_json()
    assert e.value.code == 4403


def test_forms(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_marketplace_monitor.testing import DemoMarketplace

    schema = [{"key": "category", "label": "Category", "type": "text"}]
    monkeypatch.setattr(DemoMarketplace, "form_schema", classmethod(lambda cls: schema))
    monkeypatch.setattr(DemoMarketplace, "item_form_schema", classmethod(lambda cls: schema))
    data = client.get("/api/forms").json()
    assert data["forms"]["marketplace.demo"] == schema
    assert data["forms"]["item.demo"] == schema
    assert data["type_keys"]["marketplace"] == "market_type"
