from datetime import datetime, timezone

from tests.unit.sales.crm_fakes import lead_fields
from app.modules.sales.domain.models import (
    BookingLead,
    DealStage,
    LeadStage,
    guess_semantic_key,
    pick_assignee,
    resolve_deal_stage,
    resolve_lead_stage,
    same_phone,
    split_full_name,
)
from app.modules.sales.domain.policies import BusinessCalendar

RIYADH = BusinessCalendar().tz


def _lead(**overrides) -> BookingLead:
    values = dict(
        company="شركة النخبة",
        full_name="عبد الله محمد الشهري",
        phone="+966501234567",
        email="ceo@elite.sa",
        employees_band="11-30",
        sales_employees=8,
        country_code="SA",
        country_name="Saudi Arabia",
    )
    values.update(overrides)
    return BookingLead(**values)


def test_split_full_name_keeps_arabic_compound_first_names() -> None:
    assert split_full_name("عبد الله محمد الشهري") == ("عبد الله", "محمد الشهري")
    assert split_full_name("أبو بكر") == ("أبو بكر", "")
    assert split_full_name("Sara Ali Hassan") == ("Sara", "Ali Hassan")


def test_build_lead_fields_matches_landing_mapping_and_tags_origin() -> None:
    fields = lead_fields(_lead(website="https://elite.sa"), origin_id="uuid-1", assigned_user_id=14)
    assert fields["TITLE"] == fields["COMPANY_TITLE"] == "شركة النخبة"
    assert fields["NAME"] == "عبد الله" and fields["LAST_NAME"] == "محمد الشهري"
    assert fields["UF_CRM_1762884821"] == "294"
    assert fields["UF_CRM_1762887230142"] == "322"
    assert fields["ORIGINATOR_ID"] == "mastery-backend" and fields["ORIGIN_ID"] == "uuid-1"
    assert fields["ASSIGNED_BY_ID"] == 14
    assert fields["WEB"][0]["VALUE"] == "https://elite.sa"
    assert fields["SOURCE_DESCRIPTION"].startswith("B2B Sales Academy")


def test_small_band_has_no_enum_and_other_countries_no_country_enum() -> None:
    fields = lead_fields(_lead(employees_band="1-10", country_code="EG"), origin_id="x", assigned_user_id=None)
    assert "UF_CRM_1762884821" not in fields
    assert "UF_CRM_1762887230142" not in fields
    assert "ASSIGNED_BY_ID" not in fields


def test_stage_resolution_prefers_map_then_defaults_then_semantics() -> None:
    assert resolve_lead_stage("UC_ABC", {"UC_ABC": "contacted"}) is LeadStage.CONTACTED
    assert resolve_lead_stage("IN_PROCESS", {}) is LeadStage.CONTACT_ATTEMPT
    assert resolve_lead_stage("UC_X", {}, "F") is LeadStage.JUNK
    assert resolve_lead_stage("UC_X", {}) is None
    assert resolve_deal_stage("C3:WON", {}) is DealStage.WON
    assert resolve_deal_stage("C3:UC_1", {"C3:UC_1": "proposal"}) is DealStage.PROPOSAL
    assert guess_semantic_key("deal", "C3:UC_9", "عرض السعر", None) == "proposal"
    # A synced stage left without a key means "no automation", never the Bitrix default.
    assert resolve_deal_stage("PREPAYMENT_INVOICE", {"PREPAYMENT_INVOICE": None}) is None
    assert resolve_deal_stage("PREPAYMENT_INVOICE", {}) is DealStage.PROPOSAL
    assert resolve_lead_stage("UC_GXBGJR", {"UC_GXBGJR": "meeting"}) is LeadStage.MEETING


def test_pick_assignee_is_stable() -> None:
    assert pick_assignee([14], "any") == 14
    assert pick_assignee([], "any") is None
    assert pick_assignee([1, 2, 3], "lead-a") == pick_assignee([1, 2, 3], "lead-a")


def test_business_days_skip_friday_and_saturday() -> None:
    calendar = BusinessCalendar()
    thursday_noon = datetime(2026, 12, 3, 12, 0, tzinfo=RIYADH)  # Thursday
    due = calendar.add_business_days(thursday_noon, 1).astimezone(RIYADH)
    assert due.weekday() == 6 and due.hour == 12  # Sunday, same time


def test_business_hours_roll_over_closing_time_and_weekend() -> None:
    calendar = BusinessCalendar()
    thursday_late = datetime(2026, 12, 3, 16, 0, tzinfo=RIYADH)
    due = calendar.add_business_hours(thursday_late, 2).astimezone(RIYADH)
    assert (due.weekday(), due.hour) == (6, 10)  # 1h Thursday + 1h Sunday
    friday = datetime(2026, 12, 4, 10, 0, tzinfo=RIYADH)
    assert calendar.add_business_hours(friday, 1).astimezone(RIYADH).hour == 10  # Sunday 09:00 + 1h
    assert calendar.add_business_hours(friday, 1).tzinfo == timezone.utc


def test_same_phone_matches_local_and_international_formats() -> None:
    assert same_phone("01023154225", "+201023154225")
    assert same_phone("00201023154225", "+20 102 315 4225")
    assert same_phone("+966500000001", "966500000001")
    assert not same_phone("01023154225", "+201023154226")
    assert not same_phone("123", "+20123")


def test_backend_tag_marks_created_leads() -> None:
    fields = lead_fields(_lead(), origin_id="x", assigned_user_id=None)
    assert "from mastery backend" in fields["COMMENTS"]
