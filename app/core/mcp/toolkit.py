"""The tool contract shared by every MCP server and by in-house agents.

A tool is an async function `(ctx, input) -> dict` registered with `@tool(...)`. `run_tool` checks
permissions (scopes, capability, tool group), validates the input, runs the handler, writes the audit
rows the handler queued, and maps domain errors to one JSON error shape.

The context deliberately keeps `admin`, `audit` and `services` loosely typed: each server supplies
its own principal, audit sink and services container, so this module imports no business module.
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, get_type_hints
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError
from pydantic_core import to_jsonable_python
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.errors import ConflictError, DomainError, NotFoundError
from app.core.errors import ValidationError as DomainValidationError

CONFIRM_TTL_SECONDS = 300

# Capabilities are an extra lock on top of scopes: they live on the AI token (never as an IAM scope),
# so a token created for drafts cannot publish, delete, or move money unless it was explicitly given
# the capability and the deployment allowlist includes it.
CAPABILITY_PUBLISH = "publish"
CAPABILITY_DESTRUCTIVE = "destructive"
CAPABILITY_FINANCE = "finance"
CAPABILITIES: tuple[str, ...] = (CAPABILITY_PUBLISH, CAPABILITY_DESTRUCTIVE, CAPABILITY_FINANCE)
_CAPABILITY_BY_RISK = {
    "publish": CAPABILITY_PUBLISH,
    "destructive": CAPABILITY_DESTRUCTIVE,
    "finance": CAPABILITY_FINANCE,
}


# Modules with implied scopes (an admin `write` umbrella implies its create/update/delete scopes)
# register how to expand a scope set, so token checks here honour the same implication without
# `app.core` importing a module.
_scope_expander: Callable[[Iterable[str]], frozenset[str]] | None = None


def set_scope_expander(expander: Callable[[Iterable[str]], frozenset[str]]) -> None:
    global _scope_expander
    _scope_expander = expander


def _expanded(scopes: Iterable[str]) -> frozenset[str]:
    return _scope_expander(scopes) if _scope_expander is not None else frozenset(scopes)


class Risk(StrEnum):
    READ = "read"  # no side effects
    WRITE = "write"  # edits a draft; reversible
    PUBLISH = "publish"  # makes something customer-visible; needs the publish capability
    DESTRUCTIVE = "destructive"  # soft delete / archive / end access; needs the destructive capability
    FINANCE = "finance"  # money or contractual state; needs the finance capability


class ToolError(Exception):
    """A failure the model can act on. `code` is one of the codes listed in the server docs."""

    def __init__(
        self, code: str, message: str, *, issues: list[dict[str, Any]] | None = None, retryable: bool = False,
        current_revision: int | None = None, data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.issues = issues or []
        self.retryable = retryable
        self.current_revision = current_revision
        self.data = data

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message, "issues": self.issues,
                               "retryable": self.retryable}
        if self.current_revision is not None:
            out["current_revision"] = self.current_revision
        if self.data:
            out.update(self.data)
        return out


class Input(BaseModel):
    """Base of every tool input: unknown fields are rejected so typos surface as errors."""

    model_config = ConfigDict(extra="forbid")


@dataclass(slots=True)
class AuditEntry:
    action: str
    entity_type: str
    entity_id: UUID
    before: dict[str, Any] | None
    after: dict[str, Any] | None


@dataclass
class ToolContext:
    """Who is calling and through what.

    `scopes` come from the admin; `token_scopes` narrows them when a scoped token authenticates.
    `capabilities` and `groups` are token-level (empty means "no extra restriction" for groups and
    "nothing extra allowed" for capabilities).
    """

    admin: Any
    session: AsyncSession
    secret: str
    audit: Any = None
    client: str = "unknown"
    model: str | None = None
    request_id: str = field(default_factory=lambda: uuid4().hex)
    token_scopes: frozenset[str] | None = None
    capabilities: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()
    job_id: UUID | None = None
    tool_name: str = ""
    pending_audit: list[AuditEntry] = field(default_factory=list)
    services_factory: Callable[["ToolContext"], Any] | None = None
    capability_allowed: Callable[[str], bool] | None = None
    # Extra check after scopes (the admin module's dynamic policies: deny statements and
    # conditions). Gets the tool's required scopes; False hides/refuses the tool.
    policy_check: Callable[[tuple[str, ...]], bool] | None = None
    _services: Any = None

    @property
    def services(self) -> Any:
        if self._services is None:
            if self.services_factory is None:
                raise RuntimeError("This toolkit has no services container")
            self._services = self.services_factory(self)
        return self._services

    @property
    def actor(self) -> UUID:
        return self.admin.admin_user_id

    def granted(self, required: Iterable[str]) -> bool:
        required = tuple(required)
        if not required:
            return True
        if not self.admin.has_scope(*required):
            return False
        if self.policy_check is not None and not self.policy_check(required):
            return False
        if self.token_scopes is None or "*" in self.token_scopes:
            return True
        token_scopes = _expanded(self.token_scopes)
        return any(scope in token_scopes for scope in required)

    def has_capability(self, capability: str | None) -> bool:
        if capability is None:
            return True
        if capability not in self.capabilities:
            return False
        return self.capability_allowed is None or self.capability_allowed(capability)

    def effective_admin(self) -> Any:
        """The admin with `scopes` narrowed to the token's, for services that filter by the admin."""
        if self.token_scopes is None:
            return self.admin
        narrowed = _expanded(self.admin.scopes) & _expanded(self.token_scopes)
        if narrowed == frozenset(self.admin.scopes):
            return self.admin
        try:
            return replace(self.admin, scopes=narrowed,
                           granted_scopes=frozenset(getattr(self.admin, "granted_scopes", ())) & narrowed)
        except (TypeError, ValueError):  # not a dataclass; callers keep the full admin
            return self.admin

    def record(self, action: str, entity_type: str, entity_id: UUID, before: dict[str, Any] | None,
               after: dict[str, Any] | None) -> None:
        """Queue an audit row; `run_tool` writes it after the handler succeeds."""
        self.pending_audit.append(AuditEntry(action, entity_type, entity_id, before, after))

    def attribution(self) -> dict[str, Any]:
        return {"actor_type": "ai", "client": self.client, "model": self.model, "tool": self.tool_name,
                "request_id": self.request_id, "job_id": str(self.job_id) if self.job_id else None}

    # Destructive/lifecycle actions are two calls: a dry run returns a token bound to the target and
    # its state, the second call must send it back within five minutes.
    def confirm_token(self, target: str, revision: int | None = None, now: float | None = None) -> str:
        expires = int((now or time.time()) + CONFIRM_TTL_SECONDS)
        return f"{expires}.{self._sign(target, revision, expires)}"

    def check_confirm(self, token: str | None, target: str, revision: int | None = None,
                      now: float | None = None) -> None:
        if not token:
            raise ToolError("confirm_required", "Call again with dry_run=true first, then send its confirm_token")
        try:
            expires_raw, signature = token.split(".", 1)
            expires = int(expires_raw)
        except ValueError as exc:
            raise ToolError("invalid_input", "Malformed confirm_token") from exc
        if expires < (now or time.time()):
            raise ToolError("confirm_expired", "The confirm_token expired; run the dry run again", retryable=True)
        if not hmac.compare_digest(signature, self._sign(target, revision, expires)):
            raise ToolError("invalid_input", "The confirm_token does not match this target or it changed since the dry run")

    def _sign(self, target: str, revision: int | None, expires: int) -> str:
        message = f"{self.admin.admin_user_id}|{self.tool_name}|{target}|{revision}|{expires}".encode()
        return hmac.new(self.secret.encode(), message, hashlib.sha256).hexdigest()[:32]


Handler = Callable[[ToolContext, Any], Awaitable[dict[str, Any]]]
RevisionLookup = Callable[[ToolContext, Any], Awaitable[int | None]]


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    input_model: type[Input]
    handler: Handler
    risk: Risk
    scopes: tuple[str, ...]
    idempotent: bool
    capability: str | None = None
    revision_of: RevisionLookup | None = None
    group: str = ""

    def input_schema(self) -> dict[str, Any]:
        return self.input_model.model_json_schema()

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "title": self.title, "description": self.description, "risk": self.risk.value,
                "capability": self.capability, "scopes": list(self.scopes), "idempotent": self.idempotent,
                "group": self.group, "input_schema": self.input_schema()}


def tool(
    name: str,
    *,
    title: str,
    registry: dict[str, Tool],
    risk: Risk = Risk.READ,
    scopes: tuple[str, ...] | None = None,
    idempotent: bool | None = None,
    capability: str | None = None,
    revision_of: RevisionLookup | None = None,
) -> Callable[[Handler], Handler]:
    """Register a handler in `registry`. Its docstring is the description the model reads; its second
    parameter's annotation is the input model."""

    def register(fn: Handler) -> Handler:
        if name in registry:
            raise RuntimeError(f"Duplicate tool {name}")
        hints = get_type_hints(fn)
        params = list(inspect.signature(fn).parameters)
        input_model = hints[params[1]]
        if not (isinstance(input_model, type) and issubclass(input_model, Input)):
            raise TypeError(f"{name}: the input parameter must be annotated with an Input subclass")
        chosen_capability = capability if capability is not None else _CAPABILITY_BY_RISK.get(risk.value)
        if chosen_capability is not None and chosen_capability not in CAPABILITIES:
            raise ValueError(f"{name}: capability must be one of {', '.join(CAPABILITIES)}")
        registry[name] = Tool(
            name=name,
            title=title,
            description=inspect.cleandoc(fn.__doc__ or title),
            input_model=input_model,
            handler=fn,
            risk=risk,
            scopes=scopes if scopes is not None else (),
            idempotent=idempotent if idempotent is not None else risk is Risk.READ,
            capability=chosen_capability,
            revision_of=revision_of,
            group=name.split(".", 1)[0],
        )
        return fn

    return register


@dataclass(slots=True)
class ToolOutcome:
    ok: bool
    data: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    # What the call changed (its audit entries: action, entity type and id, and a `ref` when the
    # entry has one). Agents use it to link the admin to what they created or edited.
    changes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": True, "data": self.data} if self.ok else {"ok": False, "error": self.error}


ErrorMapper = Callable[[Exception], ToolError]


def default_error_mapper(exc: Exception) -> ToolError:
    if isinstance(exc, ToolError):
        return exc
    if isinstance(exc, NotFoundError):
        return ToolError("not_found", str(exc))
    if isinstance(exc, ConflictError):
        return ToolError("conflict", str(exc), retryable="base_revision" in str(exc))
    if isinstance(exc, DomainValidationError):
        return ToolError("validation_failed", str(exc))
    if isinstance(exc, (DomainError, ValueError)):
        return ToolError("invalid_input", str(exc))
    return ToolError("internal", "The tool failed unexpectedly; the error was logged")


def visible_tools(ctx: ToolContext, toolkit: Mapping[str, Tool]) -> list[Tool]:
    """Tools this caller may use (a read-only token only sees read tools)."""
    return [item for item in toolkit.values() if tool_visible(ctx, item)]


def tool_visible(ctx: ToolContext, item: Tool) -> bool:
    if item.group and ctx.groups and item.group not in ctx.groups:
        return False
    if not ctx.has_capability(item.capability):
        return False
    return ctx.granted(item.scopes)


async def _rollback(ctx: ToolContext) -> None:
    try:
        await ctx.session.rollback()
    except Exception:  # noqa: BLE001 - the session may already be closed
        return


async def _current_revision(ctx: ToolContext, item: Tool, data: Any) -> int | None:
    if item.revision_of is None:
        return None
    try:
        return await item.revision_of(ctx, data)
    except Exception:  # noqa: BLE001 - best effort hint only
        return None


def pydantic_issues(exc: PydanticValidationError) -> list[dict[str, Any]]:
    """JSON-pointer issues for invalid tool arguments (the model can fix one spot at a time)."""
    issues: list[dict[str, Any]] = []
    for error in exc.errors():
        pointer = "/".join(str(part) for part in error.get("loc", ()))
        issues.append({"path": f"/{pointer}" if pointer else "/", "message": error.get("msg", "invalid"),
                       "level": "error", "type": error.get("type", "value_error")})
    return issues


async def run_tool(
    toolkit: Mapping[str, Tool],
    ctx: ToolContext,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    error_mapper: ErrorMapper = default_error_mapper,
    log: Any = None,
) -> ToolOutcome:
    item = toolkit.get(name)
    if item is None:
        return ToolOutcome(False, error=ToolError("unknown_tool", f'No tool named "{name}"').to_dict())
    ctx.tool_name = name
    ctx.pending_audit.clear()
    if item.group and ctx.groups and item.group not in ctx.groups:
        return ToolOutcome(False, error=ToolError(
            "unknown_tool", f'No tool named "{name}"').to_dict())
    if not ctx.granted(item.scopes):
        return ToolOutcome(False, error=ToolError(
            "forbidden", f"This tool needs one of the scopes: {', '.join(item.scopes)}").to_dict())
    if not ctx.has_capability(item.capability):
        return ToolOutcome(False, error=ToolError(
            "capability_required",
            f"This action needs the {item.capability} capability on the AI token and in the deployment allowlist"
        ).to_dict())
    try:
        data = item.input_model.model_validate(arguments or {})
    except PydanticValidationError as exc:
        return ToolOutcome(False, error=ToolError(
            "invalid_input", "Arguments do not match the input schema",
            issues=pydantic_issues(exc)).to_dict())
    try:
        result = await item.handler(ctx, data)
    except Exception as exc:  # noqa: BLE001 - mapped to the tool error shape
        await _rollback(ctx)
        error = error_mapper(exc)
        if error.code == "internal":
            if log is not None:
                log.exception("mcp tool %s failed (request %s)", name, ctx.request_id)
            else:
                import logging

                logging.getLogger(__name__).exception("mcp tool %s failed (request %s)", name, ctx.request_id)
        if error.code == "conflict" and error.current_revision is None:
            error.current_revision = await _current_revision(ctx, item, data)
        return ToolOutcome(False, error=error.to_dict())
    changes = [
        {"action": entry.action, "entity_type": entry.entity_type, "entity_id": str(entry.entity_id),
         **({"ref": str(entry.after["ref"])[:120]} if isinstance(entry.after, dict) and entry.after.get("ref") else {})}
        for entry in ctx.pending_audit
    ]
    if ctx.audit is not None:
        via = ctx.attribution()
        for entry in ctx.pending_audit:
            await ctx.audit.record(
                actor_id=ctx.actor, action=entry.action, entity_type=entry.entity_type, entity_id=entry.entity_id,
                before=entry.before, after={**(entry.after or {}), "via": via},
            )
    ctx.pending_audit.clear()
    return ToolOutcome(True, data=to_jsonable_python(result), changes=changes)
