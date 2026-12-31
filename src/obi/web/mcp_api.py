"""MCP over HTTP on the web workspace's own origin: ``POST /mcp`` (feature 162).

The MCP SDK owns the protocol. Its streamable-HTTP app is ASGI and this server is the stdlib's
threaded one, so each request runs the SDK app in-process, on this worker thread's own event loop,
and the finished response is copied back. That needs the SDK's stateless mode (no session outlives
a request) and JSON responses instead of an event stream, which the MCP specification allows.

Access is the ``[web] mcp_token`` bearer token and nothing else: a browser's sign-in cookie does
not open this route, and the token does not open the workspace. No token configured ⇒ no route.
The caller is not necessarily the operator, so the tools are :func:`build_shared_tools`: read-only,
without the audit trail.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING

from obi.web.auth import WebAuth

if TYPE_CHECKING:
    import httpx

    from obi.core.audit import AuditRecorder
    from obi.core.config import Config

logger = logging.getLogger("obi")

MCP_PATH = "/mcp"
MAX_MCP_BODY_BYTES = 1024 * 1024
#: Everything the SDK needs to see. The token and any cookie stay out of the MCP layer.
_FORWARDED_PREFIXES = ("accept", "content-type", "mcp-")


def _send(
    handler: BaseHTTPRequestHandler,
    status: int,
    body: bytes,
    *,
    content_type: str = "application/json",
    headers: dict[str, str] | None = None,
    head_only: bool = False,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    if not head_only:
        handler.wfile.write(body)


def _refuse(
    handler: BaseHTTPRequestHandler,
    status: int,
    message: str,
    *,
    headers: dict[str, str] | None = None,
    head_only: bool = False,
) -> None:
    handler.close_connection = True  # the request body, if any, is left unread on the socket
    body = json.dumps({"error": message}).encode()
    _send(handler, status, body, headers=headers, head_only=head_only)


def _authorized(handler: BaseHTTPRequestHandler, auth: WebAuth, *, head_only: bool) -> bool:
    """Gate one request on the bearer token; when refused, the refusal has been sent."""

    challenge = {"WWW-Authenticate": 'Bearer realm="obi"'}
    scheme, _, token = (handler.headers.get("Authorization") or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        message = "a bearer token is required: Authorization: Bearer <token>"
        _refuse(handler, 401, message, headers=challenge, head_only=head_only)
        return False
    wait_s = auth.lockout_s()
    if wait_s > 0:
        seconds = int(wait_s) + 1
        message = f"too many wrong tokens; try again in {seconds} seconds"
        retry = {"Retry-After": str(seconds)}
        _refuse(handler, 429, message, headers=retry, head_only=head_only)
        return False
    if not auth.check_password(token):
        _refuse(handler, 401, "that token is not right", headers=challenge, head_only=head_only)
        return False
    return True


def handle_mcp_request(
    handler: BaseHTTPRequestHandler,
    auth: WebAuth,
    config: Config,
    recorder: AuditRecorder | None,
    *,
    head_only: bool = False,
) -> None:
    """Serve one request on ``/mcp``. The caller has already routed the path."""

    if not _authorized(handler, auth, head_only=head_only):
        return
    if handler.command != "POST":
        # No server-initiated stream is offered; 405 is the specification's answer for that.
        _refuse(handler, 405, "POST only", headers={"Allow": "POST"}, head_only=head_only)
        return
    try:
        length = int(handler.headers.get("Content-Length") or "")
    except ValueError:
        _refuse(handler, 411, "a Content-Length is required")
        return
    if not 0 <= length <= MAX_MCP_BODY_BYTES:
        _refuse(handler, 413, f"body too large (limit {MAX_MCP_BODY_BYTES} bytes)")
        return
    body = handler.rfile.read(length)
    headers = {
        name: value
        for name, value in handler.headers.items()
        if name.lower().startswith(_FORWARDED_PREFIXES)
    }
    try:
        response = _run_sdk(config, recorder, body, headers)
    except Exception:  # noqa: BLE001 - one bad request must not kill the worker with a traceback
        logger.exception("mcp request failed")
        _refuse(handler, 500, "the MCP request failed on the server; its log has the reason")
        return
    _send(
        handler,
        response.status_code,
        response.content,
        content_type=response.headers.get("content-type", "application/json"),
        headers={k: v for k, v in response.headers.items() if k.lower().startswith("mcp-")},
    )


def _run_sdk(
    config: Config, recorder: AuditRecorder | None, body: bytes, headers: dict[str, str]
) -> httpx.Response:
    """One request through a fresh, stateless SDK app on this thread's own event loop."""

    # Deferred: a server without a token never loads the MCP stack.
    import anyio
    import httpx
    from mcp.server.streamable_http_manager import (
        StreamableHTTPASGIApp,
        StreamableHTTPSessionManager,
    )

    from obi.core.toolset import build_shared_tools
    from obi.mcp.server import create_server

    async def _main() -> httpx.Response:
        server = create_server(
            config, tools=build_shared_tools(config), recorder=recorder, session_id="mcp-http"
        )
        manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)
        async with manager.run():
            transport = httpx.ASGITransport(app=StreamableHTTPASGIApp(manager))
            async with httpx.AsyncClient(transport=transport, timeout=None) as client:
                return await client.post(f"http://obi{MCP_PATH}", content=body, headers=headers)

    return anyio.run(_main)
