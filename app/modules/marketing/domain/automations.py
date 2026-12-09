"""B2B marketing automations run by the backend (replaces the ActiveCampaign automation builder).

Source: b2b_sales_academy/activecampaign-automations.md §5 (A01–A11, known visitor) and
docs/segmntations.md. Each automation is data: what starts it, which tags it needs, which tags
end it, and its rows (offset from the start, action, message). One ``MarketingAutomationWorkflow``
runs one automation for one person (workflow id ``crm-mkt-{key}-{email key}[-{ref}]``), so every
automation runs once per contact, like AC's "run once" setting.

    A01 routing     not a workflow: ``automations_for()`` picks hot / warm / exploring from time:*
    A02 hot         time:month          email d1 (prepare for the session)
    A03 warm        time:3months        6 weekly emails (pain / sector / role variants), then A04
    A04 exploring   time:exploring      4 emails every 2 weeks
    A05 dm_invite   evt:dm_invited      invitation + reminder at d3, ends when the session is booked
    A05 dm_booked   evt:dm_meeting_booked  the session time
    A05 committee   committee:missing_dm   how to present the training to management
    A06 pricing     a lead (not booked) back on /pricing: rep task after 2 h + email
    A08 onboarding  deal won            hand-over task + emails d2, d7, d21
    A09 expansion   deal won            d60: referral (plan:lead) or upgrade offer
    A11 hygiene     not a workflow: flag:duplicate / unsubscribe stop every automation at its gate
    known_visitor   evt:visitor_known   2 short emails with the booking link

Messages are template keys (``mkt_*``) whose copy the marketing team writes in
``crm.marketing_templates``; a row whose template is not ready is skipped, never sent half-written.
A row with ``branch`` tries ``{message}_{value}`` for the contact's ``{branch}:{value}`` tag first
(e.g. ``mkt_warm_1_followup`` for ``pain:followup``), then ``message``.

Pure and deterministic: safe to import from workflow code.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum


class Action(StrEnum):
    EMAIL = "email"  # marketing email (unsubscribe link, daily cap)
    SIGNAL = "signal"  # Bitrix task for the lead's rep (SALES_SIGNALS key in ``message``)


@dataclass(frozen=True)
class Row:
    key: str  # stable step key, e.g. "w1"
    offset: timedelta  # from the automation's anchor
    action: Action
    message: str  # template key (email) or SALES_SIGNALS key (signal)
    branch: str | None = None  # tag group whose value picks a variant: "pain", "sector", "role", "plan"
    capped: bool = True  # email counts against "one marketing email per contact per KSA day"


@dataclass(frozen=True)
class Automation:
    key: str
    title: str  # Arabic name for the admin view
    rows: tuple[Row, ...]
    stop_tags: frozenset[str] = frozenset()  # any of these on the contact ends the run
    stop_intent: int | None = None  # B2B intent score that ends the run (goal reached)
    then: str | None = None  # automation started when this one runs to its end
    lead_only: bool = False  # needs a Sales Academy lead (rep, Bitrix) — not visitors / invitees
    per_month: bool = False  # may run again in a later month (A06), else once per contact


_d, _h = (lambda n: timedelta(days=n)), (lambda n: timedelta(hours=n))
ZERO = timedelta(0)


def _mail(key: str, offset: timedelta, message: str, branch: str | None = None) -> Row:
    return Row(key, offset, Action.EMAIL, message, branch)


# A lead who booked, became an opportunity or a customer, or is a duplicate, gets no more nurture.
LEAD_DONE = frozenset({"stage:sql", "stage:opportunity", "stage:customer", "flag:duplicate"})
HIGH_INTENT_GOAL = 60


class Key(StrEnum):
    HOT = "hot"
    WARM = "warm"
    EXPLORING = "exploring"
    DM_INVITE = "dm_invite"
    DM_BOOKED = "dm_booked"
    COMMITTEE = "committee"
    PRICING_RETURN = "pricing_return"
    ONBOARDING = "onboarding"
    EXPANSION = "expansion"
    KNOWN_VISITOR = "known_visitor"


# The hesitant-customer sequence A (journeys) mails on d1, d5 and d10 after the form; the long
# nurture starts after it, from d12, so a new lead never gets two series in the same week.
AUTOMATIONS: dict[str, Automation] = {
    a.key: a
    for a in (
        Automation(
            Key.HOT, "A02 عميل ساخن",
            rows=(_mail("h1", _d(1), "mkt_hot_prepare"),),
            stop_tags=LEAD_DONE, lead_only=True,
        ),
        Automation(
            Key.WARM, "A03 عميل دافئ (٦ أسابيع)",
            rows=(
                _mail("w1", _d(12), "mkt_warm_1", branch="pain"),
                _mail("w2", _d(19), "mkt_warm_2", branch="sector"),
                _mail("w3", _d(26), "mkt_warm_3"),
                _mail("w4", _d(33), "mkt_warm_4", branch="role"),
                _mail("w5", _d(40), "mkt_warm_5"),
                _mail("w6", _d(47), "mkt_warm_6"),
            ),
            stop_tags=LEAD_DONE, stop_intent=HIGH_INTENT_GOAL, then=Key.EXPLORING, lead_only=True,
        ),
        Automation(
            Key.EXPLORING, "A04 عميل مستكشف (٨ أسابيع)",
            rows=(
                _mail("e1", _d(12), "mkt_exploring_1"),
                _mail("e2", _d(26), "mkt_exploring_2"),
                _mail("e3", _d(40), "mkt_exploring_3"),
                _mail("e4", _d(54), "mkt_exploring_4"),
            ),
            stop_tags=LEAD_DONE, stop_intent=HIGH_INTENT_GOAL, lead_only=True,
        ),
        Automation(
            Key.DM_INVITE, "A05 دعوة صاحب القرار",
            rows=(
                Row("i1", ZERO, Action.EMAIL, "mkt_dm_invite", capped=False),
                _mail("i2", _d(3), "mkt_dm_reminder"),
            ),
            stop_tags=frozenset({"evt:dm_meeting_booked", "flag:duplicate"}),
        ),
        Automation(
            Key.DM_BOOKED, "A05 موعد صاحب القرار",
            rows=(Row("b1", ZERO, Action.EMAIL, "mkt_dm_booked", capped=False),),
        ),
        Automation(
            Key.COMMITTEE, "A05 لجنة بلا صاحب قرار",
            rows=(_mail("c1", _d(2), "mkt_committee"),),
            stop_tags=LEAD_DONE, lead_only=True,
        ),
        Automation(
            Key.PRICING_RETURN, "A06 عاد لصفحة الباقات",
            rows=(
                Row("p1", _h(2), Action.SIGNAL, "pricing_return"),
                _mail("p2", _h(2), "mkt_pricing_return"),
            ),
            stop_tags=LEAD_DONE, lead_only=True, per_month=True,
        ),
        Automation(
            Key.ONBOARDING, "A08 تهيئة العميل الجديد",
            rows=(
                Row("o0", ZERO, Action.SIGNAL, "onboarding_handover"),
                _mail("o1", _d(2), "mkt_onboarding_1"),
                _mail("o2", _d(7), "mkt_onboarding_2"),
                _mail("o3", _d(21), "mkt_onboarding_3"),
            ),
            stop_tags=frozenset({"flag:duplicate"}), lead_only=True,
        ),
        Automation(
            Key.EXPANSION, "A09 التوسع بعد ٦٠ يومًا",
            rows=(_mail("x1", _d(60), "mkt_expansion", branch="plan"),),
            stop_tags=frozenset({"flag:duplicate"}), lead_only=True,
        ),
        Automation(
            Key.KNOWN_VISITOR, "زائر معروف لم يحجز",
            rows=(
                _mail("k1", _d(2), "mkt_visitor_1"),
                _mail("k2", _d(4), "mkt_visitor_2"),
            ),
            stop_tags=frozenset({"stage:lead", "stage:mql", *LEAD_DONE}),
        ),
    )
}

# A01: the lead's heat picks its nurture.
HEAT_AUTOMATION = {"time:month": Key.HOT, "time:3months": Key.WARM, "time:exploring": Key.EXPLORING}


def automations_for(event: str, tags: Iterable[str]) -> list[str]:
    """Automations a lifecycle event starts for a contact carrying ``tags`` (A01 routing)."""
    tagset = set(tags)
    if event == "lead_created":
        keys = [HEAT_AUTOMATION[t] for t in HEAT_AUTOMATION if t in tagset][:1]
        if "committee:missing_dm" in tagset:
            keys.append(Key.COMMITTEE)
        return [str(k) for k in keys]
    if event == "deal_won":
        return [Key.ONBOARDING.value, Key.EXPANSION.value]
    if event == "visitor_known":
        return [Key.KNOWN_VISITOR.value]
    if event == "dm_invited":
        return [Key.DM_INVITE.value]
    if event == "dm_meeting_booked":
        return [Key.DM_BOOKED.value]
    if event == "pricing_visit":
        # A06 / S14: a lead who has not booked yet comes back to the packages.
        if "stage:lead" in tagset and not tagset & LEAD_DONE:
            return [Key.PRICING_RETURN.value]
    return []


def variants(row: Row, tags: Iterable[str]) -> list[str]:
    """Template keys to try for ``row``, most specific first."""
    if not row.branch:
        return [row.message]
    prefix = f"{row.branch}:"
    values = [t[len(prefix):] for t in tags if t.startswith(prefix) and len(t) > len(prefix)]
    return [*(f"{row.message}_{v}" for v in values), row.message]


def stop_reason(automation: Automation, tags: Iterable[str], intent: int | None) -> str | None:
    """Why ``automation`` must end for a contact with ``tags`` and intent score ``intent``."""
    hit = sorted(set(tags) & automation.stop_tags)
    if hit:
        return f"tag:{hit[0]}"
    if automation.stop_intent is not None and intent is not None and intent >= automation.stop_intent:
        return "goal:high_intent"
    return None


def template_keys() -> list[str]:
    """Every base template key (the copy brief the marketing team fills in)."""
    return list(dict.fromkeys(r.message for a in AUTOMATIONS.values() for r in a.rows if r.action == Action.EMAIL))


def marketing_workflow_id(key: str, email_key: str, ref: str | None = None) -> str:
    return f"crm-mkt-{key}-{email_key[:24]}" + (f"-{ref}" if ref else "")


def enabled(key: str, enabled_flag: bool, allowlist: str) -> bool:
    """CRM_MARKETING_AUTOMATIONS_ENABLED + the CRM_MARKETING_AUTOMATIONS allowlist ("all" or keys)."""
    if not enabled_flag:
        return False
    allowed = {k.strip().lower() for k in (allowlist or "").split(",") if k.strip()}
    return "all" in allowed or key in allowed


__all__ = [
    "AUTOMATIONS",
    "HIGH_INTENT_GOAL",
    "LEAD_DONE",
    "Action",
    "Automation",
    "Key",
    "Row",
    "automations_for",
    "enabled",
    "marketing_workflow_id",
    "stop_reason",
    "template_keys",
    "variants",
]
