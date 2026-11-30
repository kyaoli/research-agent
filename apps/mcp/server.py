"""Standard MCP tool dispatch and transports for a single configured research scope."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from contextlib import asynccontextmanager, redirect_stdout
from hmac import compare_digest
from ipaddress import ip_address, ip_network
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

from apps.observability import ObservedApplication, metrics_response
from apps.rate_limit import RateExceeded, RateLimiter, rate_response

from .service import TOOL_DESCRIPTIONS, TOOL_INPUTS, ResearchService, tool_error


TAILNETS = (ip_network("100.64.0.0/10"), ip_network("fd7a:115c:a1e0::/48"))


def create_server(service: ResearchService, *, stdio_rate: RateLimiter | None = None) -> Server:
    @asynccontextmanager
    async def lifespan(_server):
        # The SDK enters this context once per ServerSession (including stdio).
        owner = uuid4().hex
        try:
            yield owner
        finally:
            service.close_session(owner)

    server = Server("research-agent", version="0.1.0", lifespan=lifespan)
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
        try:
            if stdio_rate is not None:
                await asyncio.to_thread(stdio_rate.check, "mcp", service.owner_id)
            payload = await service.call(
                request.params.name, request.params.arguments or {},
                owner=server.request_context.lifespan_context,
            )
        except RateExceeded:
            payload = tool_error("RATE_LIMITED", retryable=True)
        except Exception:
            raise McpError(types.ErrorData(code=types.INTERNAL_ERROR, message="Unable to complete tool call.")) from None
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return types.ServerResult(types.CallToolResult(
            content=[types.TextContent(type="text", text=encoded)],
            structuredContent=payload, isError=payload["status"] == "error",
        ))

    # Preserve the protocol error for unknown tools and the service's structured
    # errors for invalid arguments. The convenience decorator flattens both.
    server.request_handlers[types.CallToolRequest] = call_tool
    return server


async def run_stdio(service: ResearchService) -> None:
    rate = RateLimiter(os.environ, service.library.namespace)
    server = create_server(service, stdio_rate=rate)
    try:
        async with stdio_server() as (read_stream, write_stream):
            # The SDK now owns a dedicated UTF-8 writer. Business-library output goes to stderr.
            with redirect_stdout(sys.stderr):
                await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        rate.close()


class _HttpEndpoint:
    def __init__(self, manager: StreamableHTTPSessionManager, authority: str, token: str, rate, owner_id: str):
        self.manager = manager
        self.authority = authority
        self.token = token.encode("ascii")
        self.rate = rate
        self.owner_id = owner_id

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
                if scope["path"] == "/metrics":
                    if scope["method"] in {"GET", "HEAD"}:
                        response = await asyncio.to_thread(metrics_response)
                    else:
                        response = Response(status_code=405, headers={"Allow": "GET, HEAD"})
                    return await response(scope, receive, send)
                if scope["method"] == "POST":
                    try:
                        await asyncio.to_thread(self.rate.check, "mcp", self.owner_id)
                    except RateExceeded as error:
                        response = rate_response(None, error)
                        return await response(scope, receive, send)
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


class ObservedMCPApp(ObservedApplication, Starlette):
    pass


def create_http_app(service: ResearchService, *, host: str, port: int, token: str) -> Starlette:
    address = bind_address(host)
    if not 1024 <= port <= 65535:
        raise ValueError("RESEARCH_MCP_PORT must be between 1024 and 65535.")
    if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise ValueError("Set RESEARCH_MCP_TOKEN to a random bearer token of at least 32 characters.")

    authority = f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"
    manager = StreamableHTTPSessionManager(create_server(service), max_request_body_size=65536, max_sessions=64)
    rate = RateLimiter(os.environ, service.library.namespace)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            async with manager.run():
                yield
        finally:
            rate.close()

    endpoint = _HttpEndpoint(manager, authority, token, rate, service.owner_id)
    app = ObservedMCPApp(routes=[Route("/mcp", endpoint), Route("/metrics", endpoint)], lifespan=lifespan)
    app.router.redirect_slashes = False
    return app
