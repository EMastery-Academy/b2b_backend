"""Editing the text of WhatsApp messages.

Meta never changes an approved template, so saving a new text creates a new template and submits it
for approval. Nothing is switched by hand: a send walks ``candidates`` (newest saved version first,
then the built-in text) and takes the first one Meta approved. Until a new text is approved, or if
Meta rejects it, customers keep getting the previous one.

Staff write variables by name (``{first_name}``); Meta's numbered ``{{1}}`` stay inside.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from app.core.errors import DomainError
from app.modules.sales.domain.automation_matrix import ALL_ROWS
from app.modules.sales.domain.whatsapp_review import review
from app.modules.sales.domain.whatsapp_catalog import (
    ALIASES,
    CATALOG,
    SAMPLE_VALUES,
    TemplateNotUsable,
    WhatsAppTemplate,
    check_body,
    check_template,
    draft_payload,
    resolve,
)

KEPT_VERSIONS = 5  # a send looks at this many saved texts before the built-in one
ALWAYS = ("first_name", "rep_name", "company")
MEETING = ("meeting_date", "meeting_time", "meeting_link")
# Sent by the journeys outside the timed rows (a moved or cancelled meeting, an unanswered call).
EVENT_MESSAGES = {"meeting_moved": "booked", "sa_meeting_cancelled": "cancelled", "sa_no_answer": "no_answer"}
_NAMED = re.compile(r"\{([a-z][a-z_]*(?::[a-z0-9_]+)?)\}")
_NUMBERED = re.compile(r"\{\{(\d+)\}\}")


class EditorError(DomainError):
    """``problems``: sentences the editor shows next to the text."""

    def __init__(self, code: str, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.code = code  # not_found | invalid | unchanged | conflict | in_use | not_ours | unavailable
        self.problems = problems


def to_named(body: str, params: Iterable[str]) -> str:
    names = list(params)
    return _NUMBERED.sub(lambda m: f"{{{names[int(m[1]) - 1]}}}" if 0 < int(m[1]) <= len(names) else m[0], body)


def from_named(body: str) -> tuple[str, list[str]]:
    """``هلا {first_name}`` -> (``هلا {{1}}``, ["first_name"]). Each use gets its own number."""
    params: list[str] = []

    def number(match: re.Match[str]) -> str:
        params.append(match[1])
        return f"{{{{{len(params)}}}}}"

    return _NAMED.sub(number, body), params


def variables_for(entry: WhatsAppTemplate, links: dict[str, str]) -> list[str]:
    """What this message may use: only values that exist when it is sent."""
    names = list(ALWAYS)
    if any(name.startswith("meeting_") for name in entry.body_params):
        names += MEETING
    return list(dict.fromkeys([*names, *entry.body_params, *(f"link:{name}" for name in links)]))


def as_template(row: dict[str, Any], base: WhatsAppTemplate) -> WhatsAppTemplate:
    """A saved text is the base message with another body: header, footer and buttons stay."""
    return replace(
        base, name=row["template_name"], language=row["language"], category=row["category"],
        body_params=tuple(row["params"]), draft=row["body"], header_image=False,
        examples=tuple(SAMPLE_VALUES.get(name, SAMPLE_VALUES["link"]) for name in row["params"]))


def candidates(entry: WhatsAppTemplate, rows: list[dict[str, Any]]) -> list[WhatsAppTemplate]:
    """The texts to try for one message, best first. ``rows``: its saved versions, newest first."""
    return [*(as_template(row, entry) for row in rows[:KEPT_VERSIONS]), entry]


def usable(entry: WhatsAppTemplate, live: dict[str, Any] | None) -> bool:
    try:
        check_template(entry, live)
    except TemplateNotUsable:
        return False
    return True


Live = dict[tuple[str, str], dict[str, Any]]
Rows = dict[str, list[dict[str, Any]]]


class WhatsAppEditor:
    """``uses``: what sends each message (application/whatsapp_usage.py). None = could not be read, and
    then nothing may be deleted."""

    def __init__(self, versions: Any, client: Any, *, overrides: dict, custom: dict, links: dict[str, str],
                 uses: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self._uses = uses
        self._versions = versions  # WhatsAppVersionRepository
        self._client = client  # SendPulseClient, or None to list without Meta's status
        self._overrides, self._custom, self._links = overrides, custom, links

    def _entry(self, key: str) -> WhatsAppTemplate:
        entry = None if key in ALIASES else resolve(key, self._overrides, self._custom)
        if entry is None:
            raise EditorError("not_found", [f"{key} is not a WhatsApp message"])
        return entry

    async def state(self, *, refresh: bool = False) -> tuple[Live | None, Rows, dict[tuple[str, str], str]]:
        """(the bot's templates without the deleted ones, saved texts per message, deleted templates)."""
        deleted = await self._versions.deletions()
        live = await self._client.templates_by_key(refresh=refresh) if self._client else None
        if live is not None:
            live = {key: value for key, value in live.items() if key not in deleted}
        rows: Rows = {}
        for row in await self._versions.list():
            rows.setdefault(row["message_key"], []).append(row)
        return live, rows, deleted

    async def messages(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        live, rows, deleted = await self.state(refresh=refresh)
        return [self._view(self._entry(key), rows, live, deleted) for key in [*CATALOG, *self._custom]]

    async def other_templates(self) -> list[dict[str, Any]]:
        """Templates on the same number that belong to other campaigns: shown, never changed."""
        live, rows, _ = await self.state()
        ours = self.owners(rows)
        return [{"template": name, "language": language, "status": str(row.get("status") or "UNKNOWN").upper(),
                 "category": row.get("category"), "text": _live_body(row) or None}
                for (name, language), row in sorted((live or {}).items()) if (name, language) not in ours]

    async def message(self, key: str) -> dict[str, Any]:
        entry = self._entry(key)
        live, rows, deleted = await self.state()
        return self._view(entry, rows, live, deleted)

    # ------------------------------------------------------------------ what a deletion would change

    def _sent(self, key: str, rows: Rows, live: Live) -> tuple[str, int, WhatsAppTemplate] | None:
        """What a send of ``key`` uses now: (message, version, template). Same order as the sender:
        newest saved text first, the built-in one, then the message it falls back to."""
        entry: WhatsAppTemplate | None = self._entry(key)
        while entry is not None:
            saved = rows.get(entry.key, [])
            numbers = [*(row["version"] for row in saved[:KEPT_VERSIONS]), 0]
            for number, item in zip(numbers, candidates(entry, saved), strict=True):
                if usable(item, live.get((item.name, item.language))):
                    return entry.key, number, item
            entry = resolve(entry.fallback, self._overrides, self._custom) if entry.fallback else None
        return None

    def owners(self, rows: Rows) -> dict[tuple[str, str], str]:
        """Every template that is ours -> its message. Anything else on the bot belongs to another campaign."""
        found: dict[tuple[str, str], str] = {}
        for key in [*CATALOG, *self._custom]:
            entry = self._entry(key)
            found.setdefault((entry.name, entry.language), key)
        for key, saved in rows.items():
            for row in saved:
                found.setdefault((row["template_name"], row["language"]), key)
        return found

    def deletion(self, name: str, language: str, rows: Rows, live: Live | None) -> dict[str, Any]:
        """``blocked``: why this template may not be deleted (None = it may), ``replacement``: what the
        message gets instead when it is the one sent now."""
        template = (name, language)

        def no(code: str, **more: Any) -> dict[str, Any]:
            return {"blocked": {"code": code, "uses": [], **more}, "replacement": None}

        if live is None or self._uses is None:
            return no("unknown")
        if template not in live:
            return no("not_on_bot")
        if any(other == name and code != language for other, code in live):
            return no("other_language")  # Meta deletes by name: the other language would go too
        after = {key: value for key, value in live.items() if key != template}
        replacement = None
        for key in [*CATALOG, *self._custom]:
            now = self._sent(key, rows, live)
            if now is None or (now[2].name, now[2].language) != template:
                continue
            then = self._sent(key, rows, after)
            if then is None and self._uses.get(key):
                return no("last_text", message=key, uses=self._uses[key])
            if then is not None:
                replacement = {"message": then[0], "version": then[1]}
        return {"blocked": None, "replacement": replacement}

    def _view(self, entry: WhatsAppTemplate, all_rows: Rows, live: Live | None,
              deleted: dict[tuple[str, str], str]) -> dict[str, Any]:
        rows = all_rows.get(entry.key, [])

        def status(name: str, language: str) -> str | None:
            if (name, language) in deleted:
                return "DELETED"
            found = (live or {}).get((name, language))
            return str(found.get("status") or "UNKNOWN").upper() if found else None

        def reason(name: str, language: str) -> str | None:
            found = (live or {}).get((name, language)) or {}
            return found.get("rejected_reason") if str(found.get("rejected_reason") or "NONE") != "NONE" else None

        built_in = entry.draft or _live_body((live or {}).get((entry.name, entry.language)))
        versions = [
            {"version": row["version"], "template": row["template_name"], "language": row["language"],
             "text": to_named(row["body"], row["params"]),
             "status": status(row["template_name"], row["language"]), "reason": reason(row["template_name"], row["language"]),
             "restored_from": row["restored_from"], "created_by": row["created_by"],
             "created_at": _iso(row["created_at"]),
             **self._deletion_fields(row["template_name"], row["language"], all_rows, live)}
            for row in rows]
        versions.append({
            "version": 0, "template": entry.name, "language": entry.language, "text": to_named(built_in, entry.body_params) if built_in else None,
            "status": status(entry.name, entry.language), "reason": reason(entry.name, entry.language),
            "restored_from": None, "created_by": None, "created_at": None,
            **self._deletion_fields(entry.name, entry.language, all_rows, live)})
        sending = None
        if live is not None:
            for number, item in zip([*(r["version"] for r in rows[:KEPT_VERSIONS]), 0], candidates(entry, rows), strict=True):
                if usable(item, live.get((item.name, item.language))):
                    sending = number
                    break
        used = list(dict.fromkeys(row.phase for row in ALL_ROWS if row.channel == "whatsapp" and row.message == entry.key))
        if entry.key in EVENT_MESSAGES:
            used.append(EVENT_MESSAGES[entry.key])
        uses = None if self._uses is None else self._uses.get(entry.key, [])
        # Written here but never submitted: still freely editable.
        draft = (entry.key in self._custom and live is not None and not rows
                 and status(entry.name, entry.language) is None)
        return {
            "key": entry.key, "custom": entry.key in self._custom, "used_in": used,
            # Meta's own category when it has one: it decides what each message costs.
            "category": str(((live or {}).get((entry.name, entry.language)) or {}).get("category") or entry.category),
            "uses": uses, "draft": draft, "can_remove": entry.key in self._custom and uses == [],
            "made_in_sendpulse": not entry.draft,
            "header": entry.header, "footer": entry.footer, "buttons": [dict(b) for b in entry.buttons],
            "variables": [{"name": name, "example": SAMPLE_VALUES.get(name, SAMPLE_VALUES["link"])}
                          for name in variables_for(entry, self._links)],
            "sending_version": sending, "versions": versions}

    def _deletion_fields(self, name: str, language: str, rows: Rows, live: Live | None) -> dict[str, Any]:
        out = self.deletion(name, language, rows, live)
        return {"can_delete": out["blocked"] is None, "delete_blocked_by": out["blocked"],
                "replacement": out["replacement"]}

    # ------------------------------------------------------------------ changes

    def check(self, key: str, text: str) -> tuple[str, list[str], list[str]]:
        """(numbered body, params, problems)."""
        entry = self._entry(key)
        body, params = from_named(text.strip())
        allowed = variables_for(entry, self._links)
        problems = [f"{{{name}}} cannot be used in this message" for name in dict.fromkeys(params) if name not in allowed]
        return body, params, problems + check_body(body, params)

    def _candidate(self, entry: WhatsAppTemplate, body: str, params: list[str], live: Live, *, name: str) -> WhatsAppTemplate:
        """The template a new text becomes. Meta moves some templates to another category (and bills them so):
        the new one asks for the category the current one really has."""
        now = str((live.get((entry.name, entry.language)) or {}).get("category") or "").upper()
        category = now if now in ("UTILITY", "MARKETING") else entry.category
        return as_template({"template_name": name, "language": entry.language, "category": category, "body": body,
                            "params": params}, entry)

    async def review(self, key: str, text: str) -> dict[str, Any]:
        """What Meta would refuse, without sending anything."""
        entry = self._entry(key)
        body, params, problems = self.check(key, text)
        if problems:
            return {"problems": problems, "warnings": []}
        live = await self._client.templates_by_key(refresh=True)
        found, warnings = review(draft_payload(self._candidate(entry, body, params, live, name=entry.name)), live)
        return {"problems": found, "warnings": warnings}

    async def save(self, key: str, text: str, *, actor: str | None) -> dict[str, Any]:
        """A new version, submitted to Meta. Nothing is stored when Meta's side refuses the submission."""
        entry = self._entry(key)
        body, params, problems = self.check(key, text)
        if problems:
            raise EditorError("invalid", problems)
        rows = await self._versions.list(key)
        newest = to_named(rows[0]["body"], rows[0]["params"]) if rows else to_named(entry.draft or "", entry.body_params)
        # A deleted text may be written again: it needs a new template.
        gone = bool(rows) and (rows[0]["template_name"], rows[0]["language"]) in await self._versions.deletions()
        if newest.strip() == text.strip() and not gone:
            raise EditorError("unchanged", ["The text is the same as the latest version"])
        live = await self._client.templates_by_key(refresh=True)
        version = (rows[0]["version"] if rows else 0) + 1
        name = self._free_name(key, version, {**live, **await self._versions.deletions()})
        template = self._candidate(entry, body, params, live, name=name)
        payload = draft_payload(template)
        problems, _ = review(payload, live)
        if problems:
            raise EditorError("invalid", problems)
        row = {"message_key": key, "version": version, "template_name": name, "language": entry.language,
               "category": template.category, "body": body, "params": params, "restored_from": None, "created_by": actor}
        await self._client.create_template(payload)
        await self._add(row)
        return await self.message(key)

    async def restore(self, key: str, version: int, *, actor: str | None) -> dict[str, Any]:
        """Use an older text again. Its template exists already, so there is no new approval."""
        entry = self._entry(key)
        rows = await self._versions.list(key)
        if not rows or rows[0]["version"] == version:
            raise EditorError("unchanged", ["This is the latest version already"])
        if version == 0:
            live = (await self._client.templates_by_key()).get((entry.name, entry.language))
            old = {"template_name": entry.name, "language": entry.language, "category": entry.category,
                   "body": entry.draft or _live_body(live), "params": list(entry.body_params)}
        else:
            old = next((row for row in rows if row["version"] == version), None)
        if old is None or not old["body"]:
            raise EditorError("not_found", [f"Version {version} does not exist"])
        if (old["template_name"], old["language"]) in await self._versions.deletions():
            raise EditorError("conflict", ["This text was deleted from WhatsApp: save it as a new text instead"])
        await self._add({
            "message_key": key, "version": rows[0]["version"] + 1, "restored_from": version, "created_by": actor,
            **{name: old[name] for name in ("template_name", "language", "category", "body", "params")}})
        return await self.message(key)

    async def _add(self, row: dict[str, Any]) -> None:
        from sqlalchemy.exc import IntegrityError

        try:
            await self._versions.add(row)
        except IntegrityError:
            raise EditorError("conflict", ["Somebody else saved this message at the same time: reload it"]) from None

    @staticmethod
    def _free_name(key: str, version: int, live: dict) -> str:
        """``sa_welcome_e1``; a name once used on the bot (even by a deleted row here) is never reused."""
        taken, name, extra = {name for name, _ in live}, f"{key}_e{version}", 1
        while name in taken:
            extra += 1
            name = f"{key}_e{version}_{extra}"
        return name


def _live_body(live: dict[str, Any] | None) -> str:
    body = next((c for c in (live or {}).get("components") or [] if str(c.get("type", "")).upper() == "BODY"), {})
    return str(body.get("text") or "")


def _iso(value: Any) -> str | None:
    return value.replace(tzinfo=UTC).isoformat() if isinstance(value, datetime) else value
