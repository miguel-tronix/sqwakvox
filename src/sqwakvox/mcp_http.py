"""Shared HTTP transport guard for Sqwakvox sibling MCP servers.

The calc / skills / retrieval servers default to stdio. Running them over
SSE or streamable-HTTP requires an explicit opt-in:

* ``SQWAKVOX_MCP_ALLOW_HTTP=1`` — acknowledges that the server will listen
  on a network socket.
* ``SQWAKVOX_MCP_HTTP_TOKEN`` (non-empty) — shared bearer token; every
  request must send ``Authorization: Bearer <token>``.

Without both, ``--transport sse|http`` exits with a clear error instead of
binding an unauthenticated port.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Callable
from typing import Any

from fastmcp.server.auth import AccessToken, TokenVerifier

logger = logging.getLogger(__name__)

ENV_ALLOW = "SQWAKVOX_MCP_ALLOW_HTTP"
ENV_TOKEN = "SQWAKVOX_MCP_HTTP_TOKEN"


class _BearerTokenVerifier(TokenVerifier):
    """Static bearer-token verifier for the sibling MCP servers.

    Subclasses FastMCP's :class:`~fastmcp.server.auth.TokenVerifier` (the
    ``AuthProvider`` fastmcp 3.x builds its auth middleware from) and accepts
    only the exact shared token, compared in constant time.
    """

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        import hmac

        if token and hmac.compare_digest(token, self._token):
            return AccessToken(
                token=token,
                client_id="sqwakvox-mcp",
                scopes=[],
                expires_at=None,
            )
        return None


def http_opt_in_error(server_name: str) -> str | None:
    """Return an error message if HTTP transport is not fully enabled."""
    if os.environ.get(ENV_ALLOW, "").strip() not in {"1", "true", "yes", "on"}:
        return (
            f"HTTP/SSE transport for the {server_name} MCP server is disabled. "
            f"Set {ENV_ALLOW}=1 to opt in (and {ENV_TOKEN} to a secret value)."
        )
    token = os.environ.get(ENV_TOKEN, "").strip()
    if not token:
        return (
            f"HTTP/SSE transport for the {server_name} MCP server requires a "
            f"non-empty {ENV_TOKEN} env var (bearer token)."
        )
    return None


def run_with_http_guard(mcp: Any, args: Any, *, server_name: str) -> None:
    """Run *mcp* honouring *args.transport* with the HTTP opt-in guard.

    *args* is an argparse Namespace with ``transport``, ``host``, ``port``.
    """
    from sqwakvox.telemetry import shutdown_telemetry

    os.environ.setdefault("SQWAKVOX_PROCESS_ROLE", f"mcp-{server_name}")
    transport = getattr(args, "transport", "stdio")
    if transport == "stdio":
        try:
            mcp.run(transport="stdio")
        finally:
            shutdown_telemetry()
        return

    err = http_opt_in_error(server_name)
    if err:
        logger.error(err)
        sys.stderr.write(err + "\n")
        raise SystemExit(2)

    token = os.environ.get(ENV_TOKEN, "").strip()
    # Lazy-import so stdio-only runs don't pull the auth stack.
    from fastmcp import FastMCP  # noqa: F401 — type anchor only

    verifier = _BearerTokenVerifier(token)
    # Attach to the existing server instance (auth is consulted for HTTP
    # transports; stdio above never reaches this path).
    mcp.auth = verifier

    transport_kw: dict[str, Any] = {
        "host": getattr(args, "host", "127.0.0.1"),
        "port": getattr(args, "port", 8000),
    }
    try:
        if transport == "sse":
            mcp.run(transport="sse", **transport_kw)
        else:
            mcp.run(transport="streamable-http", **transport_kw)
    finally:
        shutdown_telemetry()


def trace_mcp_tool(
    tool_name: str,
    fn: Callable[[], str],
    *,
    span_name: str,
    log_label: str,
    tool_logger: logging.Logger | None = None,
) -> str:
    """Record tool usage in telemetry, then run *fn*.

    Full traceback is logged server-side; the caller only receives a generic
    error message so internals never leak over MCP.
    """
    from sqwakvox.telemetry import get_telemetry, trace_span

    active_logger = tool_logger or logger
    tm = get_telemetry()
    start = time.monotonic()
    with trace_span(span_name, {"tool": tool_name}):
        try:
            result = fn()
        except Exception as exc:  # tools must not crash the server
            active_logger.error("%s tool %s failed: %s", log_label, tool_name, exc, exc_info=True)
            if tm.mcp_tool_counter:
                tm.mcp_tool_counter.add(1, {"tool": tool_name, "status": "failure"})
            return f"Error: tool '{tool_name}' failed. Check server logs for details."
    if tm.mcp_tool_counter:
        tm.mcp_tool_counter.add(1, {"tool": tool_name, "status": "success"})
    if tm.mcp_tool_duration:
        tm.mcp_tool_duration.record(time.monotonic() - start, {"tool": tool_name})
    return result


def run_mcp_cli(mcp: Any, *, server_name: str, description: str) -> None:
    """Parse standard MCP server transport flags and run *mcp* with the HTTP guard."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "http"],
        default="stdio",
        help="Transport to use (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host for sse/http transport")
    parser.add_argument("--port", type=int, default=8000, help="Port for sse/http transport")
    args = parser.parse_args()
    run_with_http_guard(mcp, args, server_name=server_name)
