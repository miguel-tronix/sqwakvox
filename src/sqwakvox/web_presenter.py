"""Web presenter — a browser view of the same session the TUI drives.

Serves a single-page app from :mod:`sqwakvox.web_ui` and exposes the Sqwakvox
presenter to the browser **through MCP**: every action the UI performs is a
``sqwakvox_presenter_*`` tool call against the in-process FastMCP server
(:mod:`sqwakvox.mcp_presenter`), so the web UI holds no private code path —
anything the TUI can do the browser can do, and any MCP client can drive the
same session.

Endpoints
---------
``GET  /``                the single-page app
``GET  /healthz``         liveness probe
``GET  /api/tools``       tool catalog + JSON Schemas (drives the generic forms)
``POST /api/call``        ``{"tool": ..., "arguments": {...}}`` → tool result
``GET  /api/events``      Server-Sent Events stream of session events

Security
--------
Binds to 127.0.0.1 by default, and rejects non-local ``Host`` headers so a
DNS-rebinding attack cannot reach it.  When ``SQWAKVOX_WEB_TOKEN`` is set (or
a non-loopback address is requested, in which case one is generated), every
``/api/*`` route requires ``Authorization: Bearer <token>``; the browser is
prompted once and keeps it in ``sessionStorage``.

Launch with::

    python -m sqwakvox.web_presenter                  # http://127.0.0.1:8760
    SQWAKVOX_WEB_TOKEN=secret python -m sqwakvox.web_presenter --port 9000
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import hmac
import json
import logging
import os
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from sqwakvox.doc_session import DocSession, SessionEvent, get_session
from sqwakvox.web_markdown import render_markdown_html

logger = logging.getLogger(__name__)

#: Directory holding the single-page app.
WEB_DIR = Path(__file__).parent / "web_ui"

#: Seconds between SSE keep-alive comments when the session is idle.
SSE_KEEPALIVE = 15.0

#: Hosts accepted when ``--allow-remote`` is not set (DNS-rebinding guard).
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]", "::1", "testserver"})


class WebPresenter:
    """Owns the session, the MCP bridge, and the Starlette application."""

    def __init__(
        self,
        session: DocSession | None = None,
        *,
        token: str | None = None,
        allow_remote: bool = False,
        static_dir: Path | None = None,
    ) -> None:
        self.session = session if session is not None else get_session()
        self.token = (
            token if token is not None else os.environ.get("SQWAKVOX_WEB_TOKEN", "").strip()
        )
        self.allow_remote = allow_remote
        self.static_dir = static_dir or WEB_DIR
        self.app = self._build_app()

    # ------------------------------------------------------------------ #
    # Auth
    # ------------------------------------------------------------------ #
    def authorized(self, request: Request) -> bool:
        """True when *request* may use the API (no configured token = local dev)."""
        if not self.token:
            return True
        header = request.headers.get("authorization", "")
        supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not supplied:
            supplied = request.query_params.get("token", "")
        return bool(supplied) and hmac.compare_digest(supplied, self.token)

    def _forbidden(self) -> JSONResponse:
        return JSONResponse(
            {"ok": False, "error": "Unauthorized: send 'Authorization: Bearer <token>'."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    # ------------------------------------------------------------------ #
    # MCP bridge
    # ------------------------------------------------------------------ #
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Invoke an MCP tool in-process and return a JSON-safe result.

        Uses the in-process FastMCP client, so the web UI exercises exactly the
        code path an external MCP client would.
        """
        from fastmcp import Client

        from sqwakvox.mcp_presenter import mcp

        try:
            async with Client(mcp) as client:
                result = await client.call_tool(name, arguments or {})
        except Exception as exc:
            logger.error("MCP tool %s failed: %s", name, exc, exc_info=True)
            return {"ok": False, "tool": name, "error": str(exc)}
        return {
            "ok": True,
            "tool": name,
            "data": _structured(result),
            "text": _text_of(result),
        }

    async def list_tools(self) -> list[dict[str, Any]]:
        """Tool catalog with JSON Schemas, used to build the generic forms."""
        from fastmcp import Client

        from sqwakvox.mcp_presenter import mcp

        try:
            async with Client(mcp) as client:
                tools = await client.list_tools()
        except Exception as exc:
            logger.error("Listing MCP tools failed: %s", exc, exc_info=True)
            return []
        return [
            {
                "name": t.name,
                "description": t.description or "",
                "input_schema": t.inputSchema,
                "annotations": _dump(getattr(t, "annotations", None)),
            }
            for t in tools
        ]

    # ------------------------------------------------------------------ #
    # Routes
    # ------------------------------------------------------------------ #
    def _build_app(self) -> Starlette:
        index = self.static_dir / "index.html"

        async def home(_request: Request) -> Response:
            return FileResponse(index)

        async def healthz(_request: Request) -> Response:
            return JSONResponse(
                {
                    "ok": True,
                    "documents": len(self.session.documents()),
                    "active": self.session.active_document_name(),
                    "auth_required": bool(self.token),
                }
            )

        def _protected(
            handler: Callable[[Request], Awaitable[Response]],
        ) -> Callable[[Request], Awaitable[Response]]:
            async def _wrapped(request: Request) -> Response:
                if not self.authorized(request):
                    return self._forbidden()
                return await handler(request)

            return _wrapped

        async def api_tools(_request: Request) -> Response:
            # Anyio threads for the MCP client and its polling, so a long
            # tool call never stalls the SSE stream on the same worker.
            tools = await _offload(self.list_tools())
            return JSONResponse({"ok": True, "tools": tools, "session": self.session.snapshot()})

        async def api_call(request: Request) -> Response:
            try:
                body = await request.json()
            except Exception:
                return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
            name = str(body.get("tool") or "")
            arguments = body.get("arguments") or {}
            if not name:
                return JSONResponse({"ok": False, "error": "Missing 'tool'."}, status_code=400)
            if not isinstance(arguments, dict):
                return JSONResponse(
                    {"ok": False, "error": "'arguments' must be an object."}, status_code=400
                )
            result = await _offload(self.call_tool(name, arguments))
            return JSONResponse(result)

        async def api_upload(request: Request) -> Response:
            try:
                form = await request.form()
            except Exception as exc:
                return JSONResponse(
                    {"ok": False, "error": f"Invalid form data: {exc}"}, status_code=400
                )
            upload = form.get("file")
            if not isinstance(upload, UploadFile) or not upload.filename:
                return JSONResponse({"ok": False, "error": "No file uploaded."}, status_code=400)
            filename = Path(upload.filename).name
            if not filename:
                return JSONResponse({"ok": False, "error": "Invalid filename."}, status_code=400)
            from sqwakvox import storage
            from sqwakvox.formats import MAX_UPLOAD_BYTES, MAX_UPLOAD_MB, SUPPORTED_EXTENSIONS

            suffix = Path(filename).suffix.lower()
            if suffix not in SUPPORTED_EXTENSIONS:
                supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
                return JSONResponse(
                    {
                        "ok": False,
                        "error": (
                            f"Unsupported file type '{suffix or filename}'. "
                            f"Supported types: {supported}."
                        ),
                    },
                    status_code=400,
                )
            uploads_dir = storage.uploads_dir()
            uploads_dir.mkdir(parents=True, exist_ok=True)
            target = uploads_dir / filename
            written = 0
            try:
                with target.open("wb") as fh:
                    while chunk := await upload.read(1024 * 1024):
                        written += len(chunk)
                        if written > MAX_UPLOAD_BYTES:
                            break
                        fh.write(chunk)
            except Exception as exc:
                logger.error("Failed to write uploaded file %s: %s", target, exc, exc_info=True)
                return JSONResponse(
                    {"ok": False, "error": f"Failed to save file: {exc}"}, status_code=500
                )
            if written > MAX_UPLOAD_BYTES:
                # Streamed, so the oversized file is never fully on disk.
                target.unlink(missing_ok=True)
                return JSONResponse(
                    {"ok": False, "error": f"File exceeds the {MAX_UPLOAD_MB} MB upload limit."},
                    status_code=413,
                )
            return JSONResponse({"ok": True, "path": str(target.resolve()), "file_name": filename})

        async def api_events(request: Request) -> Response:
            since_seq = _as_int(request.query_params.get("since_seq"), 0)
            return StreamingResponse(
                self._event_stream(since_seq),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache, no-transform",
                    "X-Accel-Buffering": "no",
                },
            )

        templates_dir = self.static_dir / "templates"
        templates = (
            Jinja2Templates(directory=str(templates_dir)) if templates_dir.is_dir() else None
        )

        async def _render_doc_list_partial(request: Request, template_name: str) -> Response:
            if templates is None:
                return Response(status_code=404)
            snap = self.session.snapshot()
            return templates.TemplateResponse(
                request,
                template_name,
                {
                    "documents": snap["documents"],
                    "active": self.session.active_document_name(),
                },
            )

        async def partial_documents(request: Request) -> Response:
            return await _render_doc_list_partial(request, "documents.html")

        async def partial_tabs(request: Request) -> Response:
            return await _render_doc_list_partial(request, "tabs.html")

        async def partial_pager(request: Request) -> Response:
            if templates is None:
                return Response(status_code=404)
            headers: dict[str, str] = {}
            if request.method == "POST":
                form = await request.form()
                source = str(form.get("source") or "")
                action = str(form.get("action") or "")
                if source and action == "seek":
                    page = _as_int(str(form.get("page") or "1"), 1)
                    await _offload(
                        self.call_tool(
                            "sqwakvox_presenter_seek_page",
                            {"source": source, "page": page},
                        )
                    )
                    headers["HX-Trigger"] = "sqwakvox:doc-updated"
                elif source and action in ("up", "down"):
                    await _offload(
                        self.call_tool(
                            "sqwakvox_presenter_load_more",
                            {"source": source, "direction": action},
                        )
                    )
                    headers["HX-Trigger"] = "sqwakvox:doc-updated"
            page_range = None
            doc_source = ""
            if self.session.active_source():
                detail = self.session.document_detail(include_text=False)
                doc_source = str(detail.get("source") or "")
                page_range = detail.get("page_range") or (
                    detail.get("metadata", {}).get("page_range")
                    if isinstance(detail.get("metadata"), dict)
                    else None
                )
            return templates.TemplateResponse(
                request,
                "pager.html",
                {"page_range": page_range, "source": doc_source},
                headers=headers,
            )

        async def partial_theme(request: Request) -> Response:
            form = await request.form()
            theme = str(form.get("theme") or "sqwakoxui")
            if theme not in {"sqwakoxui", "sqwakoxui-light", "default"}:
                theme = "sqwakoxui"
            resp = Response(status_code=204, headers={"HX-Trigger": "sqwakvox:theme-updated"})
            resp.set_cookie("sqwakvox_theme", theme, max_age=60 * 60 * 24 * 365, samesite="lax")
            return resp

        async def partial_render_markdown(request: Request) -> Response:
            form = await request.form()
            text = str(form.get("text") or "")
            return HTMLResponse(render_markdown_html(text))

        routes: list[BaseRoute] = [
            Route("/", home),
            Route("/healthz", healthz),
            Route("/api/health", healthz),
            Route("/api/tools", _protected(api_tools)),
            Route("/api/call", _protected(api_call), methods=["POST"]),
            Route("/api/upload", _protected(api_upload), methods=["POST"]),
            Route("/api/events", _protected(api_events)),
            Route("/partials/documents", _protected(partial_documents), methods=["GET"]),
            Route("/partials/tabs", _protected(partial_tabs), methods=["GET"]),
            Route("/partials/pager", _protected(partial_pager), methods=["GET", "POST"]),
            Route("/partials/theme", _protected(partial_theme), methods=["POST"]),
            Route(
                "/partials/render-markdown",
                _protected(partial_render_markdown),
                methods=["POST"],
            ),
        ]
        if self.static_dir.is_dir():
            routes.append(
                Mount("/static", StaticFiles(directory=str(self.static_dir)), name="static")
            )

        @contextlib.asynccontextmanager
        async def lifespan(_app: Starlette) -> Any:
            yield
            # Clear the Redis session registry so external MCP clients do not
            # keep pointing at a session this view has stopped driving.
            with contextlib.suppress(Exception):
                self.session.publish_session_clear()
            with contextlib.suppress(Exception):
                self.session.close()
            # Snapshot local SQLite MCP database if durable state dir is mounted.
            with contextlib.suppress(Exception):
                from sqwakvox import storage

                snap_dir = storage.state_snapshot_dir()
                mcp_db = Path("sqwakvox_mcp.db")
                if snap_dir is not None and mcp_db.is_file():
                    storage.snapshot_sqlite(mcp_db, snap_dir / "sqwakvox_mcp.db")
            # Flush buffered spans on ASGI shutdown (e.g. Cloud Run SIGTERM)
            # without permanently tearing down the global provider during tests.
            with contextlib.suppress(Exception):
                from sqwakvox.telemetry import flush_telemetry

                flush_telemetry()

        middleware: list[Middleware] = []
        if not self.allow_remote:
            middleware.append(Middleware(BaseHTTPMiddleware, dispatch=self._host_guard))
        return Starlette(routes=routes, middleware=middleware, lifespan=lifespan)

    async def _host_guard(self, request: Request, call_next: Any) -> Any:
        """Reject non-local ``Host`` headers (DNS-rebinding protection)."""
        raw_host = request.headers.get("host", "").strip()
        if raw_host.startswith("["):
            end = raw_host.find("]")
            host = raw_host[: end + 1] if end != -1 else raw_host
        else:
            host = raw_host.split(":")[0].strip()
        if not host or host not in LOCAL_HOSTS:
            return JSONResponse(
                {"ok": False, "error": "Host not allowed (use localhost, or --allow-remote)."},
                status_code=403,
            )
        return await call_next(request)

    # ------------------------------------------------------------------ #
    # SSE
    # ------------------------------------------------------------------ #
    async def _event_stream(self, since_seq: int) -> Any:
        """Yield session events as SSE, replaying anything missed first."""
        loop = asyncio.get_running_loop()
        pending: asyncio.Queue[SessionEvent] = asyncio.Queue(maxsize=2048)

        def _sink(event: SessionEvent) -> None:
            # The sink fires on the session's own loop thread.
            loop.call_soon_threadsafe(pending.put_nowait, event)

        # Replay the buffered tail so a late-connecting browser is not blind.
        backlog = self.session.events_since(since_seq)
        unsubscribe = self.session.subscribe(_sink)
        try:
            yield _sse("hello", {"session": self.session.snapshot(), "backlog": len(backlog)})
            for event in backlog:
                yield _sse(event.kind, event.as_dict())
            while True:
                try:
                    event = await asyncio.wait_for(pending.get(), timeout=SSE_KEEPALIVE)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield _sse(event.kind, event.as_dict())
        finally:
            unsubscribe()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


async def _offload(coro: Any) -> Any:
    """Await *coro* on a worker thread, keeping the event loop free.

    Tool listing and long tool calls would otherwise block the SSE stream when
    they land on the same single-threaded worker.
    """
    import anyio

    return await anyio.to_thread.run_sync(functools.partial(asyncio.run, coro))


def _dump(value: Any) -> Any:
    """Best-effort JSON conversion of pydantic models / enums."""
    if value is None or isinstance(value, str | int | float | bool):
        return value
    for attr in ("model_dump", "dict"):
        fn = getattr(value, attr, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                return fn()
    with contextlib.suppress(Exception):
        return json.loads(json.dumps(value, default=str))
    return str(value)


def _text_of(result: Any) -> str:
    """Concatenate an MCP tool result's text content."""
    return "\n".join(
        text
        for item in (getattr(result, "content", None) or [])
        if (text := getattr(item, "text", None))
    )


def _structured(result: Any) -> Any:
    """Structured payload of an MCP tool result.

    The presenter tools answer with JSON *text* (so MCP clients and models both
    get something readable), so the text content is parsed first and the
    structured channel is only a fallback.
    """
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    for attr in ("structured_content", "data"):
        value = getattr(result, attr, None)
        if value not in (None, {}, ""):
            return value
    return {"result": _text_of(result)}


def _as_int(value: str | None, default: int) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# Entry-point
# --------------------------------------------------------------------------- #


def main() -> None:
    """Run the web presenter with uvicorn."""
    import uvicorn

    parser = argparse.ArgumentParser(description="Sqwakvox web presenter")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8760, help="Bind port (default: 8760)")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow non-local Host headers (behind a reverse proxy)",
    )
    parser.add_argument(
        "--no-token",
        action="store_true",
        help="Ignore SQWAKVOX_WEB_TOKEN and serve the API unauthenticated",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    import atexit

    from sqwakvox.telemetry import setup_telemetry, shutdown_telemetry

    tm = setup_telemetry(role="web")
    atexit.register(shutdown_telemetry)
    logger.info("Sqwakvox web telemetry initialized (exporter=%s)", tm.exporter_name)

    token = "" if args.no_token else os.environ.get("SQWAKVOX_WEB_TOKEN", "").strip()
    if not token and not args.no_token and args.host not in ("127.0.0.1", "localhost"):
        # Bind a strong token rather than exposing an open API on 0.0.0.0.
        token = secrets.token_urlsafe(32)
        logger.warning("SQWAKVOX_WEB_TOKEN is unset; generated API token: %s", token)

    presenter = WebPresenter(token=token, allow_remote=args.allow_remote)
    logger.info("Sqwakvox web presenter listening on http://%s:%d", args.host, args.port)
    try:
        uvicorn.run(presenter.app, host=args.host, port=args.port, log_level="info")
    finally:
        shutdown_telemetry()


if __name__ == "__main__":
    main()
