"""Standard MCP tool dispatch and transports for a single configured research scope."""

from __future__ import annotations

import json
import re
import sys
from collections import deque
from contextlib import asynccontextmanager, redirect_stdout
from hmac import compare_digest
from ipaddress import ip_address, ip_network
from time import monotonic
from uuid import uuid4

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import McpError
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from .service import TOOL_DESCRIPTIONS, TOOL_INPUTS, ResearchService, tool_error


TAILNETS = (ip_network("100.64.0.0/10"), ip_network("fd7a:115c:a1e0::/48"))
CALLS_PER_MINUTE = 120


def create_server(service: ResearchService) -> Server:
    @asynccontextmanager
    async def lifespan(_server):
        # The SDK enters this context once per ServerSession (including stdio).
        owner = uuid4().hex
        try:
            yield owner
        finally:
            service.close_session(owner)

    server = Server("research-agent", version="0.1.0", lifespan=lifespan)
    recent_calls: deque[float] = deque()
    tools = [
        types.Tool(
            name=name,
            description=TOOL_DESCRIPTIONS[name],
            inputSchema=model.model_json_schema(),
            annotations=types.ToolAnnotations(
                readOnlyHint=name not in {"search_web", "fetch_web_source"},
                destructiveHint=False,
                openWorldHint=name in {"search_web", "fetch_web_source"},
            ),
        )
        for name, model in TOOL_INPUTS.items()
    ]

    @server.list_tools()
    async def list_tools():
        return tools

    async def call_tool(request: types.CallToolRequest) -> types.ServerResult:
        if request.params.name not in TOOL_INPUTS:
            raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="Unknown tool."))
        now = monotonic()
        while recent_calls and recent_calls[0] <= now - 60:
            recent_calls.popleft()
        try:
            if len(recent_calls) >= CALLS_PER_MINUTE:
                payload = tool_error("RATE_LIMITED", retryable=True)
            else:
                recent_calls.append(now)
                payload = await service.call(
                    request.params.name, request.params.arguments or {},
                    owner=server.request_context.lifespan_context,
                )
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            return types.ServerResult(types.CallToolResult(
                content=[types.TextContent(type="text", text=encoded)],
                structuredContent=payload, isError=payload["status"] == "error",
            ))
        except Exception:
            raise McpError(types.ErrorData(code=types.INTERNAL_ERROR, message="Unable to complete tool call.")) from None

    # Preserve the protocol error for unknown tools and the service's structured
    # errors for invalid arguments. The convenience decorator flattens both.
    server.request_handlers[types.CallToolRequest] = call_tool
    return server


async def run_stdio(service: ResearchService) -> None:
    server = create_server(service)
    async with stdio_server() as (read_stream, write_stream):
        # The SDK now owns a dedicated UTF-8 writer. Business-library output goes to stderr.
        with redirect_stdout(sys.stderr):
            await server.run(read_stream, write_stream, server.create_initialization_options())


class _HttpEndpoint:
    def __init__(self, manager: StreamableHTTPSessionManager, authority: str, token: str):
        self.manager = manager
        self.authority = authority
        self.token = token.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = Headers(scope=scope)
        if headers.getlist("host") != [self.authority]:
            response = Response(status_code=421)
        elif headers.getlist("origin") not in ([], [f"http://{self.authority}"]):
            response = Response(status_code=403)
        else:
            credentials = headers.getlist("authorization")
            scheme, _, token = credentials[0].partition(" ") if len(credentials) == 1 else ("", "", "")
            if scheme.lower() == "bearer" and compare_digest(token.encode("latin-1"), self.token):
                await self.manager.handle_request(scope, receive, send)
                return
            response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)


def bind_address(host: str):
    try:
        address = ip_address(host)
    except ValueError:
        raise ValueError("RESEARCH_MCP_HOST must be a literal Tailscale or loopback IP address.") from None
    if "%" in host or not (address.is_loopback or any(address in network for network in TAILNETS)):
        raise ValueError("RESEARCH_MCP_HOST must be a Tailscale or loopback IP address.")
    return address


def create_http_app(service: ResearchService, *, host: str, port: int, token: str) -> Starlette:
    address = bind_address(host)
    if not 1024 <= port <= 65535:
        raise ValueError("RESEARCH_MCP_PORT must be between 1024 and 65535.")
    if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise ValueError("Set RESEARCH_MCP_TOKEN to a random bearer token of at least 32 characters.")

    authority = f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"
    manager = StreamableHTTPSessionManager(create_server(service), max_request_body_size=65536, max_sessions=64)

    @asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    app = Starlette(routes=[Route("/mcp", _HttpEndpoint(manager, authority, token))], lifespan=lifespan)
    app.router.redirect_slashes = False
    return app
