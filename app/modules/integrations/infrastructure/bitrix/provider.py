"""``CrmProvider`` for Bitrix24: translates the neutral model to the Bitrix REST dialect.

Wraps either ``BitrixCrmAdapter`` (live REST, with failover) or ``SimulatedBitrixAdapter``; both
speak raw Bitrix dicts. Everything Bitrix-specific lives here: ``STATUS_ID`` / ``STAGE_ID``,
``*_SEMANTIC_ID`` P/S/F, ``EMAIL``/``PHONE`` multi-fields, ``UF_CRM_*`` codes (from settings),
task bindings ``L_<id>`` / ``D_<id>``, activity owner type ids and the outbound webhook format.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import string
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from urllib.parse import parse_qsl

from app.modules.integrations.application.ports import RECORD_FIELDS
from app.modules.integrations.domain.conventions import ORIGINATOR_ID
from app.modules.integrations.domain.errors import CrmCapabilityUnavailable
from app.modules.integrations.domain.models import (
    CrmCapabilities,
    CrmEvent,
    CrmRecord,
    CrmUser,
    CustomField,
    EmailActivity,
    EndpointStatus,
    EntityKind,
    EntityRef,
    FieldSpec,
    LeadDraft,
    Pipeline,
    RecordChange,
    RecordChanges,
    Stage,
    StageGroup,
    StageSpec,
    TaskDraft,
)
from app.modules.integrations.infrastructure.bitrix.client import BitrixError

# Bitrix CRM entity type ids (crm.activity OWNER_TYPE_ID, COMMUNICATIONS ENTITY_TYPE_ID).
OWNER_TYPE = {EntityKind.LEAD: 1, EntityKind.DEAL: 2, EntityKind.CONTACT: 3}
BINDING_PREFIX = {EntityKind.LEAD: "L", EntityKind.DEAL: "D", EntityKind.CONTACT: "C"}
SEMANTIC_GROUP = {"S": StageGroup.WON, "F": StageGroup.LOST}
GROUP_SEMANTIC = {StageGroup.WON: "S", StageGroup.LOST: "F"}
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
FIELD_TYPES = {
    "string": "string", "url": "url", "boolean": "boolean", "datetime": "datetime", "integer": "integer", "double": "double",
}
# Bitrix answers these when the endpoint lacks the scope (e.g. the app proxy is crm-only).
SCOPE_ERRORS = frozenset({"insufficient_scope", "ACCESS_DENIED", "ERROR_METHOD_NOT_FOUND", "METHOD_NOT_FOUND"})

# CrmAdmin neutral field name -> Bitrix code (emails / phones / website are multi-fields, mapped apart).
ADMIN_FIELD_CODES = {
    "title": "TITLE", "first_name": "NAME", "last_name": "LAST_NAME", "company": "COMPANY_TITLE",
    "position": "POST", "comments": "COMMENTS", "assignee_id": "ASSIGNED_BY_ID", "source_id": "SOURCE_ID",
    "source_description": "SOURCE_DESCRIPTION", "amount": "OPPORTUNITY", "currency": "CURRENCY_ID",
    "country_code": "ADDRESS_COUNTRY_CODE", "contact_id": "CONTACT_ID",
}
# Moved only through their own tools (stage moves, pipeline moves) or owned by the backend.
ADMIN_NEVER_WRITE = frozenset({"STATUS_ID", "STAGE_ID", "CATEGORY_ID", "ORIGINATOR_ID", "ORIGIN_ID", "LEAD_ID", "ID"})
_STAGE_ALPHABET = string.ascii_uppercase + string.digits

EVENT_ACTIONS = {
    "ONCRMLEADADD": (EntityKind.LEAD, "created"),
    "ONCRMLEADUPDATE": (EntityKind.LEAD, "updated"),
    "ONCRMLEADDELETE": (EntityKind.LEAD, "deleted"),
    "ONCRMDEALADD": (EntityKind.DEAL, "created"),
    "ONCRMDEALUPDATE": (EntityKind.DEAL, "updated"),
    "ONCRMDEALDELETE": (EntityKind.DEAL, "deleted"),
    "ONCRMDEALMOVETOCATEGORY": (EntityKind.DEAL, "updated"),
    "ONCRMCONTACTUPDATE": (EntityKind.CONTACT, "updated"),
}


class BitrixDialect(Protocol):
    """The raw surface shared by ``BitrixCrmAdapter`` and ``SimulatedBitrixAdapter``."""

    async def find_lead_by_origin(self, origin_id: str, originator: str = ...) -> int | None: ...
    async def add_lead(self, fields: dict[str, Any]) -> int: ...
    async def get_lead(self, lead_id: int) -> dict[str, Any] | None: ...
    async def update_lead(self, lead_id: int, fields: dict[str, Any]) -> None: ...
    async def get_deal(self, deal_id: int) -> dict[str, Any] | None: ...
    async def update_deal(self, deal_id: int, fields: dict[str, Any]) -> None: ...
    async def deals_for_lead(self, lead_id: int) -> list[dict[str, Any]]: ...
    async def get_contact(self, contact_id: int) -> dict[str, Any] | None: ...
    async def list_deals(self, *, category_id: int | None, stages: list[str], limit: int = 50) -> list[dict[str, Any]]: ...
    async def get_user(self, user_id: int) -> dict[str, Any] | None: ...
    async def find_duplicates(self, *, emails: list[str], phones: list[str]) -> dict[str, list[int]]: ...
    async def add_task(
        self, *, title: str, description: str, responsible_id: int, deadline_iso: str, bindings: list[str]
    ) -> int: ...
    async def add_comment(self, *, entity_type: str, entity_id: int, text: str) -> int: ...
    async def find_activity_by_origin(self, origin_id: str) -> int | None: ...
    async def send_email_activity(self, **kwargs: Any) -> int: ...
    async def list_statuses(self, entity_id: str) -> list[dict[str, Any]]: ...
    async def add_status(self, fields: dict[str, Any]) -> int: ...
    async def list_userfields(self, entity: str) -> list[dict[str, Any]]: ...
    async def add_userfield(self, entity: str, fields: dict[str, Any]) -> int: ...
    async def list_deal_categories(self) -> list[dict[str, Any]]: ...
    async def modified_since(self, entity: str, since_iso: str | None) -> list[dict[str, Any]]: ...


FIELD_SETTINGS = {
    CustomField.MEETING_AT: "crm_lead_meeting_field",
    CustomField.DEAL_MEETING_AT: "crm_meeting_field",
    CustomField.MEETING_LINK: "crm_meeting_link_field",
    CustomField.TAGS: "crm_tags_field",
    CustomField.REPLIED: "crm_replied_field",
    CustomField.PROPOSAL_URL: "crm_proposal_url_field",
    CustomField.LOSS_REASON: "crm_loss_reason_field",
    CustomField.PARTNER_LOGO: "crm_partner_logo_field",
    CustomField.OFFER_USERS: "crm_offer_users_field",
    CustomField.OFFER_YEARS: "crm_offer_years_field",
    CustomField.OFFER_DISCOUNT: "crm_offer_discount_field",
    CustomField.OFFER_URL: "crm_offer_url_field",
    CustomField.ONBOARDING_URL: "crm_onboarding_url_field",
    CustomField.NEEDS_URL: "crm_needs_url_field",
}

# Fields whose Bitrix code differs on deals. Empty setting = the same code as on leads.
DEAL_FIELD_SETTINGS = {CustomField.MEETING_LINK: "crm_deal_meeting_link_field"}


def field_map_from_settings(settings: Any, names: Mapping[CustomField, str] = FIELD_SETTINGS) -> dict[CustomField, str]:
    """Neutral custom field -> Bitrix ``UF_CRM_*`` code, from the CRM_*_FIELD settings."""
    pairs = {key: getattr(settings, name, None) for key, name in names.items()}
    return {key: code for key, code in pairs.items() if code}


def known_users_from_settings(settings: Any) -> dict[str, dict[str, Any]]:
    try:
        users = json.loads(getattr(settings, "crm_users", None) or "{}")
    except ValueError:
        return {}
    return {str(key): value for key, value in users.items() if isinstance(value, dict)} if isinstance(users, dict) else {}


# ----------------------------------------------------------------------------- value helpers


def _int_id(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"not a Bitrix id: {value!r}") from exc


def _str_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _id_or_none(value: Any) -> str | None:
    text = _str_or_none(value)
    return text if text and text not in {"0"} else None


def _multi_values(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        return (value,)
    out: list[str] = []
    for item in value:
        text = _str_or_none(item.get("VALUE") if isinstance(item, Mapping) else item)
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _multi_field(values: Sequence[str], value_type: str) -> list[dict[str, str]]:
    return [{"VALUE": value, "VALUE_TYPE": value_type} for value in values if value]


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = _str_or_none(value)
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _decimal(value: Any) -> Decimal | None:
    text = _str_or_none(value)
    if text is None:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _bitrix_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bool):
        return "Y" if value else "N"
    if isinstance(value, tuple):
        return list(value)
    return value


def _is_true(value: Any) -> bool:
    return str(value).strip().upper() in {"Y", "1", "TRUE", "YES"}


def _deal_status_entity(pipeline: str | None) -> str:
    return "DEAL_STAGE" if not pipeline or str(pipeline) == "0" else f"DEAL_STAGE_{pipeline}"


def _normalized(name: Any) -> str:
    return " ".join(str(name or "").split()).casefold()


# ----------------------------------------------------------------------------- the provider


class BitrixCrmProvider:
    name = "bitrix"

    def __init__(
        self,
        dialect: BitrixDialect,
        *,
        field_map: Mapping[CustomField, str] | None = None,
        deal_field_map: Mapping[CustomField, str] | None = None,
        outbound_token: str | None = None,
        domain: str | None = None,
        known_users: Mapping[str, Mapping[str, Any]] | None = None,
        name: str = "bitrix",
    ) -> None:
        self._crm = dialect
        self._fields: dict[CustomField, str] = dict(field_map or {})
        self._deal_fields: dict[CustomField, str] = {**self._fields, **(deal_field_map or {})}
        self._outbound_token = outbound_token or ""
        self._domain = (domain or "").lower()
        self._known_users = dict(known_users or {})
        self.name = name
        self.capabilities = CrmCapabilities(
            rep_mailbox_email=True,
            webhooks=True,
            duplicate_search=True,
            custom_stages=True,
            custom_fields=True,
            tasks=True,
        )

    @property
    def dialect(self) -> BitrixDialect:
        """The raw Bitrix adapter, for Bitrix-only admin tools (simulator, process templates)."""
        return self._crm

    # ------------------------------------------------------------------ mapping

    def _fields_for(self, kind: EntityKind) -> dict[CustomField, str]:
        return self._deal_fields if kind == EntityKind.DEAL else self._fields

    def _record(self, kind: EntityKind, raw: Mapping[str, Any]) -> CrmRecord:
        status_key, semantic_key = ("STATUS_ID", "STATUS_SEMANTIC_ID") if kind == EntityKind.LEAD else (
            "STAGE_ID",
            "STAGE_SEMANTIC_ID",
        )
        custom = {key.value: raw[code] for key, code in self._fields_for(kind).items()
                  if code in raw and raw[code] not in (None, "")}
        utm = {key: str(raw[key.upper()]) for key in UTM_KEYS if _str_or_none(raw.get(key.upper()))}
        return CrmRecord(
            ref=EntityRef(kind, str(raw.get("ID"))),
            title=_str_or_none(raw.get("TITLE")),
            first_name=_str_or_none(raw.get("NAME")),
            last_name=_str_or_none(raw.get("LAST_NAME")),
            company=_str_or_none(raw.get("COMPANY_TITLE")),
            position=_str_or_none(raw.get("POST")),
            emails=_multi_values(raw.get("EMAIL")),
            phones=_multi_values(raw.get("PHONE")),
            website=next(iter(_multi_values(raw.get("WEB"))), None),
            country_code=_str_or_none(raw.get("ADDRESS_COUNTRY_CODE")),
            status=_str_or_none(raw.get(status_key)),
            stage_group=SEMANTIC_GROUP.get(str(raw.get(semantic_key) or ""), StageGroup.OPEN),
            pipeline=_str_or_none(raw.get("CATEGORY_ID")) if kind == EntityKind.DEAL else None,
            assignee_id=_id_or_none(raw.get("ASSIGNED_BY_ID")),
            contact_id=_id_or_none(raw.get("CONTACT_ID")),
            lead_id=_id_or_none(raw.get("LEAD_ID")),
            origin_id=_str_or_none(raw.get("ORIGIN_ID")),
            originator=_str_or_none(raw.get("ORIGINATOR_ID")),
            source_description=_str_or_none(raw.get("SOURCE_DESCRIPTION")),
            utm=utm,
            amount=_decimal(raw.get("OPPORTUNITY")),
            currency=_str_or_none(raw.get("CURRENCY_ID")),
            comments=_str_or_none(raw.get("COMMENTS")),
            created_at=_parse_dt(raw.get("DATE_CREATE")),
            modified_at=_parse_dt(raw.get("DATE_MODIFY")),
            stage_changed_at=_parse_dt(raw.get("MOVED_TIME")),
            custom=custom,
            raw=dict(raw),
        )

    def _custom_fields(self, kind: EntityKind, values: Mapping[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key, value in values.items():
            code = self._fields_for(kind).get(CustomField(key))
            if code is None:
                continue  # not configured on this portal: skip, as the B2C activities did
            fields[code] = _bitrix_value(value)
        return fields

    def _lead_fields(self, draft: LeadDraft) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "TITLE": draft.title,
            "NAME": draft.first_name,
            "SOURCE_ID": "WEB",
            "ORIGINATOR_ID": draft.originator or ORIGINATOR_ID,
        }
        optional = {
            "LAST_NAME": draft.last_name,
            "COMPANY_TITLE": draft.company,
            "POST": draft.position,
            "COMMENTS": draft.comments,
            "SOURCE_DESCRIPTION": draft.source_description,
            "ORIGIN_ID": draft.origin_id,
            "ADDRESS_COUNTRY": draft.country_name,
            "ADDRESS_COUNTRY_CODE": draft.country_code,
        }
        fields.update({key: value for key, value in optional.items() if value})
        if draft.emails:
            fields["EMAIL"] = _multi_field(draft.emails, "WORK")
        if draft.phones:
            fields["PHONE"] = _multi_field(draft.phones, "WORK")
        if draft.website:
            fields["WEB"] = _multi_field([draft.website], "OTHER")
        if draft.assignee_id:
            fields["ASSIGNED_BY_ID"] = _int_id(draft.assignee_id)
        for key in UTM_KEYS:
            value = draft.utm.get(key)
            if value:
                fields[key.upper()] = str(value)[:200]
        fields.update(self._custom_fields(EntityKind.LEAD, draft.custom))
        fields.update({key: _bitrix_value(value) for key, value in draft.extra.items() if value not in (None, "")})
        return fields

    # ------------------------------------------------------------------ records

    async def find_by_origin(self, kind: EntityKind, origin_id: str, *, originator: str = ORIGINATOR_ID) -> str | None:
        if kind != EntityKind.LEAD:
            raise ValueError("Bitrix origin lookup is supported for leads only")
        found = await self._crm.find_lead_by_origin(origin_id, originator)
        return str(found) if found else None

    async def create_lead(self, draft: LeadDraft) -> str:
        return str(await self._crm.add_lead(self._lead_fields(draft)))

    async def get(self, ref: EntityRef) -> CrmRecord | None:
        entity_id = _int_id(ref.id)
        if ref.kind == EntityKind.LEAD:
            raw = await self._crm.get_lead(entity_id)
        elif ref.kind == EntityKind.DEAL:
            raw = await self._crm.get_deal(entity_id)
        else:
            raw = await self._crm.get_contact(entity_id)
        return self._record(ref.kind, raw) if raw else None

    async def update(self, ref: EntityRef, changes: RecordChanges) -> None:
        fields: dict[str, Any] = {}
        if changes.status is not None:
            fields["STATUS_ID" if ref.kind == EntityKind.LEAD else "STAGE_ID"] = changes.status
        if changes.assignee_id is not None:
            fields["ASSIGNED_BY_ID"] = _int_id(changes.assignee_id)
        if changes.comments is not None:
            fields["COMMENTS"] = changes.comments
        fields.update(self._custom_fields(ref.kind, changes.custom))
        if not fields:
            return
        entity_id = _int_id(ref.id)
        if ref.kind == EntityKind.LEAD:
            await self._crm.update_lead(entity_id, fields)
        elif ref.kind == EntityKind.DEAL:
            await self._crm.update_deal(entity_id, fields)
        else:
            raise ValueError("contacts are read-only through this provider")

    async def deals_for_lead(self, lead_id: str) -> list[CrmRecord]:
        rows = await self._crm.deals_for_lead(_int_id(lead_id))
        return [self._record(EntityKind.DEAL, {**row, "LEAD_ID": row.get("LEAD_ID") or lead_id}) for row in rows]

    async def list_deals(self, *, pipeline: str | None, statuses: Sequence[str], limit: int = 50) -> list[CrmRecord]:
        category = int(pipeline) if pipeline not in (None, "") and str(pipeline).isdigit() else None
        rows = await self._crm.list_deals(category_id=category, stages=[str(s) for s in statuses], limit=limit)
        return [self._record(EntityKind.DEAL, row) for row in rows]

    async def find_duplicates(self, *, emails: Sequence[str], phones: Sequence[str]) -> dict[EntityKind, list[str]]:
        raw = await self._crm.find_duplicates(emails=[e for e in emails if e], phones=[p for p in phones if p])
        found: dict[EntityKind, list[str]] = {}
        for entity, ids in (raw or {}).items():
            try:
                kind = EntityKind(str(entity).lower())
            except ValueError:
                continue  # COMPANY and others are not modelled
            found[kind] = [str(item) for item in ids]
        return found

    async def changed_since(self, kind: EntityKind, since: datetime | None) -> list[RecordChange]:
        if kind == EntityKind.CONTACT:
            raise ValueError("change polling is supported for leads and deals")
        rows = await self._crm.modified_since(kind.value, since.isoformat() if since else None)
        status_key = "STATUS_ID" if kind == EntityKind.LEAD else "STAGE_ID"
        return [
            RecordChange(
                ref=EntityRef(kind, str(row.get("ID"))),
                status=_str_or_none(row.get(status_key)),
                modified_at=_parse_dt(row.get("DATE_MODIFY")),
                pipeline=_str_or_none(row.get("CATEGORY_ID")) if kind == EntityKind.DEAL else None,
                lead_id=_id_or_none(row.get("LEAD_ID")),
                originator=_str_or_none(row.get("ORIGINATOR_ID")),
                source_description=_str_or_none(row.get("SOURCE_DESCRIPTION")),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------ people and activity

    async def get_user(self, user_id: str) -> CrmUser | None:
        raw: Mapping[str, Any] | None = None
        try:
            raw = await self._crm.get_user(_int_id(user_id))
        except BitrixError:
            raw = None  # the app proxy has the crm scope only: fall back to CRM_USERS
        if not raw:
            known = self._known_users.get(str(user_id))
            if not known:
                return None
            raw = {"ID": str(user_id), "ACTIVE": True, **known}
        name = " ".join(part for part in (raw.get("NAME"), raw.get("LAST_NAME")) if part).strip()
        active = raw.get("ACTIVE", True)
        return CrmUser(
            id=str(raw.get("ID") or user_id),
            name=name,
            email=_str_or_none(raw.get("EMAIL")),
            phone=_str_or_none(raw.get("PERSONAL_MOBILE")) or _str_or_none(raw.get("WORK_PHONE")),
            active=active if isinstance(active, bool) else _is_true(active),
        )

    async def add_task(self, task: TaskDraft) -> str:
        bindings = [f"{BINDING_PREFIX[ref.kind]}_{ref.id}" for ref in task.links]
        try:
            task_id = await self._crm.add_task(
                title=task.title,
                description=task.description,
                responsible_id=_int_id(task.assignee_id),
                deadline_iso=task.deadline.isoformat(),
                bindings=bindings,
            )
        except BitrixError as exc:
            if exc.code in SCOPE_ERRORS:
                raise CrmCapabilityUnavailable(f"tasks unavailable: {exc.code}", code=exc.code) from None
            raise
        return str(task_id)

    async def add_note(self, ref: EntityRef, text: str) -> str:
        return str(await self._crm.add_comment(entity_type=ref.kind.value, entity_id=_int_id(ref.id), text=text))

    async def find_email_by_origin(self, origin_id: str) -> str | None:
        found = await self._crm.find_activity_by_origin(origin_id)
        return str(found) if found else None

    async def send_email(self, email: EmailActivity) -> str:
        """Bitrix sends from the rep's connected mailbox as a side effect of a completed outgoing
        email activity. Never retried; on failure the caller looks it up by ``origin_id``."""
        if email.ref.kind == EntityKind.LEAD:
            owner = email.ref
            communication_ref = email.ref
        elif email.ref.kind == EntityKind.DEAL:
            contact_id = email.contact_id
            if not contact_id:
                deal = await self.get(email.ref)
                contact_id = deal.contact_id if deal else None
            if not contact_id:
                raise ValueError("deal_without_contact")
            owner = email.ref
            communication_ref = EntityRef(EntityKind.CONTACT, contact_id)
        else:
            raise ValueError("email activities attach to leads or deals")
        return str(
            await self._crm.send_email_activity(
                owner_type_id=OWNER_TYPE[owner.kind],
                owner_id=_int_id(owner.id),
                communication={
                    "VALUE": email.to_email,
                    "ENTITY_ID": _int_id(communication_ref.id),
                    "ENTITY_TYPE_ID": OWNER_TYPE[communication_ref.kind],
                    "TYPE_ID": "EMAIL",
                },
                responsible_id=_int_id(email.from_user_id),
                message_from=email.from_address,
                subject=email.subject,
                html=email.html,
                origin_id=email.origin_id,
            )
        )

    # ------------------------------------------------------------------ configuration

    async def list_pipelines(self) -> list[Pipeline]:
        rows = await self._crm.list_deal_categories()
        return [Pipeline(id=str(row.get("id")), name=str(row.get("name") or "")) for row in rows]

    async def list_stages(self, kind: EntityKind, pipeline: str | None = None) -> list[Stage]:
        if kind == EntityKind.CONTACT:
            return []
        entity_id = "STATUS" if kind == EntityKind.LEAD else _deal_status_entity(pipeline)
        rows = await self._crm.list_statuses(entity_id)
        stages = [
            Stage(
                id=str(row.get("STATUS_ID")),
                name=str(row.get("NAME") or ""),
                sort=int(row.get("SORT") or 0),
                group=SEMANTIC_GROUP.get(str(row.get("SEMANTICS") or ""), StageGroup.OPEN),
                pipeline=None if kind == EntityKind.LEAD else str(pipeline or "0"),
            )
            for row in rows
        ]
        return sorted(stages, key=lambda stage: stage.sort)

    async def ensure_stage(self, kind: EntityKind, spec: StageSpec) -> bool:
        """Create the stage unless one with the same id or name exists. True when created.

        Deal stages outside the default pipeline carry Bitrix's ``C<category>:`` prefix."""
        if kind == EntityKind.CONTACT:
            raise ValueError("contacts have no stages")
        pipeline = spec.pipeline if kind == EntityKind.DEAL else None
        wanted = spec.id
        if kind == EntityKind.DEAL and pipeline and str(pipeline) != "0" and ":" not in wanted:
            wanted = f"C{pipeline}:{wanted}"
        existing = await self.list_stages(kind, pipeline)
        if any(stage.id == wanted or _normalized(stage.name) == _normalized(spec.name) for stage in existing):
            return False
        fields: dict[str, Any] = {
            "ENTITY_ID": "STATUS" if kind == EntityKind.LEAD else _deal_status_entity(pipeline),
            "STATUS_ID": wanted,
            "NAME": spec.name,
            "SORT": spec.sort,
        }
        if spec.color:
            fields["COLOR"] = spec.color
        if spec.group in GROUP_SEMANTIC:
            fields["SEMANTICS"] = GROUP_SEMANTIC[spec.group]
        await self._crm.add_status(fields)
        return True

    # ------------------------------------------------------------------ admin (CrmAdmin)

    def _admin_dialect(self, method: str) -> Any:
        call = getattr(self._crm, method, None)
        if not callable(call):
            raise CrmCapabilityUnavailable(f"this Bitrix endpoint cannot {method}")
        return call

    async def _admin_call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await self._admin_dialect(method)(*args, **kwargs)
        except BitrixError as exc:
            if exc.code in SCOPE_ERRORS:
                raise CrmCapabilityUnavailable(
                    f"Bitrix refused {exc.method}: {exc.code}. The inbound webhook needs the crm scope "
                    "and an administrator user for stage and pipeline changes", code=exc.code) from None
            raise

    async def field_schema(self, kind: EntityKind) -> list[dict[str, Any]]:
        """Every field of the entity: Bitrix code, the neutral name when there is one, type, writable."""
        raw = await self._admin_call("entity_fields", kind.value)
        neutral = {code: name for name, code in ADMIN_FIELD_CODES.items()}
        neutral.update({"EMAIL": "emails", "PHONE": "phones", "WEB": "website"})
        custom = {code: key.value for key, code in self._fields_for(kind).items()}
        out = []
        for code, spec in (raw or {}).items():
            if not isinstance(spec, Mapping):
                continue
            title = spec.get("formLabel") or spec.get("listLabel") or spec.get("title") or code
            out.append({
                "code": code,
                "name": custom.get(code) or (neutral.get(code) if neutral.get(code) in RECORD_FIELDS[kind.value] else None),
                "title": str(title),
                "type": str(spec.get("type") or ""),
                "writable": not _is_true(spec.get("isReadOnly")) and code not in ADMIN_NEVER_WRITE,
                "multiple": _is_true(spec.get("isMultiple")),
            })
        return out

    async def _writable_codes(self, kind: EntityKind) -> set[str]:
        return {item["code"] for item in await self.field_schema(kind) if item["writable"]}

    async def _admin_fields(self, kind: EntityKind, fields: Mapping[str, Any], *,
                            current: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Neutral names (``RECORD_FIELDS``), ``CustomField`` keys and writable raw ``UF_CRM_*`` codes →
        Bitrix fields. Emails/phones replace the record's list (Bitrix item ids reused or cleared)."""
        allowed = RECORD_FIELDS[kind.value]
        out: dict[str, Any] = {}
        raw_codes = [key for key in fields if str(key).startswith("UF_CRM_")]
        writable = await self._writable_codes(kind) if raw_codes else set()
        for key, value in fields.items():
            if key in ("emails", "phones") and key in allowed:
                code, value_type = ("EMAIL", "WORK") if key == "emails" else ("PHONE", "WORK")
                values = [str(v).strip() for v in (value or []) if str(v).strip()]
                existing = list((current or {}).get(code) or [])
                items: list[dict[str, Any]] = []
                for index, item in enumerate(existing):
                    item_id = item.get("ID") if isinstance(item, Mapping) else None
                    if item_id:
                        items.append({"ID": item_id, "VALUE": values[index] if index < len(values) else ""})
                items += [{"VALUE": v, "VALUE_TYPE": value_type} for v in values[len(items):]]
                out[code] = items
            elif key == "website" and key in allowed:
                out["WEB"] = _multi_field([str(value)], "OTHER") if value else []
            elif key in allowed and key in ADMIN_FIELD_CODES:
                code = ADMIN_FIELD_CODES[key]
                if key in ("assignee_id", "contact_id"):
                    out[code] = _int_id(str(value))
                else:
                    out[code] = _bitrix_value(value)
            elif key in {item.value for item in CustomField}:
                code = self._fields_for(kind).get(CustomField(key))
                if code is None:
                    raise ValueError(f"{key} has no Bitrix field configured on this portal")
                out[code] = _bitrix_value(value)
            elif key in raw_codes:
                if key not in writable:
                    raise ValueError(f"{key} is not a writable {kind.value} field in Bitrix")
                out[key] = _bitrix_value(value)
            else:
                names = ", ".join(sorted(allowed))
                raise ValueError(f"{key!r} cannot be set on a {kind.value}. Use: {names}, a custom field or a UF_CRM_ code")
        return out

    async def update_fields(self, ref: EntityRef, fields: Mapping[str, Any]) -> list[str]:
        if not fields:
            return []
        entity_id = _int_id(ref.id)
        current: Mapping[str, Any] | None = None
        if any(key in fields for key in ("emails", "phones")):
            record = await self.get(ref)
            current = record.raw if record else None
        payload = await self._admin_fields(ref.kind, fields, current=current)
        if ref.kind == EntityKind.LEAD:
            await self._crm.update_lead(entity_id, payload)
        elif ref.kind == EntityKind.DEAL:
            await self._crm.update_deal(entity_id, payload)
        else:
            await self._admin_call("update_contact", entity_id, payload)
        return sorted(payload)

    async def create_contact(self, fields: Mapping[str, Any]) -> str:
        payload = await self._admin_fields(EntityKind.CONTACT, fields)
        payload.setdefault("SOURCE_ID", "WEB")
        payload["ORIGINATOR_ID"] = ORIGINATOR_ID
        return str(await self._admin_call("add_contact", payload))

    async def create_deal(self, fields: Mapping[str, Any]) -> str:
        """``fields``: the deal's neutral names plus ``pipeline``, ``stage_id`` and ``lead_id``."""
        extra = {key: fields[key] for key in ("pipeline", "stage_id", "lead_id") if fields.get(key) not in (None, "")}
        payload = await self._admin_fields(
            EntityKind.DEAL, {k: v for k, v in fields.items() if k not in ("pipeline", "stage_id", "lead_id")})
        if "pipeline" in extra:
            payload["CATEGORY_ID"] = _int_id(str(extra["pipeline"]))
        if "stage_id" in extra:
            payload["STAGE_ID"] = str(extra["stage_id"])
        if "lead_id" in extra:
            payload["LEAD_ID"] = _int_id(str(extra["lead_id"]))
        payload["ORIGINATOR_ID"] = ORIGINATOR_ID
        return str(await self._admin_call("add_deal", payload))

    async def move_deal_pipeline(self, deal_id: str, pipeline: str, stage_id: str) -> None:
        await self._admin_call("move_deal_category", _int_id(deal_id), _int_id(str(pipeline)), stage_id)

    @staticmethod
    def _status_entity(kind: EntityKind, pipeline: str | None) -> str:
        if kind == EntityKind.CONTACT:
            raise ValueError("contacts have no stages")
        return "STATUS" if kind == EntityKind.LEAD else _deal_status_entity(pipeline)

    async def _stage(self, kind: EntityKind, stage_id: str, pipeline: str | None) -> Stage:
        found = next((stage for stage in await self.list_stages(kind, pipeline) if stage.id == stage_id), None)
        if found is None:
            raise ValueError(f"{stage_id} is not a {kind.value} stage{'' if kind == EntityKind.LEAD else f' of pipeline {pipeline or 0}'}")
        return found

    async def create_stage(
        self, kind: EntityKind, *, name: str, pipeline: str | None = None, sort: int | None = None,
        color: str | None = None, group: StageGroup = StageGroup.OPEN,
    ) -> Stage:
        """A new status with a fresh ``UC_`` id (``C<pipeline>:UC_…`` outside the default pipeline).
        With no ``sort`` an open stage goes after the last open one."""
        entity = self._status_entity(kind, pipeline)
        existing = await self.list_stages(kind, pipeline)
        if any(_normalized(stage.name) == _normalized(name) for stage in existing):
            raise ValueError(f"a {kind.value} stage named {name!r} already exists")
        if sort is None:
            open_sorts = [stage.sort for stage in existing if stage.group == StageGroup.OPEN]
            sort = (max(open_sorts) if open_sorts else 0) + 5
        taken = {stage.id for stage in existing}
        prefix = f"C{pipeline}:" if kind == EntityKind.DEAL and pipeline and str(pipeline) != "0" else ""
        while True:
            stage_id = f"{prefix}UC_{''.join(secrets.choice(_STAGE_ALPHABET) for _ in range(6))}"
            if stage_id not in taken:
                break
        fields: dict[str, Any] = {"ENTITY_ID": entity, "STATUS_ID": stage_id, "NAME": name, "SORT": sort}
        if color:
            fields["COLOR"] = color
        if group in GROUP_SEMANTIC:
            fields["SEMANTICS"] = GROUP_SEMANTIC[group]
        await self._admin_call("add_status", fields)
        return Stage(id=stage_id, name=name, sort=sort, group=group,
                     pipeline=None if kind == EntityKind.LEAD else str(pipeline or "0"))

    async def update_stage(
        self, kind: EntityKind, stage_id: str, *, pipeline: str | None = None, name: str | None = None,
        sort: int | None = None, color: str | None = None,
    ) -> Stage:
        current = await self._stage(kind, stage_id, pipeline)
        fields: dict[str, Any] = {}
        if name is not None and name != current.name:
            fields["NAME"] = name
        if sort is not None and sort != current.sort:
            fields["SORT"] = sort
        if color:
            fields["COLOR"] = color
        if fields:
            await self._admin_call("update_status", self._status_entity(kind, pipeline), stage_id, fields)
        return Stage(id=stage_id, name=name or current.name, sort=current.sort if sort is None else sort,
                     group=current.group, pipeline=current.pipeline)

    async def delete_stage(self, kind: EntityKind, stage_id: str, *, pipeline: str | None = None) -> None:
        await self._stage(kind, stage_id, pipeline)
        await self._admin_call("delete_status", self._status_entity(kind, pipeline), stage_id)

    async def stage_has_records(self, kind: EntityKind, stage_id: str, *, pipeline: str | None = None) -> bool:
        category = None if kind == EntityKind.LEAD else int(pipeline or 0)
        return bool(await self._admin_call("any_in_status", kind.value, stage_id, category))

    async def create_pipeline(self, name: str, *, sort: int | None = None) -> Pipeline:
        existing = await self.list_pipelines()
        if any(_normalized(item.name) == _normalized(name) for item in existing):
            raise ValueError(f"a pipeline named {name!r} already exists")
        new_id = await self._admin_call("add_deal_category", name, sort if sort is not None else 500)
        return Pipeline(id=str(new_id), name=name)

    async def rename_pipeline(self, pipeline_id: str, name: str) -> Pipeline:
        if not any(item.id == str(pipeline_id) for item in await self.list_pipelines()):
            raise ValueError(f"pipeline {pipeline_id} does not exist")
        await self._admin_call("update_deal_category", _int_id(str(pipeline_id)), {"name": name})
        return Pipeline(id=str(pipeline_id), name=name)

    async def granted_scopes(self) -> dict[str, list[str] | str] | None:
        call = getattr(self._crm, "scopes", None)
        return await call() if callable(call) else None

    def _field_code(self, kind: EntityKind, key: str) -> str:
        if kind == EntityKind.CONTACT:
            raise ValueError("contact fields are not managed here")
        code = self._fields_for(kind).get(CustomField(key))
        if not code:
            raise ValueError(f"no Bitrix field configured for {key}")
        return code

    async def custom_field_exists(self, kind: EntityKind, key: str) -> bool:
        code = self._field_code(kind, key)
        return any(str(row.get("FIELD_NAME")) == code for row in await self._crm.list_userfields(kind.value))

    async def ensure_custom_field(self, kind: EntityKind, spec: FieldSpec) -> bool:
        """Create the ``UF_CRM_*`` user field mapped to ``spec.key`` if missing. True when created."""
        code = self._field_code(kind, spec.key)
        if await self.custom_field_exists(kind, spec.key):
            return False
        label: Any = dict(spec.labels) if spec.labels else spec.label
        await self._crm.add_userfield(
            kind.value,
            {
                "FIELD_NAME": code.removeprefix("UF_CRM_"),
                "USER_TYPE_ID": FIELD_TYPES.get(spec.type, "string"),
                "MULTIPLE": "Y" if spec.multiple else "N",
                "EDIT_FORM_LABEL": label,
                "LIST_COLUMN_LABEL": label,
            },
        )
        return True

    # ------------------------------------------------------------------ inbound

    @staticmethod
    def _decode(payload: Mapping[str, Any] | bytes) -> Mapping[str, Any]:
        if isinstance(payload, (bytes, bytearray)):
            return dict(parse_qsl(payload.decode("utf-8", "replace"), keep_blank_values=True))
        return payload

    @classmethod
    def _flatten(cls, payload: Mapping[str, Any] | bytes) -> dict[str, Any]:
        """Accept the JSON shape (``{"data": {"FIELDS": {...}}, "auth": {...}}``), the form-encoded
        one split into ``data[FIELDS][ID]`` style keys, or the raw form ``bytes`` body."""
        payload = cls._decode(payload)
        if isinstance(payload.get("data"), Mapping) or isinstance(payload.get("auth"), Mapping):
            data = payload.get("data") or {}
            auth = payload.get("auth") or {}
            return {
                "event": payload.get("event"),
                "ts": payload.get("ts"),
                "id": (data.get("FIELDS") or {}).get("ID"),
                "token": auth.get("application_token"),
                "domain": auth.get("domain"),
            }
        return {
            "event": payload.get("event"),
            "ts": payload.get("ts"),
            "id": payload.get("data[FIELDS][ID]"),
            "token": payload.get("auth[application_token]"),
            "domain": payload.get("auth[domain]"),
        }

    def verify_webhook(self, payload: Mapping[str, Any]) -> bool:
        flat = self._flatten(payload)
        token = str(flat.get("token") or "")
        if not self._outbound_token or not hmac.compare_digest(token.encode(), self._outbound_token.encode()):
            return False
        domain = str(flat.get("domain") or "").lower()
        return not (self._domain and domain and domain != self._domain)

    def parse_webhook(self, payload: Mapping[str, Any]) -> list[CrmEvent]:
        flat = self._flatten(payload)
        mapped = EVENT_ACTIONS.get(str(flat.get("event") or "").upper())
        entity_id = _str_or_none(flat.get("id"))
        if mapped is None or entity_id is None or not entity_id.isdigit():
            return []
        kind, action = mapped
        name = str(flat.get("event")).upper()
        # Same formula as the B2C backend, so deliveries recorded there dedupe here after cutover.
        key = hashlib.sha256(f"bitrix:{name}:{int(entity_id)}:{flat.get('ts') or ''}".encode()).hexdigest()
        raw = {key_: value for key_, value in self._decode(payload).items() if not str(key_).startswith("auth")}
        return [CrmEvent(action=action, ref=EntityRef(kind, entity_id), name=name, key=key, source="bitrix24", raw=raw)]

    def record_url(self, ref: EntityRef) -> str | None:
        """Where a rep opens the record in the portal (for notes, tasks and emails)."""
        if not self._domain:
            return None
        return f"https://{self._domain}/crm/{ref.kind.value}/details/{ref.id}/"

    async def probe(self) -> dict[str, Any]:
        """Which user the endpoint acts as and whether it is a portal administrator."""
        profile_call = getattr(self._crm, "profile", None)
        if not callable(profile_call):
            return {"ok": True}
        try:
            profile = await profile_call()
        except BitrixError as exc:
            return {"ok": False, "error": exc.code}
        return {"ok": True, "user_id": _str_or_none((profile or {}).get("ID")), "admin": bool((profile or {}).get("ADMIN"))}

    def health(self) -> list[EndpointStatus]:
        status = getattr(self._crm, "endpoint_status", None)
        if not callable(status):
            return [EndpointStatus(name="simulator", available=True)]
        return [
            EndpointStatus(
                name=str(row.get("endpoint") or row.get("name") or "webhook"),
                available=bool(row.get("available", True)),
                detail=_str_or_none(row.get("last_error")),
            )
            for row in status()
        ]
