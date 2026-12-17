"""WhatsApp through the SendPulse API: client safety, template catalog, reply poller, stage setup."""

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.core.booking_links import contains_booking_link
from tests.unit.sales.crm_fakes import bitrix, crm_record
from app.modules.sales.application.services import ensure_deal_stages
from app.modules.sales.application.whatsapp import (
    WhatsAppReplyPoller,
    message_text,
    new_replies,
)
from app.modules.sales.domain.whatsapp_catalog import (
    CATALOG,
    TemplateNotUsable,
    build_components,
    draft_payload,
    parse_links,
    parse_overrides,
    placeholder_count,
    resolve,
)
from app.modules.integrations.infrastructure.sendpulse.client import (
    SendPulseClient,
    SendPulseEndpointNotAllowed,
    SendPulseError,
    allowed,
    normalize_phone,
)

pytestmark = pytest.mark.anyio

WELCOMEE = {
    "name": "welcomee",
    "language": "ar",
    "status": "APPROVED",
    "components": [
        {"type": "BODY", "text": "مرحبًا {{1}}\nأنا {{2}} من أكاديمية ماستري"},
        {"type": "BUTTONS", "buttons": [{"type": "URL", "text": "حجز", "url": "https://emastryacademy.bitrix24.site/{{1}}"}]},
    ],
}


def _client(handler, **kw) -> tuple[SendPulseClient, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    client = SendPulseClient(
        "sp_apikey_test", bot_id="bot1", transport=httpx.MockTransport(wrapped), requests_per_second=1000, **kw
    )
    return client, calls


# ------------------------------------------------------------------ client safety


async def test_client_refuses_anything_outside_the_allowlist_without_calling_sendpulse() -> None:
    client, calls = _client(lambda r: httpx.Response(200, json={"success": True, "data": True}))
    for method, path in (
        ("POST", "/whatsapp/flows/run"),
        ("POST", "/whatsapp/contacts/setPauseAutomation"),
        ("POST", "/whatsapp/contacts/setVariable"),
        ("POST", "/whatsapp/contacts/send"),
        ("POST", "/whatsapp/contacts/delete"),
        ("GET", "/whatsapp/bots/webhooks"),
        ("DELETE", "/whatsapp/templates"),
        ("DELETE", "/whatsapp/templates/"),
        ("DELETE", "/whatsapp/templates/1/../../bots"),
        ("DELETE", "/whatsapp/contacts/1"),
    ):
        with pytest.raises(SendPulseEndpointNotAllowed):
            await client.request(method, path)
    assert calls == []
    assert allowed("POST", "/whatsapp/contacts/sendTemplateByPhone")
    assert allowed("POST", "/addressbooks/123/emails") and not allowed("DELETE", "/addressbooks/123/emails")


async def test_delete_names_one_template_and_an_already_gone_one_counts_as_deleted() -> None:
    client, calls = _client(lambda r: httpx.Response(200, json={"success": True, "data": True}))
    await client.delete_template("66f0ab12")
    assert (calls[0].method, calls[0].url.path) == ("DELETE", "/whatsapp/templates/66f0ab12")
    assert calls[0].url.params["bot_id"] == client.bot_id

    gone, _ = _client(lambda r: httpx.Response(404, json={"success": False}))
    await gone.delete_template("66f0ab12")


@pytest.mark.parametrize(("left", "deleted"), [([], True), ([{"id": "66f0ab12", "status": "PENDING_DELETION"}], True),
                                               ([{"id": "66f0ab12", "status": "APPROVED"}], False)])
async def test_an_unclear_delete_answer_is_settled_by_the_list(left, deleted) -> None:
    """Seen on the live bot on 2026-12-17: ``data: false`` for a template that was deleted."""
    client, _ = _client(lambda r: httpx.Response(
        200, json={"success": True, "data": left if r.method == "GET" else False}))
    if deleted:
        await client.delete_template("66f0ab12")
    else:
        with pytest.raises(SendPulseError):
            await client.delete_template("66f0ab12")


async def test_send_is_never_retried_and_data_false_means_not_sent() -> None:
    client, calls = _client(lambda r: httpx.Response(200, json={"success": True, "data": False, "message": "Internal error"}))
    with pytest.raises(SendPulseError) as error:
        await client.send_template(phone="201023154225", name="welcomee", language="ar", components=[])
    assert error.value.code == "NOT_SENT" and len(calls) == 1

    client, calls = _client(lambda r: httpx.Response(502, json={}))
    with pytest.raises(SendPulseError):
        await client.send_template(phone="201023154225", name="welcomee", language="ar", components=[])
    assert len(calls) == 1
    body = json.loads(calls[0].content)
    assert body["bot_id"] == "bot1" and body["template"]["language"] == {"code": "ar"}
    assert calls[0].headers["Authorization"] == "Bearer sp_apikey_test"


async def test_reads_retry_on_throttling(monkeypatch) -> None:
    import app.modules.integrations.infrastructure.sendpulse.client as module

    async def no_sleep(_):
        return None

    monkeypatch.setattr(module.asyncio, "sleep", no_sleep)
    responses = iter([httpx.Response(429, json={}), httpx.Response(200, json={"success": True, "data": [WELCOMEE]})])
    client, calls = _client(lambda r: next(responses))
    assert (await client.templates())[0]["name"] == "welcomee"
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("01023154225", "201023154225"),
        ("+20 102 315 4225", "201023154225"),
        ("0551234567", "966551234567"),
        ("551234567", "966551234567"),
        ("+966551234567", "966551234567"),
        ("00966551234567", "966551234567"),
        ("", None),
        ("12", None),
    ],
)
def test_phone_normalization(raw: str, expected: str | None) -> None:
    assert normalize_phone(raw) == expected


# ------------------------------------------------------------------ catalog


FOLLOWUP = {"name": "followup", "language": "ar", "status": "APPROVED",
            "components": [{"type": "BODY", "text": "مرحبًا {{1}}\nأنا {{2}} من أكاديمية ماستري"}]}


def test_components_fill_the_body() -> None:
    values = {"first_name": "أحمد", "rep_name": "سارة\nالعلي"}
    assert build_components(CATALOG["proposal_followup"], FOLLOWUP, values) == [{
        "type": "body",
        "parameters": [{"type": "text", "text": "أحمد"}, {"type": "text", "text": "سارة العلي"}],
    }]


def test_unusable_templates_are_skipped_with_a_reason() -> None:
    entry = CATALOG["proposal_followup"]
    values = {"first_name": "a", "rep_name": "b"}
    with pytest.raises(TemplateNotUsable, match="template_missing"):
        build_components(entry, None, values)
    with pytest.raises(TemplateNotUsable, match="template_pending"):
        build_components(entry, {**FOLLOWUP, "status": "PENDING"}, values)
    with pytest.raises(TemplateNotUsable, match="params_mismatch"):
        build_components(CATALOG["sa_welcome"], FOLLOWUP, values)
    with pytest.raises(TemplateNotUsable, match="missing_value:rep_name"):
        build_components(entry, FOLLOWUP, {"first_name": "a"})


def test_no_message_can_link_the_retired_booking_page() -> None:
    values = {"first_name": "a", "rep_name": "b"}
    entry = CATALOG["proposal_followup"]
    with pytest.raises(TemplateNotUsable, match="booking_link_blocked"):
        build_components(entry, WELCOMEE, values)  # the button of an approved template
    with pytest.raises(TemplateNotUsable, match="booking_link_blocked"):
        build_components(entry, FOLLOWUP, {**values, "rep_name": "https://emastryacademy.bitrix24.site/a/?b24form_user=1"})
    other = {**FOLLOWUP, "components": [*FOLLOWUP["components"], {"type": "BUTTONS", "buttons": [
        {"type": "URL", "url": "https://example.com/{{1}}"}]}]}
    with pytest.raises(TemplateNotUsable, match="dynamic_button"):
        build_components(entry, other, values)
    for entry in CATALOG.values():
        assert not contains_booking_link(entry.draft), entry.key
        assert not {p for p in entry.body_params if p.startswith("booking")}, entry.key
        assert entry.name not in {"welcomee", "appointmentmissed"}


def test_the_booked_card_carries_every_meeting_detail_and_the_old_keys_have_a_safe_template() -> None:
    card = CATALOG["sa_booked_card"]
    assert card.body_params == ("first_name", "rep_name", "meeting_date", "meeting_time", "meeting_link")
    assert draft_payload(card)["name"] == "sa_booked_card_v2" and card.fallback == "meeting_confirmed"
    assert CATALOG["meeting_moved"].fallback == "meeting_moved_basic"
    assert resolve("lead_welcome").name == "sa_welcome_v2" and resolve("meeting_missed").name == "sa_noshow_30m_v2"


def test_every_draft_is_a_valid_meta_template() -> None:
    names = set()
    for entry in CATALOG.values():
        assert re.fullmatch(r"[a-z0-9_]+", entry.name), entry.name
        assert entry.name not in names
        names.add(entry.name)
        if not entry.draft:
            continue
        assert entry.name.startswith(("mb_", "sa_"))
        if entry.fallback:
            assert entry.fallback in CATALOG and not CATALOG[entry.fallback].fallback
        if entry.header_image:
            with pytest.raises(ValueError, match="image-header"):
                draft_payload(entry)  # created by hand in SendPulse (needs a media handle)
            text = entry.draft
        else:
            text = draft_payload(entry)["components"][0]["text"]
        assert placeholder_count(text) == len(entry.body_params) == len(entry.examples)
        # Meta rejects a body that starts or ends with a variable, or two variables side by side.
        assert not text.strip().startswith("{{") and not text.strip().endswith("}}"), entry.key
        assert not re.search(r"\}\}\s*\{\{", text), entry.key
        assert entry.category in {"UTILITY", "MARKETING"}


def test_resolve_aliases_and_overrides() -> None:
    assert resolve("meeting_reschedule").name == "mb_meeting_postponed_v2"
    assert resolve("lead_welcome", {"lead_welcome": {"name": "welcome_v2"}}).name == "welcome_v2"
    assert resolve("unknown") is None
    assert parse_overrides('{"a": {"name": "x"}, "b": 3}') == {"a": {"name": "x"}}
    assert parse_overrides("not json") == {}
    assert parse_links('{"articles": "https://x", "bad": "ftp://y"}') == {"articles": "https://x"}


def test_meeting_reschedule_picks_missed_or_postponed_by_lead_status() -> None:
    from app.modules.sales.workflows.activities import _whatsapp_key

    settings = SimpleNamespace(crm_lead_missed_status_ids="UC_JJYS0W")
    missed = SimpleNamespace(record=crm_record("lead", {"STATUS_ID": "UC_JJYS0W"}))
    postponed = SimpleNamespace(record=crm_record("lead", {"STATUS_ID": "UC_5F367I"}))
    assert _whatsapp_key({"template": "meeting_reschedule"}, missed, settings) == "meeting_missed"
    assert _whatsapp_key({"template": "meeting_reschedule"}, postponed, settings) == "meeting_postponed"
    assert _whatsapp_key({"template": "meeting_confirmed", "moved": True}, postponed, settings) == "meeting_moved"
    assert _whatsapp_key({"template": "meeting_confirmed"}, postponed, settings) == "sa_booked_card"


# ------------------------------------------------------------------ reply poller


def _msg(direction: int, at: datetime, text: str = "hi") -> dict:
    return {
        "direction": direction,
        "created_at": at.isoformat().replace("+00:00", "Z"),
        "type": "text",
        "data": {"text": {"body": text}},
    }


def test_only_new_inbound_messages_count_as_replies() -> None:
    since = datetime(2026, 12, 1, 10, tzinfo=UTC)
    messages = [
        _msg(2, since + timedelta(minutes=5), "our template"),
        _msg(1, since - timedelta(minutes=5), "old"),
        _msg(1, since + timedelta(minutes=9), "second"),
        _msg(1, since + timedelta(minutes=7), "first"),
    ]
    assert [message_text(m) for _, m in new_replies(messages, since)] == ["first", "second"]
    assert message_text({"type": "image", "data": []}) == "[image]"


class _Repo:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.marked: list[dict] = []

    async def watched_whatsapp_contacts(self, *, now, limit=200):
        return self.rows

    async def mark_whatsapp_polled(self, phone, **kw):
        self.marked.append({"phone": phone, **kw})


class _WhatsApp:
    def __init__(self, messages: list[dict]) -> None:
        self._messages = messages

    async def messages(self, contact_id, *, size=20):
        return self._messages


class _Crm:
    def __init__(self) -> None:
        self.comments: list[tuple] = []
        self.tasks: list[dict] = []

    async def get_deal(self, deal_id):
        return {"ID": deal_id, "TITLE": "Acme", "ASSIGNED_BY_ID": "14"}

    async def get_lead(self, lead_id):
        return {"ID": lead_id, "TITLE": "Acme lead", "ASSIGNED_BY_ID": "14"}

    async def add_comment(self, *, entity_type, entity_id, text):
        self.comments.append((entity_type, entity_id, text))
        return 1

    async def add_task(self, **kw):
        self.tasks.append(kw)
        return 1


class _Starter:
    def __init__(self) -> None:
        self.leads: list[str] = []
        self.deals: list[int] = []

    async def notify_lead_reply(self, lead_id):
        self.leads.append(lead_id)
        return True

    async def notify_deal_reply(self, deal_id):
        self.deals.append(deal_id)
        return True


async def test_poller_reports_a_reply_once_on_the_deal_and_wakes_both_journeys() -> None:
    sent = datetime(2026, 12, 1, 10, tzinfo=UTC)
    row = {
        "phone": "201023154225",
        "sendpulse_contact_id": "c1",
        "lead_id": "lead-1",
        "bitrix_lead_id": 501,
        "bitrix_deal_id": 900,
        "last_inbound_seen_at": sent.replace(tzinfo=None),  # SQL Server returns naive UTC
    }
    repo, crm, starter = _Repo([row]), _Crm(), _Starter()
    reply_at = sent + timedelta(minutes=3)
    poller = WhatsAppReplyPoller(
        repo, _WhatsApp([_msg(2, sent), _msg(1, reply_at, "مهتم، اتصلوا بي")]), bitrix(crm), starter,
        SimpleNamespace(bitrix24_domain="crm.example.com"),
    )
    stats = await poller.run_once(now=sent + timedelta(minutes=5))

    assert stats == {"checked": 1, "replies": 1, "errors": 0}
    assert starter.deals == [900] and starter.leads == ["lead-1"]
    assert crm.comments[0][:2] == ("deal", 900) and "مهتم" in crm.comments[0][2]
    assert crm.tasks[0]["responsible_id"] == 14 and crm.tasks[0]["bindings"] == ["D_900"]
    assert repo.marked[0]["last_inbound_seen_at"] == reply_at and repo.marked[0]["new_replies"] == 1

    # Next pass: the watermark moved, nothing new.
    row["last_inbound_seen_at"] = reply_at
    repo.marked.clear()
    stats = await poller.run_once(now=sent + timedelta(minutes=10))
    assert stats["replies"] == 0 and len(crm.comments) == 1
    assert "last_inbound_seen_at" not in repo.marked[0]


async def test_poller_skips_a_contact_whose_messages_cannot_be_read() -> None:
    class Broken:
        async def messages(self, contact_id, *, size=20):
            raise SendPulseError("/whatsapp/chats/messages", "HTTP_500", retryable=True)

    repo = _Repo([{"phone": "1", "sendpulse_contact_id": "c", "last_inbound_seen_at": None}])
    poller = WhatsAppReplyPoller(repo, Broken(), bitrix(_Crm()), _Starter(), SimpleNamespace(bitrix24_domain="x"))
    assert await poller.run_once() == {"checked": 1, "replies": 0, "errors": 1}
    assert repo.marked == []


# ------------------------------------------------------------------ stage setup


class _StageCrm:
    def __init__(self) -> None:
        self.statuses = [
            {"STATUS_ID": "NEW", "NAME": "New Deal", "SORT": 30},
            {"STATUS_ID": "UC_1S3V5Q", "NAME": "Sent/Follow up", "SORT": 50},
        ]
        self.added: list[dict] = []

    async def list_statuses(self, entity_id):
        return list(self.statuses) if entity_id == "DEAL_STAGE" else []

    async def add_status(self, fields):
        self.added.append(fields)
        self.statuses.append({**fields})
        return len(self.statuses)

    async def list_deal_categories(self):
        return []


class _StageRepo:
    def __init__(self) -> None:
        self.keys: dict[str, str | None] = {}
        self.upserts = 0

    async def prune_stages(self, **kw):
        return 0

    async def upsert_stage(self, **kw):
        self.upserts += 1

    async def set_stage_key(self, *, entity_type, bitrix_stage_id, semantic_key):
        self.keys[bitrix_stage_id] = semantic_key
        return True


async def test_ensure_stages_creates_missing_ones_once_and_pins_their_meaning() -> None:
    crm, repo = _StageCrm(), _StageRepo()
    preview = await ensure_deal_stages(repo, bitrix(crm), dry_run=True)
    assert [s["action"] for s in preview["stages"]] == ["would_create", "would_create"] and crm.added == []

    first = await ensure_deal_stages(repo, bitrix(crm))
    assert [s["action"] for s in first["stages"]] == ["created", "created"]
    assert [(f["STATUS_ID"], f["SORT"]) for f in crm.added] == [("UC_MTGHELD", 35), ("UC_HESITANT", 55)]
    assert repo.keys == {"UC_MTGHELD": "meeting_held", "UC_HESITANT": "hesitant"}

    second = await ensure_deal_stages(repo, bitrix(crm))
    assert [s["action"] for s in second["stages"]] == ["exists", "exists"] and len(crm.added) == 2


async def test_ensure_stages_reuses_a_stage_created_by_hand_with_the_same_name() -> None:
    crm, repo = _StageCrm(), _StageRepo()
    crm.statuses.append({"STATUS_ID": "UC_ABC123", "NAME": "تم  الاجتماع", "SORT": 36})
    result = await ensure_deal_stages(repo, bitrix(crm))
    assert result["stages"][0] == {"name": "تم الاجتماع", "status_id": "UC_ABC123", "action": "exists"}
    assert [f["STATUS_ID"] for f in crm.added] == ["UC_HESITANT"]
    assert repo.keys["UC_ABC123"] == "meeting_held"
