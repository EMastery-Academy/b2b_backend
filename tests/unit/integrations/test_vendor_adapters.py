"""ActiveCampaign / SendPulse port adapters over fake clients."""

from __future__ import annotations

import pytest

from app.modules.integrations.domain.models import MarketingContact, WhatsAppTemplateMessage
from app.modules.integrations.infrastructure.activecampaign.client import ActiveCampaignError
from app.modules.integrations.infrastructure.activecampaign.platform import ActiveCampaignPlatform
from app.modules.integrations.infrastructure.sendpulse.email import SendPulseEmailSender
from app.modules.integrations.infrastructure.sendpulse.whatsapp import SendPulseWhatsApp
from app.modules.messaging.domain.models import OutboundEmail

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeAC:
    def __init__(self, *, event_error: bool = False) -> None:
        self.calls: list[tuple] = []
        self.event_error = event_error

    async def sync_contact(self, email, **kwargs):
        self.calls.append(("sync", email, kwargs))
        return "c1"

    async def add_tags(self, contact_id, names):
        self.calls.append(("tags", contact_id, names))
        return names

    async def subscribe(self, contact_id, list_id):
        self.calls.append(("list", contact_id, list_id))

    async def track_event(self, **kwargs):
        if self.event_error:
            raise ActiveCampaignError("/event", "HTTP_500", "x")
        self.calls.append(("event", kwargs["event"], kwargs["email"]))


async def test_activecampaign_sync_tags_list_and_event() -> None:
    client = FakeAC()
    platform = ActiveCampaignPlatform(client, list_id="11", account_id="1", event_key="k", webhook_token="w")
    result = await platform.sync_contact(
        MarketingContact(email="a@b.test", full_name="Sara Ali", phone="+9665", fields={"SA_SEGMENT": "manager"}),
        tags=["B2B", "SA-Registered"], subscribe=True, event="sa_registered",
    )
    assert (result.contact_id, result.tags_applied, result.event_sent) == ("c1", 2, "sa_registered")
    sync = client.calls[0]
    assert sync[2]["first_name"] == "Sara" and sync[2]["last_name"] == "Ali" and sync[2]["fields"] == {"SA_SEGMENT": "manager"}
    assert ("list", "c1", "11") in client.calls
    assert platform.verify_webhook("w") and not platform.verify_webhook("x") and not platform.verify_webhook(None)


async def test_activecampaign_event_is_best_effort() -> None:
    no_tracking = ActiveCampaignPlatform(FakeAC())
    assert (await no_tracking.sync_contact(MarketingContact(email="a@b.test"), event="x")).event_sent is None
    failing = ActiveCampaignPlatform(FakeAC(event_error=True), account_id="1", event_key="k")
    assert await failing.track_event("a@b.test", "x") is False
    assert not ActiveCampaignPlatform(FakeAC()).verify_webhook("")


class FakeSendPulse:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_template(self, **kwargs):
        self.sent.append(kwargs)
        return {"id": "m1"}

    async def send_email(self, **kwargs):
        self.sent.append(kwargs)
        return "e1"

    async def contact_by_phone(self, phone):
        return {"id": "ct"} if phone == "966" else None

    async def messages(self, contact_id, *, size=20):
        return [{"id": "1"}]

    async def templates(self):
        return [{"name": "t"}]


async def test_sendpulse_whatsapp() -> None:
    client = FakeSendPulse()
    sender = SendPulseWhatsApp(client)
    receipt = await sender.send_template(
        WhatsAppTemplateMessage(phone="966", template="welcome", components=({"type": "body"},))
    )
    assert (receipt.provider, receipt.message_id) == ("sendpulse", "m1")
    assert client.sent[0] == {"phone": "966", "name": "welcome", "language": "ar", "components": [{"type": "body"}]}
    assert await sender.contact_by_phone("966") == {"id": "ct"} and await sender.contact_by_phone("1") is None
    assert await sender.messages("ct") and await sender.list_templates()


async def test_sendpulse_email_defaults() -> None:
    client = FakeSendPulse()
    sender = SendPulseEmailSender(client, from_email="sales@x.test", from_name="Sales", reply_to="r@x.test")
    receipt = await sender.send(OutboundEmail(to="c@y.test", subject="s", html="<p/>"))
    assert receipt.message_id == "e1"
    sent = client.sent[0]
    assert (sent["from_email"], sent["from_name"], sent["reply_to"], sent["text"]) == ("sales@x.test", "Sales", "r@x.test", "")
