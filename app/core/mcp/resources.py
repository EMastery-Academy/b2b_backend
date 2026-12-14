"""MCP resources: static documents and URI templates, filtered by the caller's permissions.

Each resource declares the scopes and tool group that may see it. The server supplies an `allowed`
callback (scopes + groups + deployment rules) so this module owns no business policy.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any


class ResourceNotFound(Exception):
    def __init__(self, uri: str) -> None:
        super().__init__(f"Unknown resource {uri}")
        self.uri = uri


class ResourceForbidden(Exception):
    def __init__(self, uri: str) -> None:
        super().__init__(f"This token may not read {uri}")
        self.uri = uri


Reader = Callable[[], "str | Awaitable[str]"]
TemplateReader = Callable[[str], "str | Awaitable[str]"]
Allowed = Callable[[Any, tuple[str, ...], "str | None"], bool]


@dataclass(frozen=True)
class Resource:
    uri: str
    name: str
    description: str
    mime_type: str
    reader: Reader
    scopes: tuple[str, ...] = ()
    group: str | None = None
    title: str | None = None


@dataclass(frozen=True)
class ResourceTemplate:
    uri_template: str
    name: str
    description: str
    mime_type: str
    pattern: re.Pattern[str]
    reader: TemplateReader
    scopes: tuple[str, ...] = ()
    group: str | None = None
    title: str | None = None


async def _text(value: "str | Awaitable[str]") -> str:
    return await value if inspect.isawaitable(value) else value


class ResourceRegistry:
    def __init__(
        self,
        resources: Iterable[Resource] = (),
        templates: Iterable[ResourceTemplate] = (),
        *,
        allowed: Allowed | None = None,
    ) -> None:
        self._resources = {resource.uri: resource for resource in resources}
        self._templates = list(templates)
        self._allowed: Allowed = allowed or (lambda principal, scopes, group: True)

    def visible(self, principal: Any) -> list[Resource]:
        return [resource for resource in self._resources.values()
                if self._allowed(principal, resource.scopes, resource.group)]

    def visible_templates(self, principal: Any) -> list[ResourceTemplate]:
        return [template for template in self._templates
                if self._allowed(principal, template.scopes, template.group)]

    def get(self, uri: str) -> Resource | None:
        return self._resources.get(uri)

    def _match(self, uri: str) -> tuple[ResourceTemplate, re.Match[str]] | None:
        for template in self._templates:
            match = template.pattern.fullmatch(uri)
            if match is not None:
                return template, match
        return None

    async def read(self, principal: Any, uri: str) -> tuple[str, str]:
        """Return `(text, mime_type)`; raises `ResourceNotFound` / `ResourceForbidden`."""
        resource = self._resources.get(uri)
        if resource is not None:
            if not self._allowed(principal, resource.scopes, resource.group):
                raise ResourceForbidden(uri)
            return await _text(resource.reader()), resource.mime_type
        matched = self._match(uri)
        if matched is None:
            raise ResourceNotFound(uri)
        template, _ = matched
        if not self._allowed(principal, template.scopes, template.group):
            raise ResourceForbidden(uri)
        return await _text(template.reader(uri)), template.mime_type
