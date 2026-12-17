"""Staff's own WhatsApp templates: write a draft, send it for review, delete.

A draft lives in ``CRM_WHATSAPP_CUSTOM_TEMPLATES`` (a runtime setting every process reads) and can be
changed freely until it is submitted; after that Meta never edits it, so its text changes through
``whatsapp_editor.save`` (a new version).

Deleting is for our templates only: the bot also carries other campaigns'. What may go is decided by
``WhatsAppEditor.deletion``; this module re-checks it against the bot's current list just before it acts.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

from app.modules.integrations.infrastructure.sendpulse.client import SendPulseError
from app.modules.sales.application.whatsapp_editor import EditorError, WhatsAppEditor, from_named
from app.modules.sales.domain.whatsapp_review import review
from app.modules.sales.domain.whatsapp_catalog import (
    CATALOG,
    CUSTOM_PARAMS,
    SAMPLE_VALUES,
    check_custom,
    clean_button,
    draft_payload,
    parse_custom,
)

logger = logging.getLogger("app.crm.whatsapp_templates")
SETTING = "CRM_WHATSAPP_CUSTOM_TEMPLATES"

BLOCKED = {
    "unknown": "Could not check what uses this template: try again in a minute",
    "not_on_bot": "This template is not on the WhatsApp number",
    "other_language": "The same template name exists in another language, and Meta would delete both",
    "last_text": "Customers still get this message and no other approved text can replace it",
}


class CustomStore(Protocol):
    async def read(self) -> dict[str, Any]: ...
    async def write(self, specs: dict[str, Any]) -> None: ...


class SettingStore:
    """The drafts in the runtime settings. Reads the database, not this process's copy, so a change made
    a moment ago by someone else is not lost."""

    def __init__(self, service: Any, repository: Any, *, fallback: str, actor: Any) -> None:
        self._service, self._repository, self._fallback, self._actor = service, repository, fallback, actor

    async def read(self) -> dict[str, Any]:
        stored = await self._repository.load_values()
        try:
            specs = json.loads(stored.get(SETTING) or self._fallback or "{}")
        except (TypeError, ValueError):
            specs = None
        if not isinstance(specs, dict):  # never overwrite what we cannot read
            raise EditorError("unavailable", [f"{SETTING} is not valid JSON: fix it in the settings first"])
        return specs

    async def write(self, specs: dict[str, Any]) -> None:
        await self._service.update_values({SETTING: json.dumps(specs, ensure_ascii=False)}, actor=self._actor)


def template_variables(links: dict[str, str]) -> list[dict[str, str]]:
    """What a new template may use, with a sample of each."""
    names = [name for name in CUSTOM_PARAMS if name in SAMPLE_VALUES]
    return [{"name": name, "example": SAMPLE_VALUES.get(name, SAMPLE_VALUES["link"])}
            for name in [*names, *(f"link:{name}" for name in links)]]


def spec_of(*, category: str, text: str, header: str | None = None, footer: str | None = None,
            buttons: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A stored draft from what staff typed (variables by name)."""
    body, params = from_named(text.strip())
    out: dict[str, Any] = {"category": category, "body": body, "params": params}
    if header and header.strip():
        out["header"] = header.strip()
    if footer and footer.strip():
        out["footer"] = footer.strip()
    if buttons:
        out["buttons"] = [clean_button(button) for button in buttons]
    return out


class TemplateDesk:
    def __init__(self, editor_for: Any, versions: Any, client: Any, store: CustomStore, *, links: dict[str, str],
                 actor: str | None) -> None:
        self._editor_for = editor_for  # (custom entries) -> WhatsAppEditor
        self._versions, self._client, self._store = versions, client, store
        self._links, self._actor = links, actor

    async def _editor(self) -> tuple[WhatsAppEditor, dict[str, Any]]:
        specs = await self._store.read()
        return self._editor_for(parse_custom(json.dumps(specs))), specs

    def check(self, key: str, spec: dict[str, Any]) -> list[str]:
        unknown = [name for name in dict.fromkeys(spec["params"])
                   if name.startswith("link:") and name.removeprefix("link:") not in self._links]
        return [f"{{{name}}} cannot be used in this message" for name in unknown] + check_custom(key, spec)

    # ------------------------------------------------------------------ drafts

    async def create(self, key: str, spec: dict[str, Any]) -> dict[str, Any]:
        problems = self.check(key, spec)
        if problems:
            raise EditorError("invalid", problems)
        specs = await self._store.read()
        deleted = await self._versions.deletions()
        used = {name for name, _ in deleted} | set(deleted.values()) | set(specs)
        used |= {row["template_name"] for row in await self._versions.list()}
        used |= {name for name, _ in await self._client.templates_by_key(refresh=True)}
        if key in used:
            raise EditorError("conflict", [f"The name {key} is already used, or was used before: choose another"])
        await self._store.write({**specs, key: spec})
        editor, _ = await self._editor()
        return await editor.message(key)

    async def _draft(self, key: str) -> tuple[WhatsAppEditor, dict[str, Any]]:
        editor, specs = await self._editor()
        if key not in specs or key in CATALOG:
            raise EditorError("not_found", [f"{key} is not a template written here"])
        await self._client.templates_by_key(refresh=True)
        if not (await editor.message(key))["draft"]:
            raise EditorError("conflict", ["This template was already sent for review: edit its text instead"])
        return editor, specs

    async def update_draft(self, key: str, spec: dict[str, Any]) -> dict[str, Any]:
        problems = self.check(key, spec)
        if problems:
            raise EditorError("invalid", problems)
        _, specs = await self._draft(key)
        await self._store.write({**specs, key: spec})
        editor, _ = await self._editor()
        return await editor.message(key)

    async def save(self, key: str, spec: dict[str, Any]) -> dict[str, Any]:
        """Create, or change the draft of that name."""
        return await (self.update_draft if key in await self._store.read() else self.create)(key, spec)

    async def review(self, key: str, spec: dict[str, Any]) -> dict[str, Any]:
        """What Meta would refuse in a new template or a draft, without saving or sending anything."""
        problems = self.check(key, spec)
        if problems:
            return {"problems": problems, "warnings": []}
        entry = parse_custom(json.dumps({key: spec}))[key]
        found, warnings = review(draft_payload(entry), await self._client.templates_by_key(refresh=True))
        return {"problems": found, "warnings": warnings}

    async def submit(self, key: str) -> dict[str, Any]:
        """Send one draft to Meta. It stays a draft when SendPulse refuses it."""
        editor, specs = await self._draft(key)
        entry = parse_custom(json.dumps({key: specs[key]})).get(key)
        if entry is None:
            raise EditorError("invalid", self.check(key, specs[key]))
        payload = draft_payload(entry)
        problems, _ = review(payload, await self._client.templates_by_key())
        if problems:
            raise EditorError("invalid", problems)
        await self._client.create_template(payload)
        return await editor.message(key)

    # ------------------------------------------------------------------ deleting

    async def _delete(self, editor: WhatsAppEditor, name: str, language: str) -> None:
        live, rows, _ = await editor.state(refresh=True)
        key = editor.owners(rows).get((name, language))
        if key is None:
            raise EditorError("not_ours", ["This template belongs to another campaign on the same number"])
        blocked = editor.deletion(name, language, rows, live)["blocked"]
        if blocked:
            raise EditorError("unavailable" if blocked["code"] == "unknown" else "in_use", [BLOCKED[blocked["code"]]])
        assert live is not None
        template = live[(name, language)]
        provider_id = str(template.get("id") or "")
        if not provider_id:
            raise EditorError("unavailable", ["SendPulse returned no id for this template"])
        # Recorded first: senders stop choosing it before it disappears from the bot.
        await self._versions.add_deletion(name=name, language=language, key=key, provider_id=provider_id,
                                          components=template.get("components"), actor=self._actor)
        try:
            await self._client.delete_template(provider_id)
        except SendPulseError:
            await self._versions.remove_deletion(name, language)
            raise
        logger.info("crm_whatsapp_template_deleted", extra={"template": name, "message_key": key})

    async def preview_message(self, key: str) -> dict[str, Any]:
        editor, _ = await self._editor()
        return await editor.message(key)

    async def preview_version(self, key: str, version: int) -> dict[str, Any]:
        """The template behind one version, and what deleting it would do."""
        editor, _ = await self._editor()
        found = next((v for v in (await editor.message(key))["versions"] if v["version"] == version), None)
        if found is None:
            raise EditorError("not_found", [f"Version {version} does not exist"])
        return found

    async def delete_version(self, key: str, version: int) -> dict[str, Any]:
        found = await self.preview_version(key, version)
        editor, _ = await self._editor()
        await self._delete(editor, found["template"], found["language"])
        return await editor.message(key)

    async def delete_message(self, key: str) -> list[str]:
        """Remove a template written here: every text of it on the bot, then the message itself.
        Stopped halfway, it can simply be run again."""
        editor, specs = await self._editor()
        if key not in specs or key in CATALOG:
            raise EditorError("not_found", [f"{key} is not a template written here"])
        # A spec broken by hand has no message to show; it can still be removed.
        templates: list[tuple[str, str]] = []
        if key in parse_custom(json.dumps(specs)):
            live, _, _ = await editor.state(refresh=True)
            message = await editor.message(key)
            if live is None or message["uses"] is None:
                raise EditorError("unavailable", [BLOCKED["unknown"]])
            if message["uses"]:
                names = "، ".join(dict.fromkeys(use["name"]["ar"] for use in message["uses"]))
                raise EditorError("in_use", [f"This template is used in: {names}"])
            templates = list(dict.fromkeys(
                (v["template"], v["language"]) for v in message["versions"] if (v["template"], v["language"]) in live))
        for name, language in templates:
            await self._delete(editor, name, language)
        specs = await self._store.read()
        specs.pop(key, None)
        await self._store.write(specs)
        return [name for name, _ in templates]
