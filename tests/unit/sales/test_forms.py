"""Landing-page form webhook (Framer): signature, field extraction, notification + fallback."""

import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from app.modules.sales.application.forms import FormNotifier, build_notification
from app.modules.sales.domain.forms import (
    extract_contact,
    framer_signature,
    load_forms,
    verify_framer_signature,
)

pytestmark = pytest.mark.anyio
SECRET = "s" * 40


def test_framer_signature_is_hmac_of_body_plus_submission_id() -> None:
    body = b'{"Name":"Sara"}'
    signature = framer_signature(SECRET, body, "sub_1")
    assert signature.startswith("sha256=") and len(signature) == 71
    assert verify_framer_signature(SECRET, body, "sub_1", signature)
    assert not verify_framer_signature(SECRET, body, "sub_2", signature)  # id is part of the signature
    assert not verify_framer_signature(SECRET, body + b" ", "sub_1", signature)
    assert not verify_framer_signature(SECRET, body, "sub_1", None)


def test_default_form_and_overrides() -> None:
    forms = load_forms('{"integrated-marketing": {"forward_url": "https://hooks.zapier.com/x"}, "bad": 3}',
                       json.dumps({"integrated-marketing": SECRET}))
    form = forms["integrated-marketing"]
    assert form.title == "صفحة التسويق المتكامل"
    assert form.notify == ("hossam.anwar@emasteryacademy.com",) and form.fallback == ("b.saleh@emasteryacademy.com",)
    assert form.forward_url == "https://hooks.zapier.com/x" and form.secret == SECRET
    assert load_forms(None, None)["integrated-marketing"].secret is None


def test_contact_extraction_from_arabic_and_english_field_names() -> None:
    contact = extract_contact({
        "الاسم الكامل": "سارة أحمد", "اسم الشركة": "النخبة", "رقم الجوال": "+966551234567",
        "البريد الإلكتروني": "sara@elite.sa", "الخدمة": "تسويق متكامل",
    })
    assert contact == {"full_name": "سارة أحمد", "email": "sara@elite.sa", "phone": "+966551234567", "company": "النخبة"}
    english = extract_contact({"Name": "Ali", "Work Email": "ali@x.co", "Phone": "0551", "Company": "X"})
    assert english == {"full_name": "Ali", "email": "ali@x.co", "phone": "0551", "company": "X"}
    assert extract_contact({"anything": "omar@x.io"})["email"] == "omar@x.io"  # recognised by value


SETTINGS = SimpleNamespace(
    crm_forms="{}", crm_form_secrets="{}", notifications_logo_url="https://x/logo.svg", notifications_base_url="https://x",
    invoice_website="x", support_from_email="support@x.y", crm_email_from=None, notifications_from_email="n@x.y",
    crm_email_from_name="أكاديمية ماستري | الأعمال",
)
ROW = {
    "submission_id": "11111111-1111-1111-1111-111111111111", "form_key": "integrated-marketing",
    "payload_json": json.dumps({"الاسم": "سارة", "البريد الإلكتروني": "sara@elite.sa"}, ensure_ascii=False),
    "full_name": "سارة", "email": "sara@elite.sa", "phone": None, "created_at": datetime(2026, 12, 1, 15, 0),
    "forwarded_at": None,
}


class Repo:
    def __init__(self) -> None:
        self.marks: list[dict] = []
        self.attempts = 0

    async def bump_form_attempts(self, submission_id):
        self.attempts += 1

    async def mark_form_submission(self, submission_id, **values):
        self.marks.append(values)


class Sender:
    def __init__(self, failing=()) -> None:
        self.failing = set(failing)
        self.sent = []

    async def send(self, email):
        if email.to in self.failing:
            raise RuntimeError("smtp down")
        self.sent.append(email)
        return "re_1"


def test_notification_lists_every_field_and_replies_to_the_customer() -> None:
    form = load_forms(None, None)["integrated-marketing"]
    email = build_notification(SETTINGS, form, ROW, "hossam.anwar@emasteryacademy.com")
    assert email.subject == "طلب جديد من صفحة التسويق المتكامل: سارة"
    assert "sara@elite.sa" in email.html and "البريد الإلكتروني" in email.html
    assert email.reply_to == "sara@elite.sa"


async def test_notify_goes_to_ebrahim() -> None:
    repo, sender = Repo(), Sender()
    assert await FormNotifier(repo, sender, SETTINGS).notify(ROW) == "notified"
    assert [e.to for e in sender.sent] == ["hossam.anwar@emasteryacademy.com"]
    assert repo.marks[-1]["status"] == "notified" and repo.marks[-1]["notified_to"] == "hossam.anwar@emasteryacademy.com"


async def test_fallback_recipient_when_the_primary_send_fails() -> None:
    repo, sender = Repo(), Sender(failing={"hossam.anwar@emasteryacademy.com"})
    assert await FormNotifier(repo, sender, SETTINGS).notify(ROW) == "notified"
    assert [e.to for e in sender.sent] == ["b.saleh@emasteryacademy.com"]
    assert "hossam.anwar@emasteryacademy.com: smtp down" in repo.marks[-1]["last_error"]


async def test_everything_failing_is_left_for_the_worker_retry() -> None:
    repo = Repo()
    sender = Sender(failing={"hossam.anwar@emasteryacademy.com", "b.saleh@emasteryacademy.com"})
    assert await FormNotifier(repo, sender, SETTINGS).notify(ROW) == "failed"
    assert repo.marks[-1]["status"] == "failed" and repo.attempts == 1


async def test_forward_posts_the_raw_fields_when_configured() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "success"})

    settings = SimpleNamespace(**{**vars(SETTINGS), "crm_forms": '{"integrated-marketing": {"forward_url": "https://hooks.example/x"}}'})
    repo = Repo()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        assert await FormNotifier(repo, Sender(), settings, http=http).forward(ROW) is True
    assert seen == [{"الاسم": "سارة", "البريد الإلكتروني": "sara@elite.sa"}]
    assert "forwarded_at" in repo.marks[-1]
    assert await FormNotifier(repo, Sender(), SETTINGS).forward(ROW) is False  # off by default


def test_integrated_marketing_leads_go_to_hossam() -> None:
    form = load_forms(None, None)["integrated-marketing"]
    assert form.bitrix_enabled and form.bitrix_assigned_by_id == 16
