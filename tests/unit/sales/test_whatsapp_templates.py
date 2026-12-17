"""Staff's templates: drafts, review, and deleting without silencing a message customers still get."""

import json

import pytest

from app.modules.integrations.infrastructure.sendpulse.client import SendPulseError
from app.modules.sales.application.whatsapp_editor import EditorError, WhatsAppEditor
from app.modules.sales.application.whatsapp_templates import TemplateDesk, spec_of
from app.modules.sales.application.whatsapp_usage import collect
from app.modules.sales.domain.whatsapp_catalog import CATALOG, build_components, check_custom, draft_payload, parse_custom
from app.modules.sales.domain.whatsapp_review import review
from app.modules.sales.workflows import activities
from tests.unit.sales.test_whatsapp_editor import Bot, Versions

pytestmark = pytest.mark.anyio
TEXT = "هلا {first_name}، وصلنا طلبكم من {company} ونتواصل معكم اليوم."
USE = {"kind": "journey", "key": "registered", "name": {"ar": "سجّل", "en": "Registered"}}
BUTTONS = [{"type": "QUICK_REPLY", "text": "مهتم"}, {"type": "URL", "text": "الموقع", "url": "https://x.com/a"}]


class Store:
    def __init__(self) -> None:
        self.specs: dict = {}

    async def read(self):
        return json.loads(json.dumps(self.specs))

    async def write(self, specs):
        self.specs = specs


class World:
    def __init__(self) -> None:
        self.versions, self.bot, self.store = Versions(), Bot(), Store()
        self.uses: dict | None = {"sa_welcome": [USE]}
        self.desk = TemplateDesk(self.editor, self.versions, self.bot, self.store, links={}, actor="a@b.c")

    def editor(self, custom=None):
        if custom is None:
            custom = parse_custom(json.dumps(self.store.specs))
        return WhatsAppEditor(self.versions, self.bot, overrides={}, custom=custom, links={}, uses=self.uses)


@pytest.fixture
def world():
    return World()


async def refused(call, code: str) -> EditorError:
    with pytest.raises(EditorError) as caught:
        await call
    assert caught.value.code == code, caught.value.problems
    return caught.value


# ------------------------------------------------------------------ writing and review


async def test_draft_then_review_with_header_footer_and_buttons(world) -> None:
    spec = spec_of(category="MARKETING", text=TEXT, header="عرض", footer="ماستري", buttons=BUTTONS)
    out = await world.desk.create("new_offer", spec)
    assert out["draft"] and out["sending_version"] is None and ("new_offer", "ar") not in world.bot.live

    await world.desk.update_draft("new_offer", {**spec, "footer": "ماستري للأعمال"})
    out = await world.desk.submit("new_offer")
    assert not out["draft"] and out["versions"][0]["status"] == "PENDING"
    parts = world.bot.live[("new_offer", "ar")]["components"]
    assert [p["type"] for p in parts] == ["HEADER", "BODY", "FOOTER", "BUTTONS"]
    assert parts[2]["text"] == "ماستري للأعمال" and parts[3]["buttons"] == BUTTONS
    await refused(world.desk.update_draft("new_offer", spec), "conflict")
    await refused(world.desk.submit("new_offer"), "conflict")

    # A new text keeps the header, the footer and the buttons, and can be sent.
    world.bot.decide("new_offer", "APPROVED")
    await world.editor().save("new_offer", "أهلًا {first_name}، عندنا جديد.", actor=None)
    live = world.bot.live[("new_offer_e1", "ar")]
    assert [p["type"] for p in live["components"]] == ["HEADER", "BODY", "FOOTER", "BUTTONS"]


async def test_the_draft_survives_a_refused_submission(world) -> None:
    await world.desk.create("new_offer", spec_of(category="UTILITY", text=TEXT))
    world.bot.fail = True
    with pytest.raises(RuntimeError):
        await world.desk.submit("new_offer")
    assert "new_offer" in world.store.specs and (await world.editor().message("new_offer"))["draft"]


async def test_a_name_on_the_bot_even_another_campaigns_is_refused(world) -> None:
    world.bot.put("other_campaign", "x", "APPROVED")
    await refused(world.desk.create("other_campaign", spec_of(category="UTILITY", text=TEXT)), "conflict")
    await refused(world.desk.create("sa_welcome", spec_of(category="UTILITY", text=TEXT)), "invalid")


@pytest.mark.parametrize(("extra", "problem"), [
    ({"header": "x" * 61}, "header"),
    ({"footer": "هلا {first_name}"}, "footer"),
    ({"buttons": [{"type": "URL", "text": "x", "url": "http://x.com"}]}, "link"),
    ({"buttons": [{"type": "URL", "text": "x", "url": "https://x.com/{{1}}"}]}, "link"),
    ({"buttons": [{"type": "QUICK_REPLY", "text": ""}]}, "button text"),
    ({"buttons": [{"type": "QUICK_REPLY", "text": "نعم"}] * 2}, "its own text"),
    ({"buttons": [BUTTONS[0], BUTTONS[1], {"type": "QUICK_REPLY", "text": "لا"}]}, "together"),
    ({"buttons": [{"type": "URL", "text": "احجز", "url": "https://b24-x.bitrix24.site/crm_form/"}]}, "body"),
])
async def test_extras_meta_would_refuse(extra, problem) -> None:
    assert any(problem in p for p in check_custom("new_offer", {"category": "UTILITY", "body": "هلا", "params": [], **extra}))


async def test_templates_saved_before_the_extras_still_work() -> None:
    entry = parse_custom('{"old_one": {"category": "UTILITY", "body": "هلا {{1}} بك", "params": ["first_name"]}}')["old_one"]
    payload = draft_payload(entry)
    assert [p["type"] for p in payload["components"]] == ["BODY"]
    live = {"status": "APPROVED", "components": [*payload["components"], {"type": "BUTTONS", "buttons": BUTTONS}]}
    assert len(build_components(entry, live, {"first_name": "سارة"})) == 1  # fixed buttons need nothing from us


# ------------------------------------------------------------------ before Meta sees it


async def test_the_template_meta_rejected_would_have_been_flagged(world) -> None:
    """mastery_release_check_1217 (2026-12-17): the rejection emailed the managers."""
    spec = spec_of(category="MARKETING", text="هلا {first_name}، رسالة تحقق داخلية.", header="تحقق", footer="ماستري",
                   buttons=BUTTONS)
    out = await world.desk.review("new_offer", spec)
    assert out["problems"] == [] and [w["code"] for w in out["warnings"]] == ["short_text", "never_approved"]
    assert out["warnings"][1]["parts"] == ["footer", "header", "link_button", "reply_button"]
    assert world.store.specs == {} and ("new_offer", "ar") not in world.bot.live


async def test_every_text_meta_approved_passes_the_check(world) -> None:
    for entry in CATALOG.values():
        if entry.draft:
            others = {k: v for k, v in world.bot.live.items() if k[0] != entry.name}
            assert review(draft_payload(entry), others) == ([], []), entry.key


async def test_a_copy_of_any_template_on_the_number_is_never_sent(world) -> None:
    world.bot.put("other_campaign", "هلا  {{1}}، عرضنا لكم هذا الأسبوع.", "APPROVED")
    spec = spec_of(category="UTILITY", text="هلا {first_name}، عرضنا لكم هذا الأسبوع.")
    await world.desk.create("new_offer", spec)
    assert "other_campaign" in (await world.desk.review("new_offer", spec))["problems"][0]
    await refused(world.desk.submit("new_offer"), "invalid")
    await refused(world.editor().save("sa_welcome", "هلا {first_name}، عرضنا لكم هذا الأسبوع.", actor=None), "invalid")
    assert not [n for n, _ in world.bot.live if n in ("new_offer", "sa_welcome_e1")] and world.versions.rows == []


async def test_a_new_text_asks_for_the_category_meta_gave_the_current_one(world) -> None:
    entry = CATALOG["sa_won"]
    assert entry.category == "UTILITY"
    world.bot.live[(entry.name, "ar")]["category"] = "MARKETING"
    out = await world.editor().save("sa_won", TEXT, actor=None)
    assert out["category"] == "MARKETING" and world.versions.rows[0]["category"] == "MARKETING"


# ------------------------------------------------------------------ deleting


async def test_the_last_text_of_a_used_message_stays(world) -> None:
    version = (await world.editor().message("sa_welcome"))["versions"][-1]
    assert not version["can_delete"] and version["delete_blocked_by"]["uses"] == [USE]
    await refused(world.desk.delete_version("sa_welcome", 0), "in_use")
    assert ("sa_welcome_v2", "ar") in world.bot.live or any(n.startswith("sa_welcome") for n, _ in world.bot.live)


async def test_deleting_the_sent_text_moves_customers_to_the_replacement(world) -> None:
    await world.editor().save("sa_welcome", TEXT, actor=None)
    world.bot.decide("sa_welcome_e1", "APPROVED")
    newest = (await world.editor().message("sa_welcome"))["versions"][0]
    assert newest["can_delete"] and newest["replacement"] == {"message": "sa_welcome", "version": 0}

    out = await world.desk.delete_version("sa_welcome", 1)
    assert out["sending_version"] == 0 and out["versions"][0]["status"] == "DELETED"
    assert ("sa_welcome_e1", "ar") not in world.bot.live
    assert not out["versions"][-1]["can_delete"]  # now it is the last one
    # The same wording may come back, under a name never used before.
    out = await world.editor().save("sa_welcome", TEXT, actor=None)
    assert out["versions"][0]["template"] == "sa_welcome_e2"
    await refused(world.editor().restore("sa_welcome", 1, actor=None), "conflict")


async def test_a_fallback_message_is_protected_for_the_message_that_needs_it(world) -> None:
    world.uses = {"sa_booked_card": [USE]}
    name = world.editor()._entry("sa_booked_card").name
    fallback = world.editor()._entry("meeting_confirmed")
    world.bot.live[(fallback.name, fallback.language)] = {"id": "f", "status": "APPROVED", "components": [
        {"type": "BODY", "text": " ".join(f"{{{{{n + 1}}}}}" for n in range(len(fallback.body_params)))}]}
    card = (await world.editor().message("sa_booked_card"))["versions"][-1]
    assert card["can_delete"] and card["replacement"]["message"] == "meeting_confirmed"
    world.bot.decide(name, "REJECTED")
    blocked = (await world.editor().message("meeting_confirmed"))["versions"][-1]["delete_blocked_by"]
    assert blocked["code"] == "last_text" and blocked["message"] == "sa_booked_card"


async def test_restored_texts_share_one_template(world) -> None:
    await world.editor().save("sa_welcome", TEXT, actor=None)
    world.bot.decide("sa_welcome_e1", "APPROVED")
    await world.editor().save("sa_welcome", TEXT + " شكرًا", actor=None)
    await world.editor().restore("sa_welcome", 1, actor=None)
    out = await world.desk.delete_version("sa_welcome", 1)
    assert [v["status"] for v in out["versions"][:3]] == ["DELETED", "PENDING", "DELETED"] and out["sending_version"] == 0


async def test_another_campaigns_template_is_never_deleted(world) -> None:
    world.bot.put("other_campaign", "x", "APPROVED")
    assert [t["template"] for t in await world.editor().other_templates()] == ["other_campaign"]
    await refused(world.desk._delete(world.editor(), "other_campaign", "ar"), "not_ours")
    assert ("other_campaign", "ar") in world.bot.live


async def test_nothing_is_deleted_when_the_uses_or_the_bot_are_unreadable(world) -> None:
    world.uses = None
    await refused(world.desk.delete_version("sa_welcome", 0), "unavailable")
    world.uses = {}
    world.bot.fail = True
    with pytest.raises(SendPulseError):
        await world.desk.delete_version("sa_welcome", 0)
    assert world.versions.deleted == {}  # still sent, because it is still there


async def test_the_same_name_in_another_language_blocks(world) -> None:
    world.uses = {}
    name = world.editor()._entry("sa_welcome").name
    world.bot.live[(name, "en")] = {"id": "en", "status": "APPROVED", "components": []}
    blocked = (await world.editor().message("sa_welcome"))["versions"][-1]["delete_blocked_by"]
    assert blocked["code"] == "other_language"


async def test_removing_a_custom_message_takes_all_its_templates(world) -> None:
    await world.desk.create("new_offer", spec_of(category="UTILITY", text=TEXT))
    await world.desk.submit("new_offer")
    await world.editor().save("new_offer", TEXT + " شكرًا", actor=None)
    world.uses = {"new_offer": [USE]}
    await refused(world.desk.delete_message("new_offer"), "in_use")
    world.uses = {}
    assert sorted(await world.desk.delete_message("new_offer")) == ["new_offer", "new_offer_e1"]
    assert "new_offer" not in world.store.specs and not [n for n, _ in world.bot.live if n.startswith("new_offer")]
    await refused(world.desk.create("new_offer", spec_of(category="UTILITY", text=TEXT)), "conflict")  # never reused
    await refused(world.desk.delete_message("sa_welcome"), "not_found")


async def test_senders_skip_a_deleted_template_their_cache_still_lists(monkeypatch) -> None:
    class Cached:
        async def templates_by_key(self):
            return {("a", "ar"): {}, ("b", "ar"): {}}

    async def deleted():
        return {("a", "ar")}

    monkeypatch.setattr(activities, "deleted_whatsapp_templates", deleted)
    assert list(await activities._whatsapp_live(Cached())) == [("b", "ar")]


# ------------------------------------------------------------------ what counts as used


def _graph(*templates: str) -> dict:
    return {"nodes": [{"id": str(i), "type": "whatsapp", "props": {"template": t}} for i, t in enumerate(templates)]}


async def test_uses_cover_drafts_running_versions_flows_and_aliases() -> None:
    from app.core.config import Settings

    settings = Settings()
    rows = {"registered": {"published": _graph("sa_welcome"), "draft": _graph("only_in_draft")}}
    uses = collect(settings, rows, [("won", _graph("only_running"))],
                   [{"template": "lead_welcome", "flow_id": "f1", "name": "حملة"}])
    assert uses["only_in_draft"][0]["key"] == "registered" and uses["only_running"][0]["key"] == "won"
    assert {u["kind"] for u in uses["sa_welcome"]} == {"journey", "flow"}  # lead_welcome is sent as sa_welcome
    assert "sa_booked_card" in uses and "sa_no_answer" in uses
    assert "only_in_flow" not in uses
