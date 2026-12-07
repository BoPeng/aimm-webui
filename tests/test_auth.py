from __future__ import annotations

import stat
from pathlib import Path
from typing import Iterator

import pytest
from ai_marketplace_monitor.engine import Engine
from conftest import ORIGIN, signed_in
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from aimm_webui.auth import Auth, Sessions, origin_matches_host, resolve_auth
from aimm_webui.logs import LogBroadcastHandler
from aimm_webui.proxy_auth import ProxyAuth, ProxyAuthError
from aimm_webui.server import create_app

PASSWORD = "pass-word"


@pytest.fixture
def exposed(engine: Engine) -> Iterator[TestClient]:
    auth = Auth(exposed=True, username="admin", password=PASSWORD)
    with TestClient(create_app(engine, auth, LogBroadcastHandler())) as client:
        yield client


def test_loopback_needs_no_password(client: TestClient) -> None:
    client.cookies.clear()
    info = client.get("/api/auth/info").json()
    assert info["open"] is True
    assert client.get("/api/status").status_code == 200


def test_exposed_needs_the_password(exposed: TestClient) -> None:
    info = exposed.get("/api/auth/info").json()
    assert info == {"open": False, "username_hint": "admin", "mode": "local", "proxy_error": None}
    assert exposed.get("/api/status").status_code == 401
    assert exposed.get("/api/evaluations").status_code == 401
    assert (
        exposed.post("/api/login", json={"username": "admin", "password": "no"}).status_code == 401
    )
    signed_in(exposed, username="admin", password=PASSWORD)
    status = exposed.get("/api/status").json()
    assert status["user"] == "admin" and status["auth_mode"] == "password"
    assert exposed.post("/api/monitor/pause").status_code == 200
    exposed.post("/api/logout")
    exposed.cookies.clear()
    assert exposed.get("/api/status").status_code == 401


def test_web_sockets_need_a_session_when_exposed(exposed: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect) as e:
        with exposed.websocket_connect("/ws/stream", headers=ORIGIN) as ws:
            ws.receive_json()
    assert e.value.code == 4401
    signed_in(exposed, username="admin", password=PASSWORD)
    with exposed.websocket_connect("/ws/stream", headers=ORIGIN) as ws:
        assert ws.receive_json()["type"] == "hello"


def test_failed_sign_ins_are_limited(exposed: TestClient) -> None:
    for _ in range(5):
        exposed.post("/api/login", json={"username": "admin", "password": "no"})
    locked = exposed.post("/api/login", json={"username": "admin", "password": PASSWORD})
    assert locked.status_code == 429


def test_sessions() -> None:
    sessions = Sessions()
    token, csrf = sessions.issue("admin")
    assert sessions.validate(token) == "admin" and csrf
    assert sessions.validate(token[:-1] + "0") is None
    assert Sessions().validate(token) is None
    assert sessions.validate("garbage") is None


def test_resolve_auth(tmp_path: Path) -> None:
    base = tmp_path / "config.toml"
    assert resolve_auth("127.0.0.1", base, {}) == Auth()
    auth = resolve_auth("0.0.0.0", base, {})
    assert auth.needs_password and auth.username == "admin" and auth.generated
    assert auth.password_file == tmp_path / "webui-password"
    assert stat.S_IMODE(auth.password_file.stat().st_mode) == 0o600
    assert auth.password_file.read_text().strip() == auth.password
    again = resolve_auth("0.0.0.0", base, {})
    assert again.password == auth.password and not again.generated
    env = resolve_auth(
        "10.0.0.2", base, {"AIMM_WEBUI_PASSWORD": "pw", "AIMM_WEBUI_USERNAME": "bo"}
    )
    assert (env.username, env.password, env.password_file) == ("bo", "pw", None)
    with pytest.raises(ValueError, match="not supported"):
        resolve_auth("127.0.0.1", base, {"AIMM_WEBUI_AUTH": "facebook"})


def test_proxy_auth(engine: Engine) -> None:
    proxy = ProxyAuth.from_environment(
        {"AIMM_WEBUI_AUTH": "authelia", "AIMM_WEBUI_PROXY_SECRET": "s"}
    )
    assert proxy is not None and proxy.verified
    with pytest.raises(ProxyAuthError):
        proxy.verify({"Remote-User": "bo"})  # without the secret
    assert proxy.verify({"Remote-User": "bo", "X-Aimm-Proxy-Secret": "s"}).user == "bo"
    with pytest.raises(ValueError, match="AIMM_WEBUI_JWKS_URL"):
        ProxyAuth.from_environment({"AIMM_WEBUI_AUTH": "authentik"})

    auth = Auth(exposed=True, proxy=proxy)
    with TestClient(create_app(engine, auth, LogBroadcastHandler())) as client:
        assert client.get("/api/auth/info").json()["proxy_error"]
        client.headers.update({"Remote-User": "bo", "X-Aimm-Proxy-Secret": "s"})
        signed_in(client)
        assert client.get("/api/status").json()["user"] == "bo"


def test_origin_matches_host() -> None:
    assert origin_matches_host("http://localhost:8467", "localhost:8467")
    assert origin_matches_host("https://aimm.example", "aimm.example")
    assert not origin_matches_host("http://evil.example", "localhost:8467")
    assert not origin_matches_host("http://localhost:9999", "localhost:8467")
    assert not origin_matches_host(None, "localhost:8467")
