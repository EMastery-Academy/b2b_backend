"""Editing WhatsApp texts: a new version waits for Meta while the previous one keeps going out."""

import pytest

from app.modules.integrations.infrastructure.sendpulse.client import SendPulseError
from app.modules.sales.application.whatsapp_editor import EditorError, WhatsAppEditor, candidates, from_named, to_named
from app.modules.sales.domain.whatsapp_catalog import CATALOG, resolve

pytestmark = pytest.mark.anyio
TEXT = "هلا {first_name}، وصلنا طلبكم من {company} ونتواصل معكم اليوم."


class Versions:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.deleted: dict[tuple[str, str], str] = {}

    async def list(self, key=None):
        return sorted((dict(r) for r in self.rows if key in (None, r["message_key"])), key=lambda r: -r["version"])

    async def add(self, row):
        self.rows.append({**row, "created_at": None})

    async def deletions(self):
        return dict(self.deleted)

    async def add_deletion(self, *, name, language, key, **_):
        self.deleted[(name, language)] = key

    async def remove_deletion(self, name, language):
        self.deleted.pop((name, language), None)


class Bot:
    """SendPulse: submitted templates wait as PENDING until ``decide``."""

    def __init__(self) -> None:
        self.live: dict[tuple[str, str], dict] = {}
        self.fail = False
        for entry in CATALOG.values():
            if entry.draft:
                self.put(entry.name, entry.draft, "APPROVED")

    def put(self, name, text, status):
        self.live[(name, "ar")] = {"id": f"id-{name}", "status": status, "components": [{"type": "BODY", "text": text}]}

    def decide(self, name, status):
        self.live[(name, "ar")]["status"] = status

    async def templates_by_key(self, *, refresh=False):
        return dict(self.live)

    async def create_template(self, payload):
        if self.fail:
            raise RuntimeError("SendPulse is down")
        assert (payload["name"], "ar") not in self.live
        self.live[(payload["name"], "ar")] = {"id": f"id-{payload['name']}", "status": "PENDING",
                                              "components": payload["components"]}
        return {}

    async def delete_template(self, template_id):
        if self.fail:
            raise SendPulseError("/whatsapp/templates", "HTTP_500", retryable=True)
        self.live = {key: row for key, row in self.live.items() if row["id"] != template_id}


@pytest.fixture
def desk():
    versions, bot = Versions(), Bot()
    return WhatsAppEditor(versions, bot, overrides={}, custom={}, links={"articles": "https://x.com"}), versions, bot


def test_names_and_numbers_round_trip_for_every_message() -> None:
    for entry in CATALOG.values():
        if entry.draft:
            body, params = from_named(to_named(entry.draft, entry.body_params))
            assert (body, tuple(params)) == (entry.draft, entry.body_params), entry.key


async def test_switches_only_when_meta_approves(desk) -> None:
    editor, versions, bot = desk
    out = await editor.save("sa_welcome", TEXT, actor="a@x.com")
    assert out["sending_version"] == 0 and out["versions"][0]["status"] == "PENDING"
    assert out["versions"][0]["text"] == TEXT and versions.rows[0]["params"] == ["first_name", "company"]
    name = versions.rows[0]["template_name"]
    bot.decide(name, "REJECTED")
    assert (await editor.message("sa_welcome"))["sending_version"] == 0
    bot.decide(name, "APPROVED")
    assert (await editor.message("sa_welcome"))["sending_version"] == 1
    order = candidates(resolve("sa_welcome"), await versions.list("sa_welcome"))
    assert [item.name for item in order] == [name, "sa_welcome_v2"]


async def test_restore_needs_no_new_template(desk) -> None:
    editor, versions, bot = desk
    await editor.save("sa_welcome", TEXT, actor=None)
    bot.decide(versions.rows[0]["template_name"], "APPROVED")
    before = len(bot.live)
    out = await editor.restore("sa_welcome", 0, actor="b@x.com")
    assert out["sending_version"] == 2 and out["versions"][0]["restored_from"] == 0 and len(bot.live) == before
    assert out["versions"][0]["template"] == "sa_welcome_v2"


@pytest.mark.parametrize(("text", "problem"), [
    ("{first_name} أهلًا بكم معنا.", "starts or ends"),
    ("هلا {first_name}، الموعد {meeting_date} مؤكد.", "cannot be used"),  # this message has no meeting
    ("هلا {first_name}، احجزوا https://emastryacademy.bitrix24.site/a/?b24form_user=1 الآن.", "booking"),
    ("هلا {{1}}، أهلًا بكم معنا.", "placeholders"),
])
async def test_bad_texts_never_reach_meta(desk, text, problem) -> None:
    editor, versions, bot = desk
    before = len(bot.live)
    with pytest.raises(EditorError) as error:
        await editor.save("sa_welcome", text, actor=None)
    assert error.value.code == "invalid" and problem in str(error.value).lower()
    assert not versions.rows and len(bot.live) == before


async def test_failed_submission_stores_nothing_and_unchanged_is_refused(desk) -> None:
    editor, versions, bot = desk
    same = to_named(CATALOG["sa_welcome"].draft, CATALOG["sa_welcome"].body_params)
    with pytest.raises(EditorError) as error:
        await editor.save("sa_welcome", same, actor=None)
    assert error.value.code == "unchanged"
    bot.fail = True
    with pytest.raises(RuntimeError):
        await editor.save("sa_welcome", TEXT, actor=None)
    assert not versions.rows


async def test_a_name_used_on_the_bot_is_not_reused(desk) -> None:
    editor, versions, bot = desk
    bot.put("sa_welcome_e1", "old", "APPROVED")
    await editor.save("sa_welcome", TEXT, actor=None)
    assert versions.rows[0]["template_name"] == "sa_welcome_e1_2"


async def test_lists_every_message_even_without_the_bot() -> None:
    editor = WhatsAppEditor(Versions(), None, overrides={}, custom={}, links={})
    rows = {row["key"]: row for row in await editor.messages()}
    assert set(rows) == set(CATALOG) and rows["sa_welcome"]["used_in"] == ["registered"]
    assert {v["name"] for v in rows["sa_booked_card"]["variables"]} >= {"meeting_link", "company"}
