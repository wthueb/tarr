from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import uvicorn
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route

from tarr.config import Config, WebConfig, normalize_web_host
from tarr.config_file import ConfigEdit, ConfigFileError, ConfigStore
from tarr.daemon import Daemon
from tarr.status import DaemonStatus

ASSETS = Path(__file__).with_name("ui")
MAX_BODY = 1024 * 1024
HEARTBEAT_SECONDS = 15
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self'; object-src 'none'; img-src 'self' data:"
    ),
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def _authority(value: str) -> tuple[str, int | None]:
    if not value or any(char.isspace() or char in "/\\?#@%" for char in value):
        raise ValueError("invalid host")
    parsed = urlsplit(f"//{value}")
    if parsed.hostname is None:
        raise ValueError("missing host")
    host = normalize_web_host(parsed.hostname)
    port = parsed.port
    address = f"[{parsed.hostname}]" if ":" in host else parsed.hostname
    if value.lower() != (address if port is None else f"{address}:{port}"):
        raise ValueError("invalid authority")
    return host, port


def _origin_matches(origin: str, authority: tuple[str, int | None]) -> bool:
    try:
        value = urlsplit(origin)
        if value.scheme not in ("http", "https") or value.path or value.query or value.fragment:
            return False
        origin_host, origin_port = _authority(value.netloc)
        host, port = authority
        default = 443 if value.scheme == "https" else 80
        return origin_host == host and (origin_port or default) == (port or default)
    except ValueError:
        return False


async def status_events(status: DaemonStatus) -> AsyncGenerator[str]:
    sent = None
    alive_at = time.monotonic()
    while True:
        revision, snapshot = status.snapshot()
        if sent != revision:
            yield f"event: status\ndata: {snapshot}\n\n"
            sent = revision
            alive_at = time.monotonic()
        elif time.monotonic() - alive_at >= HEARTBEAT_SECONDS:
            yield "event: heartbeat\ndata: {}\n\n"
            alive_at = time.monotonic()
        await asyncio.sleep(0.25)


def create_app(
    store: ConfigStore,
    status: DaemonStatus,
    settings: WebConfig,
    *,
    wake: Callable[[], None] = lambda: None,
    lifespan=None,
) -> Starlette:
    async def dashboard(_request: Request) -> Response:
        return FileResponse(ASSETS / "dashboard.html")

    async def settings_page(_request: Request) -> Response:
        return FileResponse(ASSETS / "settings.html")

    async def static(request: Request) -> Response:
        filename = request.path_params["name"]
        if filename not in {"style.css", "dashboard.js", "settings.js", "live.js"}:
            return PlainTextResponse("Not found", status_code=404)
        return FileResponse(ASSETS / filename)

    async def schema(_request: Request) -> Response:
        return JSONResponse(Config.model_json_schema())

    async def snapshot(_request: Request) -> Response:
        return Response(status.snapshot()[1], media_type="application/json")

    async def events(_request: Request) -> Response:
        return StreamingResponse(
            status_events(status),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    async def configuration(_request: Request) -> Response:
        return JSONResponse(await run_in_threadpool(store.view))

    async def edit(request: Request) -> Response:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY:
                raise ConfigFileError("Configuration request is too large.", 413)
            body.extend(chunk)
        try:
            change = ConfigEdit.model_validate_json(body)
        except ValidationError:
            raise ConfigFileError("Invalid configuration request.", 422) from None
        save = request.method == "PUT"
        result = await run_in_threadpool(store.edit, change, save=save)
        if save:
            wake()
        return JSONResponse(result)

    async def config_error(_request: Request, error: Exception) -> Response:
        assert isinstance(error, ConfigFileError)
        return JSONResponse(
            {"message": str(error), "errors": error.errors}, status_code=error.status
        )

    allowed_hosts = frozenset(settings.allowed_hosts)

    async def browser_safety(request: Request, call_next: RequestResponseEndpoint) -> Response:
        hosts = request.headers.getlist("host")
        try:
            if len(hosts) != 1:
                raise ValueError("expected one host")
            authority = _authority(hosts[0])
        except ValueError:
            return PlainTextResponse("Invalid Host", status_code=400, headers=PAGE_HEADERS)
        if authority[0] not in allowed_hosts:
            return PlainTextResponse("Host is not allowed", status_code=400, headers=PAGE_HEADERS)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            if (
                request.headers.get("x-tarr-request") != "1"
                or request.headers.get("sec-fetch-site") not in (None, "same-origin")
                or (origin is not None and not _origin_matches(origin, authority))
            ):
                return JSONResponse({"message": "Same-origin request required."}, 403, PAGE_HEADERS)
            if (
                request.headers.get("content-type", "").split(";", 1)[0].lower()
                != "application/json"
            ):
                return JSONResponse({"message": "Expected JSON."}, 415, PAGE_HEADERS)
        response = await call_next(request)
        response.headers.update(PAGE_HEADERS)
        return response

    routes = [
        Route("/", dashboard),
        Route("/settings", settings_page),
        Route("/assets/{name}", static),
        Route("/api/status", snapshot),
        Route("/api/events", events),
        Route("/api/schema", schema),
        Route("/api/config", configuration),
        Route("/api/config", edit, methods=["PUT"]),
        Route("/api/config/validate", edit, methods=["POST"]),
    ]
    prefix = (settings.base_path or "").rstrip("/")

    async def prefix_root(request: Request) -> Response:
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"{prefix}/{query}")

    return Starlette(
        routes=[Route(prefix, prefix_root), Mount(prefix, routes=routes)] if prefix else routes,
        lifespan=lifespan,
        middleware=[Middleware(BaseHTTPMiddleware, dispatch=browser_safety)],
        exception_handlers={ConfigFileError: config_error},
    )


def serve_web(daemon: Daemon) -> None:
    settings = daemon.config.web
    assert daemon.status is not None

    @asynccontextmanager
    async def worker(_app: Starlette):
        thread = Thread(target=daemon.serve_forever, name="tarr-daemon")
        thread.start()
        try:
            yield
        finally:
            daemon.stop()
            await asyncio.to_thread(thread.join)

    app = create_app(daemon.store, daemon.status, settings, wake=daemon.wake, lifespan=worker)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            log_config=None,
            access_log=False,
            proxy_headers=False,
            ws="none",
            timeout_graceful_shutdown=3,
        )
    )
    listener = None
    try:
        addresses = socket.getaddrinfo(
            settings.listen_address, settings.port, type=socket.SOCK_STREAM
        )
        for family, _, _, _, address in addresses:
            try:
                listener = socket.create_server(address, family=family)
                break
            except OSError:
                continue
    except OSError:
        pass
    if listener is None:
        raise SystemExit(
            f"cannot bind tarr web listener at {settings.listen_address}:{settings.port}"
        )
    with listener:
        server.run(sockets=[listener])
