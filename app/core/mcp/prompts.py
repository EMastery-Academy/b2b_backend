"""MCP prompts: parameterised workflow starters (how to use the toolkit well).

Like resources, each prompt declares the scopes and group allowed to see it; the server supplies the
permission callback. Rendering is plain `str.format` over validated arguments.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any


class PromptNotFound(Exception):
    pass


class PromptArgumentsError(Exception):
    pass


@dataclass(frozen=True)
class PromptArgument:
    name: str
    description: str
    required: bool = False


@dataclass(frozen=True)
class Prompt:
    name: str
    description: str
    arguments: tuple[PromptArgument, ...]
    template: str
    title: str | None = None
    scopes: tuple[str, ...] = ()
    group: str | None = None
    defaults: Mapping[str, str] = field(default_factory=dict)


class PromptRegistry:
    def __init__(self, prompts: Iterable[Prompt] = (),
                 *, allowed: Callable[[Any, tuple[str, ...], str | None], bool] | None = None) -> None:
        self._prompts = {prompt.name: prompt for prompt in prompts}
        self._allowed = allowed or (lambda principal, scopes, group: True)

    def visible(self, principal: Any) -> list[Prompt]:
        return [prompt for prompt in self._prompts.values()
                if self._allowed(principal, prompt.scopes, prompt.group)]

    def render(self, principal: Any, name: str, arguments: Mapping[str, str] | None) -> tuple[str, str]:
        """Return `(description, text)`; raises `PromptNotFound` / `PromptArgumentsError`."""
        prompt = self._prompts.get(name)
        if prompt is None or not self._allowed(principal, prompt.scopes, prompt.group):
            raise PromptNotFound(name)
        values = {argument.name: "" for argument in prompt.arguments}
        values.update(dict(prompt.defaults))
        values.update({key: value for key, value in (arguments or {}).items() if value})
        missing = [argument.name for argument in prompt.arguments if argument.required and not values.get(argument.name)]
        if missing:
            raise PromptArgumentsError(f"Missing prompt arguments: {', '.join(missing)}")
        try:
            text = prompt.template.format(**values)
        except KeyError as exc:
            raise PromptArgumentsError(f"Unknown prompt argument: {exc.args[0]}") from exc
        return prompt.description, text
