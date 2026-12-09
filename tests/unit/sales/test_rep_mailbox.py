"""Customer emails from the responsible rep's Bitrix mailbox (crm.activity.add)."""

from types import SimpleNamespace

import pytest

from app.modules.integrations.infrastructure.bitrix.client import BitrixError
from app.modules.messaging.infrastructure.b2b_emails import SalesEmailContext
from app.modules.sales.workflows import activities
from app.modules.sales.workflows.activities import _RepMailboxUnavailable, _send_from_rep_mailbox, _Target
from tests.unit.sales.crm_fakes import bitrix, crm_record, user as crm_user

pytestmark = pytest.mark.anyio

SETTINGS = SimpleNamespace(
    support_from_email="support@masteryacademy.site",
    notifications_logo_url="https://x/logo.svg",
    notifications_base_url="https://masteryacademy.site",
    invoice_website="masteryacademy.site",
    crm_email_reply_to=None,
    notifications_reply_to=None,
    crm_email_from=None,
    notifications_from_email="notifications@masteryacademy.site",
    crm_email_from_name="Mastery Academy",
)
CMD = {"workflow_id": "crm-lead-1", "step_key": "welcome_email"}
CTX = SalesEmailContext(recipient_name="سارة", company="النخبة")


class FakeCrm:
    def __init__(self, *, existing=None, fail=None, created_on_fail=False):
        self.existing = existing
        self.fail = fail
        self.created_on_fail = created_on_fail
        self.sent = []

    async def find_activity_by_origin(self, origin):
        return self.existing

    async def send_email_activity(self, **kwargs):
        self.sent.append(kwargs)
        if self.fail:
            if self.created_on_fail:
                self.existing = 77
            raise self.fail
        return 501


def _target(entity="lead", record=None, assigned=14):
    return _Target(
        entity=entity, bitrix_id=3386, record=crm_record(entity, {"ID": "3386", **(record or {})}), lead_row=None,
        customer_email="sara@elite.sa", customer_phone=None, customer_name="سارة",
        company="النخبة", assigned_user_id=assigned,
    )


@pytest.fixture(autouse=True)
def _rep(monkeypatch):
    async def user(user_id):
        return crm_user("Ebrahim A", "ebrahim@emasteryacademy.com") if user_id == 14 else None

    monkeypatch.setattr(activities, "_user", user)


async def test_lead_email_goes_out_from_the_rep_mailbox() -> None:
    crm = FakeCrm()
    assert await _send_from_rep_mailbox(bitrix(crm), CMD, _target(), SETTINGS, "lead_welcome", CTX) == "501"
    sent = crm.sent[0]
    assert sent["message_from"] == "Ebrahim A <ebrahim@emasteryacademy.com>"
    assert sent["owner_type_id"] == 1 and sent["responsible_id"] == 14
    assert sent["communication"]["ENTITY_TYPE_ID"] == 1 and sent["communication"]["VALUE"] == "sara@elite.sa"
    assert 'dir="rtl"' in sent["html"]


async def test_already_sent_email_is_not_sent_again() -> None:
    crm = FakeCrm(existing=33)
    assert await _send_from_rep_mailbox(bitrix(crm), CMD, _target(), SETTINGS, "lead_welcome", CTX) == "33"
    assert crm.sent == []


async def test_error_after_bitrix_sent_it_does_not_fall_back() -> None:
    crm = FakeCrm(fail=BitrixError("crm.activity.add", "NETWORK", retryable=True), created_on_fail=True)
    assert await _send_from_rep_mailbox(bitrix(crm), CMD, _target(), SETTINGS, "lead_welcome", CTX) == "77"


async def test_bitrix_refusal_falls_back_to_central_sender() -> None:
    crm = FakeCrm(fail=BitrixError("crm.activity.add", "ERROR_CORE", "sender not allowed"))
    with pytest.raises(_RepMailboxUnavailable, match="ERROR_CORE"):
        await _send_from_rep_mailbox(bitrix(crm), CMD, _target(), SETTINGS, "lead_welcome", CTX)


async def test_rep_without_email_falls_back() -> None:
    with pytest.raises(_RepMailboxUnavailable, match="no_rep_email"):
        await _send_from_rep_mailbox(bitrix(FakeCrm()), CMD, _target(assigned=99), SETTINGS, "lead_welcome", CTX)


async def test_deal_uses_its_contact_or_falls_back() -> None:
    crm = FakeCrm()
    await _send_from_rep_mailbox(bitrix(crm), CMD, _target("deal", {"CONTACT_ID": "812"}), SETTINGS, "proposal_sent", CTX)
    assert crm.sent[0]["owner_type_id"] == 2 and crm.sent[0]["communication"]["ENTITY_ID"] == 812
    with pytest.raises(_RepMailboxUnavailable, match="deal_without_contact"):
        await _send_from_rep_mailbox(bitrix(FakeCrm()), CMD, _target("deal", {}), SETTINGS, "proposal_sent", CTX)
