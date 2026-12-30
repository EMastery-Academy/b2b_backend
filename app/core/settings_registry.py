"""Registry of the settings an admin may manage from the operations dashboard.

Port of the B2C backend's ``app/core/settings_registry.py``, limited to the CRM groups
this service owns (``crm.bitrix``, ``crm.sendpulse``, ``crm.activecampaign``). Group ids,
labels and entry metadata match the B2C registry so the dashboard's Settings page renders
the same payload from either backend.

Two rules keep this honest:

* every key declared here must exist on ``Settings`` (app/core/config.py composes the
  module mixins) — the module fails to import otherwise, so a typo can never silently
  become a dead dashboard field;
* only non-secret keys may be overridden at runtime. Secret keys are listed read-only
  (``value`` is always null): this backend has no secrets store, the environment is the
  only source of secrets. Database/Redis/process bootstrap values are deliberately absent.

Non-secret overrides live in ``crm.app_settings`` (see app/core/settings_runtime.py).
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from app.core.config import Settings

Kind = Literal["string", "int", "float", "decimal", "bool", "list", "datetime", "url", "email", "enum"]
Applies = Literal["live", "restart"]
Danger = Literal["signs_out_all", "requires_reindex"] | None


@dataclass(frozen=True)
class SettingSpec:
    key: str
    field: str
    group: str
    label: str
    kind: Kind = "string"
    secret: bool = False
    applies: Applies = "live"
    worker_restart: bool = False
    danger: Danger = None
    deprecated: bool = False
    choices: tuple[str, ...] = ()
    http_ok: bool = False
    endpoint: bool = False
    min_value: float | None = None
    max_value: float | None = None
    hint: str = ""


@dataclass(frozen=True)
class SettingGroup:
    id: str
    label: dict[str, str]
    description: dict[str, str]
    # Connection probes are B2C-only; kept for an identical payload.
    probe: str | None = None


GROUPS: tuple[SettingGroup, ...] = (
    SettingGroup(
        "crm.bitrix",
        {"en": "CRM (Bitrix24)", "ar": "إدارة العملاء (Bitrix24)"},
        {"en": "B2B sales workflow: Bitrix24 webhooks, assignment, stages and emails.", "ar": "مسار مبيعات الشركات: Bitrix24 والتوزيع ورسائل واتساب."},
    ),
    SettingGroup(
        "crm.sendpulse",
        {"en": "CRM WhatsApp (SendPulse)", "ar": "واتساب المبيعات (SendPulse)"},
        {"en": "Approved WhatsApp templates sent by the B2B sales journeys, reply polling, nurture list.", "ar": "قوالب واتساب المعتمدة لمسار مبيعات الشركات ومتابعة الردود وقائمة النيرتشر."},
    ),
    SettingGroup(
        "crm.activecampaign",
        {"en": "CRM marketing (ActiveCampaign)", "ar": "تسويق المبيعات (ActiveCampaign)"},
        {"en": "B2B Sales Academy contacts and SA-* tags mirrored to ActiveCampaign.", "ar": "مزامنة عملاء أكاديمية المبيعات ووسوم SA-* مع ActiveCampaign."},
    ),
)

_GROUP_BY_ID = {group.id: group for group in GROUPS}


def _env_name(field_name: str) -> str:
    info = Settings.model_fields[field_name]
    alias = info.validation_alias
    if isinstance(alias, str) and alias:
        return alias.upper()
    return field_name.upper()


# Field name by canonical key, computed from the Settings model so aliases are honoured.
_FIELD_BY_KEY: dict[str, str] = {_env_name(name): name for name in Settings.model_fields}


@dataclass(frozen=True)
class _Override:
    kind: Kind | None = None
    applies: Applies = "live"
    worker_restart: bool = False
    danger: Danger = None
    deprecated: bool = False
    choices: tuple[str, ...] = ()
    http_ok: bool = False
    endpoint: bool = False
    min_value: float | None = None
    max_value: float | None = None
    hint: str = ""


# key -> extra metadata. The B2C registry has none for the CRM groups; keep it that way so
# both backends describe the same keys identically.
_OVERRIDES: dict[str, _Override] = {}

# Non-secret keys, by group: the B2C lists minus keys this service does not have.
_PLAIN: dict[str, tuple[str, ...]] = {
    "crm.bitrix": (
        "CRM_ENABLED",
        "BITRIX24_DOMAIN",
        "BITRIX24_TIMEOUT_SECONDS",
        "BITRIX24_REQUESTS_PER_SECOND",
        "CRM_ASSIGNEE_USER_IDS",
        "CRM_ADOPT_BITRIX_LEADS",
        "CRM_MANAGER_USER_ID",
        "CRM_DEAL_CATEGORY_ID",
        "CRM_EMAIL_VIA_BITRIX",
        "CRM_EMAIL_FROM",
        "CRM_EMAIL_FROM_NAME",
        "CRM_EMAIL_REPLY_TO",
        "CRM_TEST_RECIPIENTS",
        "CRM_LANDING_FORM_URL",
        "CRM_CONTENT_LINKS",
        "CRM_MEETING_FIELD",
        "CRM_LEAD_MEETING_FIELD",
        "CRM_PROPOSAL_URL_FIELD",
        "CRM_LOSS_REASON_FIELD",
        "CRM_RECONCILE_INTERVAL_SECONDS",
        "CRM_WEBHOOK_MAX_PAYLOAD_BYTES",
    ),
    "crm.sendpulse": (
        "CRM_SENDPULSE_BOT_ID",
        "CRM_WHATSAPP_ENABLED",
        "CRM_WHATSAPP_TEMPLATES",
        "CRM_WHATSAPP_CUSTOM_TEMPLATES",
        "CRM_WHATSAPP_POLL_SECONDS",
        "CRM_WHATSAPP_WATCH_DAYS",
        "CRM_SENDPULSE_NURTURE_BOOK_ID",
        "CRM_LEAD_MISSED_STATUS_IDS",
        "CRM_MEETING_LINK_FIELD",
        "CRM_DEAL_MEETING_LINK_FIELD",
        "CRM_REP_MEETING_LINKS",
        "CRM_DEFAULT_MEETING_LINK",
        "GOOGLE_MEET_ENABLED",
        "GOOGLE_WORKSPACE_DOMAIN",
        "CRM_MEETING_FALLBACK_HOST_ID",
        "CRM_MEETING_DURATION_MINUTES",
        "CRM_JOURNEY_FLOWS_ENABLED",
    ),
    "crm.activecampaign": (
        "ACTIVECAMPAIGN_B2B_ENABLED",
        "ACTIVECAMPAIGN_B2B_URL",
        "ACTIVECAMPAIGN_B2B_LIST_ID",
        "ACTIVECAMPAIGN_B2B_ASSESSMENT_LIST_ID",
        "ACTIVECAMPAIGN_B2B_BASE_TAGS",
        "ACTIVECAMPAIGN_B2B_ACCOUNT_ID",
        "CRM_MARKETING_EMAILS",
        "CRM_MARKETING_AUTOMATIONS_ENABLED",
        "CRM_MARKETING_AUTOMATIONS",
        "CRM_COMPANY_PAGES_ENABLED",
        "CRM_COMPANY_PAGES_BASE_URL",
        "CRM_OFFER_PAGE_STAGES",
        "CRM_ONBOARDING_PAGE_STAGES",
        "CRM_OFFER_RULES",
        "CRM_OFFER_VALID_BUSINESS_DAYS",
        "CRM_OFFER_USERS_FIELD",
        "CRM_OFFER_YEARS_FIELD",
        "CRM_OFFER_DISCOUNT_FIELD",
        "CRM_OFFER_URL_FIELD",
        "CRM_ONBOARDING_URL_FIELD",
        "CRM_NEEDS_PAGES_ENABLED",
        "CRM_NEEDS_URL_FIELD",
        "CRM_NEEDS_NOTIFY_EMAIL",
        "CRM_NEEDS_MANAGER_EMAIL",
        "CRM_SEGMENTATION_ENABLED",
        "CRM_SENIOR_USER_IDS",
        "CRM_LEAD_SEGMENT_FIELDS",
    ),
}

# Secret keys, by group: listed read-only (is_set + source), never stored or returned.
_SECRET: dict[str, tuple[str, ...]] = {
    "crm.bitrix": ("BITRIX24_WEBHOOK_URL", "BITRIX24_OUTBOUND_TOKEN", "CRM_INTAKE_KEY",
                   "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_TOKEN_KEY"),
    "crm.sendpulse": ("SEND_PULSE_API_KEY",),
    "crm.activecampaign": ("ACTIVECAMPAIGN_B2B_KEY", "ACTIVECAMPAIGN_B2B_EVENT_KEY", "ACTIVECAMPAIGN_B2B_WEBHOOK_TOKEN"),
}

# Never overridable at runtime: the process cannot bootstrap itself from the store.
IMMUTABLE_KEYS: frozenset[str] = frozenset(
    {
        "APP_NAME",
        "APP_VERSION",
        "ENVIRONMENT",
        "DEBUG",
        "API_V1_PREFIX",
        "DATABASE_URL",
        "DATABASE_DRIVER",
        "DATABASE_HOST",
        "DATABASE_READ_HOST",
        "DATABASE_PORT",
        "DATABASE_NAME",
        "DATABASE_USERNAME",
        "DATABASE_PASSWORD",
        "DATABASE_ENCRYPT",
        "DATABASE_TRUST_SERVER_CERTIFICATE",
        "CRM_DATABASE_URL",
        "REDIS_URL",
        "IDENTITY_JWT_SECRET",
        "IDENTITY_DEV_TOKEN",
        "SETTINGS_RUNTIME_ENABLED",
        "SETTINGS_RUNTIME_REFRESH_SECONDS",
    }
)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


def _kind_for(annotation: object) -> Kind:
    import datetime as _datetime
    import types
    import typing

    if annotation is bool:
        return "bool"
    if annotation is int:
        return "int"
    if annotation is float:
        return "float"
    if annotation is Decimal:
        return "decimal"
    if annotation is _datetime.datetime:
        return "datetime"
    origin = typing.get_origin(annotation)
    # Unwrap Optional[...] / X | None so `int | None` still validates like an int.
    if origin is typing.Union or origin is types.UnionType:
        args = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return _kind_for(args[0])
        return "string"
    if origin is typing.Literal:
        return "enum"
    if origin is list:
        return "list"
    return "string"


def _humanize(key: str) -> str:
    words = key.replace("_", " ").strip().lower().split()
    if not words:
        return key
    return " ".join([words[0].capitalize(), *words[1:]])


def _require_field(key: str) -> str:
    field_name = _FIELD_BY_KEY.get(key)
    if field_name is None:
        raise RuntimeError(f"settings registry: {key} does not map to a Settings field")
    return field_name


def _spec(key: str, group: str, *, secret: bool) -> SettingSpec:
    override = _OVERRIDES.get(key, _Override())
    field_name = _require_field(key)
    kind = override.kind or ("string" if secret else _kind_for(Settings.model_fields[field_name].annotation))
    return SettingSpec(
        key=key,
        field=field_name,
        group=group,
        label=_humanize(key),
        kind=kind,
        secret=secret,
        applies=override.applies,
        worker_restart=override.worker_restart,
        danger=override.danger,
        deprecated=override.deprecated,
        choices=override.choices,
        http_ok=override.http_ok,
        endpoint=override.endpoint,
        min_value=override.min_value,
        max_value=override.max_value,
        hint=override.hint,
    )


def _build() -> dict[str, SettingSpec]:
    by_key: dict[str, SettingSpec] = {}
    for group in GROUPS:
        specs = [_spec(key, group.id, secret=False) for key in _PLAIN.get(group.id, ())]
        specs += [_spec(key, group.id, secret=True) for key in _SECRET.get(group.id, ())]
        for spec in specs:
            if spec.key in by_key:
                raise RuntimeError(f"settings registry: duplicate key {spec.key}")
            if spec.key in IMMUTABLE_KEYS:
                raise RuntimeError(f"settings registry: {spec.key} is immutable")
            by_key[spec.key] = spec
    for key in _OVERRIDES:
        if key not in by_key:
            raise RuntimeError(f"settings registry: override for unknown key {key}")
    return by_key


SETTINGS: dict[str, SettingSpec] = _build()
SECRET_KEYS: frozenset[str] = frozenset(key for key, spec in SETTINGS.items() if spec.secret)


def group_of(key: str) -> SettingGroup:
    return _GROUP_BY_ID[SETTINGS[key].group]


def default_of(key: str) -> Any:
    """The code default of the backing field (used for the ``default`` source)."""
    from pydantic_core import PydanticUndefined

    info = Settings.model_fields[SETTINGS[key].field]
    if info.default_factory is not None:
        return info.default_factory()  # type: ignore[call-arg]
    return None if info.default is PydanticUndefined else info.default


# --- validation -------------------------------------------------------------------


class InvalidSetting(ValueError):
    """A submitted value failed validation. The message never contains the value."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key
        self.message = message


def normalize_input(spec: SettingSpec, value: Any) -> Any:
    """Coerce a submitted value to the shape the Settings model expects (same rules as B2C)."""
    if value is None:
        return None
    if spec.kind == "list":
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            if text.startswith("["):
                import json

                try:
                    parsed = json.loads(text)
                except ValueError as exc:
                    raise InvalidSetting(spec.key, "Expected a comma-separated list.") from exc
                if not isinstance(parsed, list):
                    raise InvalidSetting(spec.key, "Expected a comma-separated list.")
                return parsed
            return [part.strip() for part in text.split(",") if part.strip()]
        if isinstance(value, list):
            return value
        raise InvalidSetting(spec.key, "Expected a list.")
    if spec.kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in {"true", "1", "yes", "on"}:
            return True
        if isinstance(value, str) and value.strip().lower() in {"false", "0", "no", "off"}:
            return False
        raise InvalidSetting(spec.key, "Expected true or false.")
    if spec.kind in {"int", "float", "decimal"}:
        if isinstance(value, bool):
            raise InvalidSetting(spec.key, "Expected a number.")
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise InvalidSetting(spec.key, "Expected a number.") from exc
        if not number.is_finite():
            raise InvalidSetting(spec.key, "Expected a number.")
        if spec.min_value is not None and number < Decimal(str(spec.min_value)):
            raise InvalidSetting(spec.key, f"Must be at least {spec.min_value:g}.")
        if spec.max_value is not None and number > Decimal(str(spec.max_value)):
            raise InvalidSetting(spec.key, f"Must be at most {spec.max_value:g}.")
        if spec.kind == "int":
            if number != number.to_integral_value():
                raise InvalidSetting(spec.key, "Expected a whole number.")
            return int(number)
        if spec.kind == "float":
            return float(number)
        return Decimal(number)
    if spec.kind == "enum":
        text = str(value).strip()
        if not text:
            return None
        if spec.choices and text not in spec.choices:
            raise InvalidSetting(spec.key, f"Expected one of: {', '.join(spec.choices)}.")
        return text
    if spec.kind == "url":
        return _validate_url(spec, str(value))
    if spec.kind == "email":
        text = str(value).strip()
        if not _EMAIL_RE.match(text):
            raise InvalidSetting(spec.key, "Expected an email address.")
        return text
    return str(value)


def _validate_url(spec: SettingSpec, value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise InvalidSetting(spec.key, "Expected an absolute http(s) URL.")
    if parts.username or parts.password:
        raise InvalidSetting(spec.key, "Credentials in the URL are not allowed.")
    if spec.endpoint and not spec.http_ok and parts.scheme != "https":
        raise InvalidSetting(spec.key, "Only https URLs are accepted here.")
    return text.rstrip("/")


__all__ = [
    "GROUPS",
    "IMMUTABLE_KEYS",
    "InvalidSetting",
    "Kind",
    "SECRET_KEYS",
    "SETTINGS",
    "SettingGroup",
    "SettingSpec",
    "default_of",
    "group_of",
    "normalize_input",
]
