"""The web UI's server: a FastAPI app over a running engine.

The app runs in the engine's asyncio loop (``aimm webui`` serves it with uvicorn beside
``Engine.run``), so its handlers use the engine directly; reading the store, which can be
slow, is done in worker threads (the stores are thread-safe).

The API:

- ``/api/health``: the web UI is up (no session needed).
- ``/api/auth/info``, ``/api/login``, ``/api/logout``: signing in (see ``auth``).
- ``/api/status``: the versions, the tenants (paused, items, next timers, config errors), the
  config files, the plugins' pages and whether the configure chat is installed.
- ``/api/monitor/pause``, ``/resume``, ``/search``: of the engine, or of a tenant
  (``{"tenant": ...}``); search runs a tenant's searches (of an ``item``) now.
- ``/api/logs`` and the web socket ``/ws/stream``: recent and new log records.
- ``/api/evaluations``, ``/api/evaluations.csv``, ``/api/found.csv``: what aimm decided on the
  listings it evaluated, of a tenant or all of them, filtered and sorted.
- ``/api/config/files``, ``/api/config/file/{id}`` (GET, PUT), ``/api/config/validate``: the
  config files, and ``/api/forms``: the plugins' form schemas of their sections.
- the web socket ``/ws/configure?file=<id>``: the configure chat on a file (``chat``).
- ``/pages/<path>``, ``/vnc`` and ``/ws/vnc``: the plugins' pages (``pages``).
- ``/mcp``: aimm-mcp's MCP server, when it is given (``mcp``), behind its own bearer token
  (see ``mcp_server``); its session manager runs in the app's lifespan.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List

from aimm_core import __version__ as aimm_version
from aimm_core.cli import versions
from aimm_core.engine import Engine, FileSource
from aimm_core.plugins import registries
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocketDisconnect

from . import __version__
from . import evaluations as evals
from .auth import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    SESSION_TTL,
    Auth,
    RateLimiter,
    Sessions,
    origin_matches_host,
)
from .chat import configure_module, run_chat
from .configs import (
    BASE,
    LAYER,
    ConfigFiles,
    sections,
)
from .logs import LogBroadcastHandler, plain
from .pages import (
    VncSettings,
    bridge_vnc,
    page_url,
    placeholder,
    vnc_subprotocol,
    web_pages,
)
from .plugins import PluginManager
from .proxy_auth import AUTH_PROXY, ProxyAuthError

mimetypes.add_type("application/wasm", ".wasm")

STATIC_DIR = Path(__file__).parent / "static"
# the option naming a section's provider, by kind of section (see plugins.Registry)
FORM_KINDS = ("marketplace", "ai", "notification", "email")


class Login(BaseModel):
    username: str = ""
    password: str = ""


class Target(BaseModel):
    """What a monitor action applies to: the engine (no tenant), or a tenant (and an item)."""

    tenant: str | None = None
    item: str | None = None


class PluginRequest(BaseModel):
    """A package to install (by name, or from a URL) or to uninstall (by name)."""

    name: str | None = None
    url: str | None = None


class FileContent(BaseModel):
    content: str
    file: str | None = None  # for validate: the file the content is for (default: the first)
    base_mtime: float | None = None


def _set_session_cookies(response: Response, token: str, csrf: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="strict"
    )
    # read by the page, to send it back in the CSRF header
    response.set_cookie(CSRF_COOKIE, csrf, max_age=SESSION_TTL, httponly=False, samesite="strict")


def forms() -> Dict[str, Any]:
    """The form schemas plugins give for their sections (``form_schema``, ``item_form_schema``).

    Keyed ``<kind>.<provider>`` (and ``item.<market_type>``), with the option that names a
    section's provider in each kind.
    """
    found: Dict[str, Any] = {}
    type_keys: Dict[str, str] = {}
    for kind, registry in registries().items():
        if kind not in FORM_KINDS:
            continue
        type_keys[kind] = registry.type_key
        for name, cls in registry.items():
            schema = getattr(cls, "form_schema", lambda: None)()
            if schema:
                found[f"{kind}.{name}"] = schema
            item_schema = getattr(cls, "item_form_schema", lambda: None)()
            if item_schema:
                found[f"item.{name}"] = item_schema
    return {"forms": found, "type_keys": type_keys}


def placeholder_page(page: Any, session: Any) -> Callable[..., Awaitable[HTMLResponse]]:
    """The handler of a page that the web UI serves itself."""

    async def show_page(_: str = session) -> HTMLResponse:
        return HTMLResponse(placeholder(page))

    return show_page


def create_app(
    engine: Engine,
    auth: Auth | None = None,
    log_handler: LogBroadcastHandler | None = None,
    *,
    urls: List[str] | None = None,
    vnc: VncSettings | None = None,
    plugins: PluginManager | None = None,
    mcp: Any = None,
) -> FastAPI:
    """The web UI of an engine (whose source must be a ``FileSource`` to edit its files).

    ``mcp`` is aimm-mcp's ``Mount`` (``mcp_server.mcp_mount``), served at ``/mcp``.
    """
    auth = auth or Auth()
    log_handler = log_handler or LogBroadcastHandler()
    logger = engine.logger
    files = ConfigFiles(engine.source, logger) if isinstance(engine.source, FileSource) else None
    pages = web_pages()
    plugin_manager = plugins or PluginManager(logger)
    app = FastAPI(
        title="AI Marketplace Monitor",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=mcp.lifespan if mcp is not None else None,
    )
    if mcp is not None:
        # aimm-mcp's own route, outside the web UI's sign-in (it checks its bearer token)
        app.router.routes.append(mcp.route)
    sessions = Sessions()
    rate_limiter = RateLimiter()

    # --- who is asking ------------------------------------------------------------------------

    def proxy_user(headers: Any) -> str | None:
        """The user the reverse proxy signed in; None when no proxy signs users in."""
        return auth.proxy.verify(headers).user if auth.proxy is not None else None

    def require_session(request: Request) -> str:
        if not auth.exposed:
            return "anonymous"
        try:
            # every request: ending the proxy's session ends access to aimm
            user = proxy_user(request.headers)
        except ProxyAuthError as e:
            raise HTTPException(status_code=401, detail=str(e)) from e
        token = request.cookies.get(SESSION_COOKIE)
        username = sessions.validate(token) if token else None
        if username is None:
            raise HTTPException(status_code=401, detail="Not signed in")
        return user or username

    def require_csrf(request: Request) -> None:
        """A request that changes something must come from the web UI's page, even on loopback."""
        header = request.headers.get(CSRF_HEADER)
        cookie = request.cookies.get(CSRF_COOKIE)
        if not header or not cookie or not secrets.compare_digest(header, cookie):
            raise HTTPException(status_code=403, detail="CSRF token mismatch")

    def websocket_refusal(websocket: WebSocket) -> int | None:
        """The code to close a web socket with, if it may not connect."""
        if not origin_matches_host(websocket.headers.get("origin"), websocket.headers.get("host")):
            return 4403
        if not auth.exposed:
            return None
        try:
            proxy_user(websocket.headers)
        except ProxyAuthError:
            return 4401
        token = websocket.cookies.get(SESSION_COOKIE)
        return None if token and sessions.validate(token) is not None else 4401

    async def accept(websocket: WebSocket, subprotocol: str | None = None) -> bool:
        code = await run_in_threadpool(websocket_refusal, websocket)
        if code is not None:
            await websocket.close(code=code)
            return False
        await websocket.accept(subprotocol=subprotocol)
        return True

    session = Depends(require_session)
    csrf = Depends(require_csrf)

    # --- signing in ---------------------------------------------------------------------------

    @app.get("/api/health")
    async def health() -> Dict[str, Any]:
        return {"ok": True}

    @app.get("/api/auth/info")
    async def auth_info(request: Request) -> Dict[str, Any]:
        proxy_error = None
        try:
            proxy_user(request.headers)
        except ProxyAuthError as e:
            proxy_error = str(e)
        return {
            "open": not auth.needs_password,
            "username_hint": auth.username,
            "mode": auth.proxy.mode if auth.proxy else "local",
            "proxy_error": proxy_error,
        }

    @app.post("/api/login")
    async def login(
        request: Request, response: Response, body: Login | None = None
    ) -> Dict[str, Any]:
        body = body or Login()
        if not auth.needs_password:
            try:
                username = proxy_user(request.headers) or "anonymous"
            except ProxyAuthError as e:
                raise HTTPException(status_code=401, detail=str(e)) from e
        else:
            client = request.client.host if request.client else "unknown"
            if rate_limiter.is_locked(client):
                raise HTTPException(status_code=429, detail="Too many failed attempts")
            if not auth.check_password(body.username, body.password):
                rate_limiter.record_failure(client)
                raise HTTPException(status_code=401, detail="Invalid credentials")
            rate_limiter.reset(client)
            username = body.username
        token, csrf_token = sessions.issue(username)
        _set_session_cookies(response, token, csrf_token)
        return {"username": username, "csrf": csrf_token}

    @app.post("/api/logout")
    async def logout(response: Response) -> Dict[str, Any]:
        response.delete_cookie(SESSION_COOKIE)
        response.delete_cookie(CSRF_COOKIE)
        return {"ok": True}

    # --- the engine ---------------------------------------------------------------------------

    def tenant_names() -> List[str]:
        names = dict.fromkeys(engine.tenants)
        names.update(dict.fromkeys(n for n in engine.errors if n != "base"))
        if files is not None:
            names.update(dict.fromkeys(f.tenant for f in files.files() if f.tenant))
        return list(names)

    def check_tenant(name: str | None) -> str | None:
        if name is not None and name not in engine.tenants:
            raise HTTPException(status_code=404, detail=f"There is no running tenant {name}.")
        return name

    def tenant_status(name: str) -> Dict[str, Any]:
        tenant = engine.tenants.get(name)
        error = engine.errors.get(name)
        config_file = files.file_of(name) if files is not None else None
        status: Dict[str, Any] = {
            "name": name,
            "file": config_file.id if config_file else None,
            "running": tenant is not None,
            "paused": tenant is not None and tenant.control.is_paused(),
            "error": plain(error[1]) if error else None,
            "items": [],
            "marketplaces": [],
            "timers": [],
        }
        if tenant is None:
            return status
        timers = []
        for timer in engine.schedule.timers(name):
            due = engine.schedule.due_time(timer.key)
            timers.append(
                {"name": timer.name, "kind": timer.kind, "due": due, "held": due is None}
            )
        timers.sort(key=lambda t: (t["due"] is None, t["due"] or 0))
        status.update(
            items=list(tenant.config.item_targets),
            marketplaces=list(tenant.marketplaces),
            user=tenant.user is not None,
            timers=timers,
        )
        return status

    def monitor_status() -> Dict[str, Any]:
        base_error = engine.errors.get("base")
        return {
            "paused": engine.control.is_paused(),
            "error": plain(base_error[1]) if base_error else None,
            "tenants": [tenant_status(name) for name in tenant_names()],
        }

    @app.get("/api/status")
    async def status(user: str = session) -> Dict[str, Any]:
        return {
            "version": aimm_version,
            "webui_version": __version__,
            "versions": [{"name": n, "version": v} for n, v in versions()],
            "urls": urls or [],
            "auth_mode": (
                "open" if not auth.exposed else auth.proxy.mode if auth.proxy else "password"
            ),
            "open": not auth.needs_password,
            "user": (
                None
                if not auth.exposed or (auth.proxy is not None and auth.proxy.mode == AUTH_PROXY)
                else user
            ),
            "monitor": monitor_status(),
            "config_files": [f.info() for f in files.files()] if files is not None else [],
            "pages": [
                {"path": p.path, "title": getattr(p, "title", p.path), "url": page_url(p, vnc)}
                for p in pages
            ],
            "configure": configure_module() is not None,
            # where the MCP server is and how to connect (the token's file, never the token)
            "mcp": mcp.info((urls or [""])[0]) if mcp is not None else None,
        }

    @app.post("/api/monitor/pause")
    async def pause(
        target: Target | None = None, _: str = session, __: None = csrf
    ) -> Dict[str, Any]:
        name = check_tenant((target or Target()).tenant)
        engine.pause(name)
        logger.info(f"[Pause] {'Everything' if name is None else name} paused from the web UI.")
        return {"ok": True, **monitor_status()}

    @app.post("/api/monitor/resume")
    async def resume(
        target: Target | None = None, _: str = session, __: None = csrf
    ) -> Dict[str, Any]:
        name = check_tenant((target or Target()).tenant)
        engine.resume(name)
        logger.info(f"[Pause] {'Everything' if name is None else name} resumed from the web UI.")
        return {"ok": True, **monitor_status()}

    @app.post("/api/monitor/search")
    async def search_now(
        target: Target | None = None, _: str = session, __: None = csrf
    ) -> Dict[str, Any]:
        target = target or Target()
        names = [check_tenant(target.tenant)] if target.tenant else list(engine.tenants)
        fired = [t for name in names for t in engine.search_now(str(name), target.item)]
        return {"ok": True, "searches": fired}

    # --- the log ------------------------------------------------------------------------------

    @app.get("/api/logs")
    async def get_logs(
        limit: int = 500, level: str = "DEBUG", tenant: str | None = None, _: str = session
    ) -> Dict[str, Any]:
        min_level = logging.getLevelName(level.upper())
        return {
            "records": log_handler.snapshot(
                limit=limit,
                min_level=min_level if isinstance(min_level, int) else 0,
                tenant=tenant or None,
            ),
            "capacity": log_handler.capacity,
        }

    @app.websocket("/ws/stream")
    async def ws_stream(websocket: WebSocket) -> None:
        if not await accept(websocket):
            return
        queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=1000)
        log_handler.subscribe(queue)
        try:
            await websocket.send_json({"type": "hello", "time": time.time()})
            while True:
                await websocket.send_json({"type": "log", "record": await queue.get()})
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            log_handler.unsubscribe(queue)

    # --- evaluations --------------------------------------------------------------------------

    def matching(
        tenant: str | None,
        item: str | None,
        stage: str | None,
        since: float | None,
        min_rating: int | None,
        q: str | None,
        sort: str,
        order: str,
    ) -> List[Dict[str, Any]]:
        if stage and stage not in evals.STAGES:
            raise HTTPException(400, f"stage must be one of {', '.join(evals.STAGES)}")
        if sort not in evals.SORT_KEYS:
            raise HTTPException(400, f"sort must be one of {', '.join(evals.SORT_KEYS)}")
        if order not in ("desc", "asc"):
            raise HTTPException(400, "order must be desc or asc")
        names = [check_tenant(tenant)] if tenant else list(engine.tenants)
        return evals.select(
            evals.records(engine, [str(n) for n in names]),
            since=since,
            item=item or None,
            stage=stage or None,
            min_rating=min_rating,
            text=q,
            sort=sort,
            descending=order == "desc",
        )

    def csv_response(found: List[Dict[str, Any]], name: str) -> StreamingResponse:
        filename = f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        return StreamingResponse(
            evals.iter_csv(found),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # sync handlers: FastAPI runs them in worker threads, off the engine's loop
    @app.get("/api/evaluations")
    def get_evaluations(
        tenant: str | None = None,
        item: str | None = None,
        stage: str | None = None,
        since: float | None = None,
        min_rating: int | None = None,
        q: str | None = None,
        sort: str = "time",
        order: str = "desc",
        limit: int = 500,
        _: str = session,
    ) -> Dict[str, Any]:
        found = matching(tenant, item, stage, since, min_rating, q, sort, order)
        limit = max(1, min(limit, evals.MAX_LIMIT))
        return {
            "records": found[:limit],
            "total": len(found),
            "items": sorted({r["item"] for r in found}),
        }

    @app.get("/api/evaluations.csv")
    def evaluations_csv(
        tenant: str | None = None,
        item: str | None = None,
        stage: str | None = None,
        since: float | None = None,
        min_rating: int | None = None,
        q: str | None = None,
        sort: str = "time",
        order: str = "desc",
        _: str = session,
    ) -> StreamingResponse:
        found = matching(tenant, item, stage, since, min_rating, q, sort, order)
        return csv_response(found, "evaluations")

    @app.get("/api/found.csv")
    def found_csv(tenant: str | None = None, _: str = session) -> StreamingResponse:
        """The listings aimm notified the users of."""
        found = matching(tenant, None, evals.NOTIFIED, None, None, None, "time", "desc")
        return csv_response(found, "found-items")

    # --- config files -------------------------------------------------------------------------

    def need_files() -> ConfigFiles:
        if files is None:
            raise HTTPException(status_code=404, detail="This engine's config is not in files.")
        return files

    async def reload_config() -> None:
        """Have the engine read the files now, rather than at its next poll."""
        try:
            engine.sync()
        except Exception as e:
            logger.error(f"[Config] {e}")

    @app.get("/api/config/files")
    async def list_config_files(_: str = session) -> Dict[str, Any]:
        return {"files": [f.info() for f in need_files().files()]}

    @app.get("/api/config/file/{file_id}")
    async def get_config_file(file_id: str, _: str = session) -> Dict[str, Any]:
        try:
            content, mtime = need_files().read(file_id)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e)) from None
        return {
            "content": content,
            "mtime": mtime,
            "has_masked_secrets": "<REDACTED>" in content,
            "mask_token": "<REDACTED>",
            "sections": sections(content),
        }

    @app.put("/api/config/file/{file_id}", response_model=None)
    async def put_config_file(
        file_id: str, body: FileContent, _: str = session, __: None = csrf
    ) -> Dict[str, Any] | JSONResponse:
        try:
            mtime, error = need_files().write(file_id, body.content, body.base_mtime)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e)) from None
        if error is not None:
            code = 409 if error.startswith("conflict") else 400
            if need_files().get(file_id).read_only:
                code = 403
            return JSONResponse(
                status_code=code, content={"ok": False, "error": error, "mtime": mtime}
            )
        logger.info(f"[Config] {need_files().get(file_id).path} saved from the web UI.")
        await reload_config()
        return {"ok": True, "mtime": mtime, "monitor": monitor_status()}

    @app.post("/api/config/validate")
    async def validate_config(
        body: FileContent, _: str = session, __: None = csrf
    ) -> Dict[str, Any]:
        found = need_files()
        file_id = body.file or BASE
        try:
            error = found.validate(file_id, body.content)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e)) from None
        return {"valid": error is None, "error": error}

    @app.get("/api/forms")
    async def get_forms(_: str = session) -> Dict[str, Any]:
        return forms()

    # --- Settings > Plugins -------------------------------------------------------------------

    @app.get("/api/plugins")
    async def list_plugins(_: str = session) -> Dict[str, Any]:
        # PyPI is asked (at most once an hour per package): not on the event loop
        return await run_in_threadpool(plugin_manager.listing)

    @app.post("/api/plugins/install")
    async def install_plugin(
        body: PluginRequest, user: str = session, __: None = csrf
    ) -> Dict[str, Any]:
        try:
            target = plugin_manager.install(name=body.name, url=body.url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        logger.info(f"[Plugins] {user} is installing {target} from the web UI.")
        return {"ok": True, "target": target}

    @app.post("/api/plugins/uninstall")
    async def uninstall_plugin(
        body: PluginRequest, user: str = session, __: None = csrf
    ) -> Dict[str, Any]:
        try:
            target = plugin_manager.uninstall(body.name or "")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        logger.info(f"[Plugins] {user} is uninstalling {target} from the web UI.")
        return {"ok": True, "target": target}

    @app.websocket("/ws/configure")
    async def ws_configure(websocket: WebSocket, file: str = BASE) -> None:
        if not await accept(websocket):
            return
        try:
            target = need_files().get(file)
        except (KeyError, HTTPException) as e:
            await websocket.send_json({"type": "message", "kind": "error", "text": str(e)})
            await websocket.send_json({"type": "done", "exit_code": 1})
            await websocket.close()
            return
        if target.read_only:
            text = f"{target.path.name} is read-only: choose another file to change."
            await websocket.send_json({"type": "message", "kind": "error", "text": text})
            await websocket.send_json({"type": "done", "exit_code": 1})
            await websocket.close()
            return
        base = None if target.id == BASE else need_files().base
        layer = target.id == LAYER
        await run_chat(websocket, target.path, base, logger, saved=reload_config, layer=layer)
        with contextlib.suppress(RuntimeError):
            await websocket.close()

    # --- the plugins' pages -------------------------------------------------------------------

    for page in pages:
        path = str(page.path).strip("/")
        router = getattr(page, "router", None)
        if router is not None:
            app.include_router(router, prefix=f"/pages/{path}", dependencies=[session])
            continue

        app.add_api_route(f"/pages/{path}", placeholder_page(page, session), methods=["GET"])

    if vnc is not None:
        app.mount("/vnc", StaticFiles(directory=str(vnc.novnc_dir), html=True), name="vnc")

        @app.websocket("/ws/vnc")
        async def ws_vnc(websocket: WebSocket) -> None:
            protocol = vnc_subprotocol(websocket.headers.get("sec-websocket-protocol"))
            if await accept(websocket, protocol):
                await bridge_vnc(websocket, vnc)

    # --- the page -----------------------------------------------------------------------------

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return app
