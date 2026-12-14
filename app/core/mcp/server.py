"""The generic MCP host: tools, resources and prompts over Streamable HTTP (stateless).

`mastery-b2b` (`app/ai/mcp`) is an instance of `ToolkitMcp`. The app supplies:

- `toolkit` (dotted names), `allowed(principal, tool)` and `principal(mcp_ctx)`;
- `session_factory` + `context_factory` (build the app's `ToolContext`);
- `error_mapper` (map that app's domain errors to `ToolError`);
- `resources` / `prompts` registries and an ASGI `wrap` (bearer auth).

Tool names use `_` instead of `.` (`catalog.set_status` → `catalog_set_status`) because several
clients (Claude, OpenAI) only accept `[a-zA-Z0-9_-]` names.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable, Hashable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import mcp_types as types
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.mcp.prompts import PromptArgumentsError, PromptNotFound, PromptRegistry
from app.core.mcp.resources import ResourceForbidden, ResourceNotFound, ResourceRegistry
from app.core.mcp.toolkit import ErrorMapper, Risk, Tool, ToolContext, run_tool

logger = logging.getLogger(__name__)

SERVER_NAME_FALLBACK = "mastery-mcp"


def mcp_name(tool_name: str) -> str:
    return tool_name.replace(".", "_")


class RateLimiter:
    """Sliding one-minute window of tool calls per token (per API process)."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._calls: dict[Any, deque[float]] = defaultdict(deque)

    def allow(self, key: Any, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        calls = self._calls[key]
        while calls and now - calls[0] >= 60:
            calls.popleft()
        if len(calls) >= self.per_minute:
            return False
        calls.append(now)
        return True


def client_name(mcp_ctx: Any, principal: Any) -> str:
    """The MCP client (clientInfo or User-Agent), capped for the audit row."""
    params = getattr(getattr(mcp_ctx, "session", None), "client_params", None)
    info = getattr(params, "client_info", None)
    if info is not None and getattr(info, "name", None):
        version = getattr(info, "version", "") or ""
        return f"{info.name} {version}".strip()[:120]
    request = getattr(mcp_ctx, "request", None)
    agent = request.headers.get("user-agent") if request is not None else None
    return (agent or getattr(principal, "token_name", None) or "unknown")[:120]


class ToolkitMcp:
    """One MCP server plus its ASGI app and lifecycle, built once per API process."""

    def __init__(
        self,
        *,
        name: str,
        title: str | None,
        instructions: str,
        toolkit: Mapping[str, Tool],
        allowed: Callable[[Any, Tool], bool],
        principal: Callable[[Any], Any],
        token_key: Callable[[Any], Hashable],
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
        context_factory: Callable[[Any, AsyncSession, Any], ToolContext],
        error_mapper: ErrorMapper,
        resources: ResourceRegistry,
        prompts: PromptRegistry | None = None,
        rate_limit_per_minute: int = 120,
        max_body_kb: int = 512,
        allowed_hosts: Sequence[str] = (),
        allowed_origins: Sequence[str] = (),
        version: str = "1",
        wrap: Callable[[ASGIApp], ASGIApp] | None = None,
    ) -> None:
        self.toolkit = toolkit
        self.allowed = allowed
        self._principal = principal
        self._token_key = token_key
        self._session_factory = session_factory
        self._context_factory = context_factory
        self._error_mapper = error_mapper
        self.resources = resources
        self.prompts = prompts or PromptRegistry()
        self.limiter = RateLimiter(rate_limit_per_minute)
        self.tools_by_mcp_name: dict[str, Tool] = {mcp_name(item.name): item for item in toolkit.values()}
        self._dotted = re.compile(
            r"\b(" + "|".join(re.escape(item.name) for item in sorted(toolkit.values(), key=lambda i: -len(i.name))) + r")\b"
        ) if toolkit else None

        self.server: Server[Any] = Server(
            name,
            version=version,
            title=title,
            instructions=instructions,
            on_list_tools=self.list_tools,
            on_call_tool=self.call_tool,
            on_list_resources=self.list_resources,
            on_list_resource_templates=self.list_resource_templates,
            on_read_resource=self.read_resource,
            on_list_prompts=self.list_prompts,
            on_get_prompt=self.get_prompt,
        )
        hosts = [host for host in allowed_hosts if host]
        # Browser/connector clients send an Origin (Claude's cloud sends https://claude.ai). The
        # transport rejects any Origin not listed, so extra allowed origins are merged with the API's
        # own host-derived origins (e.g. connector UIs talking to /mcp or /mcp/admin).
        origins = list(dict.fromkeys(
            [*(origin for origin in allowed_origins if origin),
             *(f"https://{host}" for host in hosts), *(f"http://{host}" for host in hosts)]))
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins,
        ) if hosts else TransportSecuritySettings(enable_dns_rebinding_protection=False)
        self.session_manager = StreamableHTTPSessionManager(
            app=self.server, json_response=True, stateless=True, security_settings=security,
            max_request_body_size=max_body_kb * 1024,
        )
        inner: ASGIApp = StreamableHTTPASGIApp(self.session_manager)
        self.asgi: ASGIApp = wrap(inner) if wrap is not None else inner

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        async with self.session_manager.run():
            yield

    # ----- naming and envelopes

    def mcp_text(self, text: str) -> str:
        """Rewrite dotted toolkit names to the names MCP clients see."""
        if self._dotted is None:
            return text
        return self._dotted.sub(lambda match: mcp_name(match.group(1)), text)

    def _result(self, payload: dict[str, Any]) -> types.CallToolResult:
        """Errors stay inside the result (`is_error`) so the model can read and self-correct."""
        if not payload.get("ok") and isinstance(payload.get("error"), dict):
            error = payload["error"]
            error["message"] = self.mcp_text(str(error.get("message", "")))
        text = json.dumps(payload, ensure_ascii=False, default=str)
        return types.CallToolResult(
            content=[types.TextContent(text=text)],
            structured_content=json.loads(text),
            is_error=not payload.get("ok"),
        )

    # ----- tools

    async def list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        caller = self._principal(ctx)
        tools = []
        for name, item in self.tools_by_mcp_name.items():
            if not self.allowed(caller, item):
                continue
            tools.append(types.Tool(
                name=name,
                title=item.title,
                description=self.mcp_text(item.description),
                input_schema=item.input_schema(),
                annotations=types.ToolAnnotations(
                    title=item.title,
                    read_only_hint=item.risk is Risk.READ,
                    destructive_hint=item.risk in (Risk.DESTRUCTIVE, Risk.FINANCE),
                    idempotent_hint=item.idempotent,
                    open_world_hint=False,
                ),
            ))
        return types.ListToolsResult(tools=tools)

    async def call_tool(self, ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        caller = self._principal(ctx)
        item = self.tools_by_mcp_name.get(params.name)
        if item is None or not self.allowed(caller, item):
            return self._result({"ok": False, "error": {
                "code": "unknown_tool", "message": f'No tool named "{params.name}"', "issues": [],
                "retryable": False}})
        if not self.limiter.allow(self._token_key(caller)):
            return self._result({"ok": False, "error": {
                "code": "rate_limited", "issues": [], "retryable": True,
                "message": f"Rate limit: {self.limiter.per_minute} tool calls per minute; wait and retry"}})
        async with self._session_factory() as session:
            tool_ctx = self._context_factory(caller, session, ctx)
            outcome = await run_tool(self.toolkit, tool_ctx, item.name, dict(params.arguments or {}),
                                     error_mapper=self._error_mapper, log=logger)
        return self._result(outcome.to_dict())

    # ----- resources

    async def list_resources(self, ctx: Any, params: Any) -> types.ListResourcesResult:
        caller = self._principal(ctx)
        return types.ListResourcesResult(resources=[
            types.Resource(uri=resource.uri, name=resource.name, title=resource.title,
                           description=resource.description, mime_type=resource.mime_type)
            for resource in self.resources.visible(caller)
        ])

    async def list_resource_templates(self, ctx: Any, params: Any) -> types.ListResourceTemplatesResult:
        caller = self._principal(ctx)
        return types.ListResourceTemplatesResult(resource_templates=[
            types.ResourceTemplate(uri_template=template.uri_template, name=template.name,
                                   title=template.title, description=template.description,
                                   mime_type=template.mime_type)
            for template in self.resources.visible_templates(caller)
        ])

    async def read_resource(self, ctx: Any, params: types.ReadResourceRequestParams) -> types.ReadResourceResult:
        caller = self._principal(ctx)
        uri = str(params.uri)
        try:
            text, mime = await self.resources.read(caller, uri)
        except ResourceForbidden as exc:
            raise MCPError(types.INVALID_PARAMS, str(exc)) from exc
        except ResourceNotFound as exc:
            raise MCPError(types.INVALID_PARAMS, str(exc)) from exc
        return types.ReadResourceResult(contents=[
            types.TextResourceContents(uri=uri, mime_type=mime, text=text)])

    # ----- prompts

    async def list_prompts(self, ctx: Any, params: Any) -> types.ListPromptsResult:
        caller = self._principal(ctx)
        return types.ListPromptsResult(prompts=[
            types.Prompt(name=prompt.name, title=prompt.title, description=prompt.description, arguments=[
                types.PromptArgument(name=argument.name, description=argument.description,
                                     required=argument.required)
                for argument in prompt.arguments])
            for prompt in self.prompts.visible(caller)
        ])

    async def get_prompt(self, ctx: Any, params: types.GetPromptRequestParams) -> types.GetPromptResult:
        caller = self._principal(ctx)
        try:
            description, text = self.prompts.render(caller, params.name, params.arguments)
        except PromptNotFound as exc:
            raise MCPError(types.INVALID_PARAMS, f"Unknown prompt {params.name}") from exc
        except PromptArgumentsError as exc:
            raise MCPError(types.INVALID_PARAMS, str(exc)) from exc
        return types.GetPromptResult(description=description, messages=[
            types.PromptMessage(role="user", content=types.TextContent(text=text))])


def bearer_auth_wrap(auth_factory: Callable[[ASGIApp], ASGIApp]) -> Callable[[ASGIApp], ASGIApp]:
    """Tiny adapter so callers can pass a class-like `Auth(inner)` as `wrap`."""
    return auth_factory


__all__ = ["RateLimiter", "ToolkitMcp", "bearer_auth_wrap", "client_name", "mcp_name"]
