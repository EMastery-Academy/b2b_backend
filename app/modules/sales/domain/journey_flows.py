"""The Sales Academy journeys as graphs staff edit in the dashboard's visual builder.

The lead and deal journeys (``workflows/lead_workflow.py``, ``deal_workflow.py``) watch the CRM and
decide *when* something happened; the graph of that moment decides *what is sent and when*:

    registered   the form arrived                 rows 1–2 + sequence A
    meeting      a meeting was set or moved       rows 3–7
    noshow       the rep marked it missed         sequence B
    attended     the rep marked it attended       rows 8–9 + sequence C
    quote        the deal reached the quote stage row 14 + sequence D
    won          the deal was won                 rows 18–19
    no_answer    an unanswered call               the WhatsApp + the move to the next status
    nurture      a follow-up ended unanswered     row 13

``default_graph`` draws today's behaviour from ``automation_matrix.py``; it runs until staff publish
their own version, and again after a reset.

Rules the engine (``workflows/journey_flow_workflow.py``) keeps whatever the graph says: after the
first timed wait every step is a follow-up, which stops on a reply, an unsubscribe, a booking or a
stage change; one follow-up WhatsApp per customer per day; a step never runs twice; the attended and
won messages go out once per customer.

Waits count from the step before them, on the planned clock: a message held until the sending
window opens does not push the ones after it.

Pure and deterministic: safe to import from workflow code.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from app.modules.sales.domain.automation_matrix import NURTURE_AFTER_SEQUENCE, SEQUENCES, MatrixRow, Sequence, Tag, phase
from app.platform import flow_graph
from app.platform.flow_graph import NodeType, as_int, errors, issue, read, split_branch, wait_delay


@dataclass(frozen=True)
class Journey:
    key: str
    title_ar: str
    title_en: str
    starts_ar: str
    starts_en: str
    stops_ar: str
    stops_en: str
    # Follow-ups stop by these rules (activities.crm_journey_gate): a track-2 sequence, or the journey's own.
    gate: str
    # Checked before the first step too (a journey made of follow-ups only).
    always_gated: bool = False
    # The first step waits for the sending window.
    start_in_window: bool = False
    once_tag: Tag | None = None  # applied before the first message; a customer who has it gets nothing
    has_meeting: bool = False
    checks: tuple[str, ...] = ()
    moves: tuple[str, ...] = ()


JOURNEYS: dict[str, Journey] = {
    j.key: j
    for j in (
        Journey("registered", "تسجيل جديد", "New registration", "عند وصول نموذج التسجيل", "The form arrives",
                "يتوقف عند الرد أو حجز موعد أو تغيير المرحلة", "Stops on a reply, a booking or a stage change",
                gate=Sequence.NO_BOOKING.value),
        Journey("meeting", "موعد الجلسة", "Meeting", "عند تحديد الموعد أو تغييره", "A meeting is set or moved",
                "يتوقف إذا تغيّر الموعد أو أُلغي", "Stops when the meeting is moved or cancelled",
                gate="meeting", has_meeting=True, checks=("meeting_moved", "is_deal")),
        Journey("noshow", "لم يحضر", "No-show", "عند تسجيل «لم يحضر»", "The rep marks the meeting missed",
                "يتوقف عند الرد أو حجز موعد جديد", "Stops on a reply or a new booking",
                gate=Sequence.NOSHOW.value, always_gated=True, start_in_window=True),
        Journey("attended", "حضر الجلسة", "Attended", "عند تسجيل الحضور", "The rep marks the meeting attended",
                "يتوقف عند الرد أو إرسال العرض", "Stops on a reply or when the quote goes out",
                gate=Sequence.ATTENDED_QUIET.value, once_tag=Tag.ATTENDED, has_meeting=True, checks=("is_deal",)),
        Journey("quote", "عرض السعر", "Quote", "عند انتقال الصفقة إلى مرحلة العرض", "The deal reaches the quote stage",
                "يتوقف عند الرد أو انتقال الصفقة", "Stops on a reply or when the deal moves",
                gate=Sequence.QUOTE.value),
        Journey("won", "صفقة رابحة", "Won", "عند كسب الصفقة", "The deal is won",
                "يتوقف إذا غادرت الصفقة مرحلة الكسب", "Stops when the deal leaves the won stage",
                gate="won", once_tag=Tag.WON),
        Journey("no_answer", "لم يرد على المكالمة", "No answer", "عند اختيار حالة No Answer", "The rep picks a No Answer status",
                "يتوقف عند الرد أو تغيير الحالة", "Stops on a reply or a status change",
                gate="no_answer", always_gated=True, checks=("no_answer_level",),
                moves=("no_answer_2", "no_answer_3", "nurture")),
        Journey("nurture", "رسائل التوعية", "Nurture", "بعد انتهاء المتابعات بلا رد", "The follow-ups ended without an answer",
                "يتوقف عند الرد أو العودة إلى البيع", "Stops on a reply or when the customer is back in sales",
                gate="nurture", always_gated=True),
    )
}

NODE_TYPES: dict[str, NodeType] = {
    t.type: t
    for t in (
        NodeType("trigger", "trigger", ("next",), "البداية", "Start"),
        NodeType("send_email", "action", ("next",), "إرسال بريد", "Send email"),
        NodeType("whatsapp", "action", ("next",), "رسالة واتساب", "WhatsApp message"),
        NodeType("add_tag", "action", ("next",), "إضافة وسم", "Add tag"),
        NodeType("task", "action", ("next",), "مهمة للفريق", "Team task"),
        NodeType("comment", "action", ("next",), "ملاحظة في Bitrix", "Bitrix note"),
        NodeType("move_status", "action", ("next",), "نقل حالة العميل", "Move the lead"),
        NodeType("start_nurture", "action", ("next",), "بدء رسائل التوعية", "Start nurture"),
        NodeType("wait", "control", ("next",), "انتظار", "Wait"),
        NodeType("wait_meeting", "control", ("next", "passed"), "وقت من الموعد", "Time around the meeting"),
        NodeType("condition", "logic", ("yes", "no"), "شرط", "Condition"),
        NodeType("split", "logic", ("a", "b"), "تقسيم A/B", "A/B split"),
        NodeType("exit", "control", (), "النهاية", "End"),
    )
}

# SA-* tags a step may add. The once-per-customer tags belong to the engine, SA-Unsubscribed to the customer.
TAGS = tuple(t.value for t in Tag if t not in (Tag.ATTENDED, Tag.WON, Tag.UNSUBSCRIBED))
CHECKS = ("has_tag", "is_deal", "meeting_moved", "no_answer_level")
TEXT_VARIABLES = ("company", "meeting")
# On time whatever was sent that day: confirmations, reminders and the first message of a moment.
ON_TIME_WHATSAPP = frozenset({
    "sa_welcome", "sa_booked_card", "meeting_moved", "sa_reminder_3h", "sa_reminder_15m", "sa_attended_thanks",
    "sa_quote_1h", "sa_won", "sa_no_answer",
})
_KEY = re.compile(r"^[a-z0-9_]{1,60}$")
_VARIABLE = re.compile(r"\{([a-z_]*)\}")


def journey_workflow_id(key: str, *, lead_id: str | None, deal_id: int | None, ref: str | None = None) -> str:
    """``crm-journey-{key}-{subject}[-{ref}]``; nurture keeps its id from before the builder, so a customer
    never gets the series twice."""
    subject = lead_id or f"deal-{int(deal_id or 0)}"
    if key == "nurture":
        return f"crm-nurture-{subject}"
    return f"crm-journey-{key}-{subject}" + (f"-{ref}" if ref else "")


def fill_text(text: str, *, company: str | None, meeting: str | None) -> str:
    values = {"company": company or "—", "meeting": meeting or "—"}
    return _VARIABLE.sub(lambda m: values.get(m.group(1), m.group(0)), text)


def throttled(key: str, template: str) -> bool:
    """Does this follow-up WhatsApp count against "one a day"? A meeting reminder cannot wait a day."""
    return key != "meeting" and template not in ON_TIME_WHATSAPP


# ---------------------------------------------------------------------------- default graphs


class _Draw:
    """Draws a graph top to bottom; ``after`` lists the exits that lead to the new step."""

    def __init__(self) -> None:
        self.nodes: list[dict[str, Any]] = [{"id": "start", "type": "trigger", "props": {}, "position": {"x": 0, "y": 0}}]
        self.edges: list[dict[str, Any]] = []
        self.last: list[tuple[str, str]] = [("start", "next")]
        self.y = 0

    def add(self, node_id: str, kind: str, props: dict[str, Any], *, after: list[tuple[str, str]] | None = None,
            x: int = 0, same_row: bool = False) -> str:
        if not same_row:
            self.y += 140
        self.nodes.append({"id": node_id, "type": kind, "props": props, "position": {"x": x, "y": self.y}})
        for source, handle in after if after is not None else self.last:
            self.edges.append({"id": f"e{len(self.edges) + 1}", "source": source, "target": node_id, "handle": handle})
        self.last = [(node_id, "next")]
        return node_id

    def wait(self, node_id: str, delay: timedelta, *, business_hours: bool = True) -> None:
        if delay > timedelta(0):
            self.add(node_id, "wait", {**flow_graph.duration_props(delay), "business_hours": business_hours})

    def message(self, node_id: str, row: MatrixRow, *, after: list[tuple[str, str]] | None = None) -> None:
        if row.tag is not None:
            self.add(f"{node_id}-tag", "add_tag", {"tag": row.tag.value}, after=after)
            after = None
        if row.channel == "email":
            self.add(node_id, "send_email", {"template_key": row.message}, after=after)
        else:
            self.add(node_id, "whatsapp", {"template": row.message}, after=after)

    def sequence(self, sequence: Sequence, *, elapsed: timedelta = timedelta(0)) -> None:
        """A track-2 sequence, then nurture. ``elapsed``: planned time already spent since its start."""
        for row in SEQUENCES[sequence]:
            self.wait(f"{row.step}-wait", row.offset - elapsed)
            elapsed = max(elapsed, row.offset)
            self.message(row.step, row)
        self.add("nurture-tag", "add_tag", {"tag": Tag.NURTURE.value})
        self.add("nurture-start", "start_nurture", {"delay_days": NURTURE_AFTER_SEQUENCE.days})
        self.add("nurture-note", "comment",
                 {"text": "انتهت متابعات العميل المتردد بدون تفاعل: أُضيف إلى قائمة Nurturing (SA-Nurture)."})

    def graph(self) -> dict[str, Any]:
        self.add("end", "exit", {})
        return {"schema_version": flow_graph.SCHEMA_VERSION, "nodes": self.nodes, "edges": self.edges}


def _rows(name: str, d: _Draw) -> None:
    for row in phase(name):
        d.message(row.step.replace(":", "-"), row)


def _registered() -> dict[str, Any]:
    d = _Draw()
    _rows("registered", d)
    d.sequence(Sequence.NO_BOOKING)
    return d.graph()


def _meeting() -> dict[str, Any]:
    d = _Draw()
    confirmed, card = phase("booked")
    d.message("r03-email", confirmed)
    d.add("moved", "condition", {"check": "meeting_moved"})
    d.add("r04-moved", "whatsapp", {"template": "meeting_moved"}, after=[("moved", "yes")], x=-170)
    d.add("r04-whatsapp", "whatsapp", {"template": card.message}, after=[("moved", "no")], x=170, same_row=True)
    d.add("note", "comment", {"text": "تم تأكيد موعد الجلسة مع العميل وجدولة التذكيرات. ({meeting})"},
          after=[("r04-moved", "next"), ("r04-whatsapp", "next")])
    for row in phase("reminders"):
        base = row.step.replace(":", "-")
        d.add(f"{base}-at", "wait_meeting", {"when": "before", **flow_graph.duration_props(row.offset)})
        d.message(base, row, after=[(f"{base}-at", "next")])
        d.last = [(base, "next"), (f"{base}-at", "passed")]  # too late for this reminder: skip only this one
    return d.graph()


def _attended() -> dict[str, Any]:
    d = _Draw()
    rows = phase("attended")
    d.add("thanks-at", "wait_meeting", {"when": "after", **flow_graph.duration_props(rows[0].offset)})
    d.last = [("thanks-at", "next"), ("thanks-at", "passed")]
    for row in rows:
        d.add(row.step.replace(":", "-"), "send_email" if row.channel == "email" else "whatsapp",
              {"template_key" if row.channel == "email" else "template": row.message})  # SA-Attended: once_tag
    d.sequence(Sequence.ATTENDED_QUIET)
    return d.graph()


def _noshow() -> dict[str, Any]:
    d = _Draw()
    d.sequence(Sequence.NOSHOW)
    return d.graph()


def _quote() -> dict[str, Any]:
    d = _Draw()
    d.message("r14-email", phase("quote")[0])
    d.sequence(Sequence.QUOTE)
    return d.graph()


def _won() -> dict[str, Any]:
    d = _Draw()
    for row in phase("won"):
        d.add(row.step.replace(":", "-"), "send_email" if row.channel == "email" else "whatsapp",
              {"template_key" if row.channel == "email" else "template": row.message})  # SA-Won: once_tag
    d.add("note", "comment", {"text": "✅ الصفقة مكتملة (SA-Won): أُرسلت رسالة الترحيب بالشريك الجديد."})
    return d.graph()


def _no_answer(advance_after: timedelta, nurture_after: timedelta) -> dict[str, Any]:
    d = _Draw()
    d.add("tag", "add_tag", {"tag": Tag.NO_ANSWER.value})
    d.add("message", "whatsapp", {"template": "sa_no_answer"})
    d.add("first", "condition", {"check": "no_answer_level", "value": 1})
    d.add("first-wait", "wait", {**flow_graph.duration_props(advance_after), "business_hours": False},
          after=[("first", "yes")], x=-170)
    d.add("later-wait", "wait", {**flow_graph.duration_props(nurture_after), "business_hours": False},
          after=[("first", "no")], x=170, same_row=True)
    d.add("first-move", "move_status", {"to": "no_answer_2"}, after=[("first-wait", "next")], x=-170)
    d.add("later-move", "move_status", {"to": "nurture"}, after=[("later-wait", "next")], x=170, same_row=True)
    d.last = [("first-move", "next"), ("later-move", "next")]
    return d.graph()


def _nurture() -> dict[str, Any]:
    d = _Draw()
    elapsed = timedelta(0)
    for index, row in enumerate(phase("nurture"), start=1):
        d.wait(f"n{index}-wait", row.offset - elapsed, business_hours=False)
        elapsed = row.offset
        d.message(f"n{index}", row)
    return d.graph()


def default_graph(key: str, *, no_answer_after: timedelta = timedelta(hours=24),
                  nurture_after: timedelta = timedelta(days=7)) -> dict[str, Any]:
    """Today's built-in behaviour of one journey. The two delays come from the no-answer settings."""
    if key == "no_answer":
        return _no_answer(no_answer_after, nurture_after)
    return {"registered": _registered, "meeting": _meeting, "noshow": _noshow, "attended": _attended, "quote": _quote,
            "won": _won, "nurture": _nurture}[key]()


# ---------------------------------------------------------------------------- checks


def _text(value: Any, field: str, limit: int, node: str, issues: list[dict], *, required: bool = True) -> None:
    if not required and value in (None, ""):
        return
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        issues.append(issue("bad_text", f"{field}: 1–{limit} characters", node=node))
        return
    rest = _VARIABLE.sub(lambda m: "" if m.group(1) in TEXT_VARIABLES else m.group(0), value)
    if "{" in rest or "}" in rest:
        allowed = ", ".join(f"{{{name}}}" for name in TEXT_VARIABLES)
        issues.append(issue("bad_variable", f"{field}: only {allowed} can be used between braces", node=node))


def _check_props(journey: Journey, node: str, kind: str, props: dict, issues: list[dict], *, emails: set[str] | None,
                 whatsapp: dict[str, tuple[str, ...]] | None) -> None:
    if kind == "send_email":
        key = props.get("template_key")
        if not (isinstance(key, str) and _KEY.match(key)):
            issues.append(issue("missing_template", "choose an email", node=node))
        elif emails is not None and key not in emails:
            issues.append(issue("unknown_email", f"'{key}' is not an email a journey can send", node=node))
        elif key.startswith("meeting_") and not journey.has_meeting:
            issues.append(issue("needs_meeting", f"'{key}' shows a meeting, and this journey has none", node=node))
    elif kind == "whatsapp":
        key = props.get("template")
        if not (isinstance(key, str) and _KEY.match(key)):
            issues.append(issue("missing_template", "choose a WhatsApp message", node=node))
        elif whatsapp is not None and key not in whatsapp:
            issues.append(issue("unknown_whatsapp", f"'{key}' is not in the WhatsApp catalog", node=node))
        elif whatsapp is not None and not journey.has_meeting and any(p.startswith("meeting_") for p in whatsapp[key]):
            issues.append(issue("needs_meeting", f"'{key}' shows a meeting, and this journey has none", node=node))
    elif kind == "add_tag":
        if props.get("tag") not in TAGS:
            issues.append(issue("bad_journey_tag", "choose a tag from the list", node=node))
    elif kind == "comment":
        _text(props.get("text"), "note text", 1000, node, issues)
    elif kind == "task":
        _text(props.get("title"), "task title", 200, node, issues)
        _text(props.get("description"), "task details", 1000, node, issues, required=False)
        if props.get("to", "rep") not in ("rep", "manager"):
            issues.append(issue("bad_assignee", "the task goes to the rep or the manager", node=node))
        if as_int(props.get("due_hours"), 1, 24 * 30) is None:
            issues.append(issue("bad_deadline", "deadline: 1–720 working hours", node=node))
    elif kind == "move_status":
        if not journey.moves:
            issues.append(issue("not_here", "only the No answer journey moves the lead", node=node))
        elif props.get("to") not in journey.moves:
            issues.append(issue("bad_move", "choose where the lead goes", node=node))
    elif kind == "start_nurture":
        if journey.key == "nurture":
            issues.append(issue("not_here", "this journey is the nurture series", node=node))
        elif as_int(props.get("delay_days"), 0, 90) is None:
            issues.append(issue("bad_wait", "start after 0–90 days", node=node))
    elif kind == "wait":
        flow_graph.check_wait(props, node, issues)
    elif kind == "wait_meeting":
        if not journey.has_meeting:
            issues.append(issue("needs_meeting", "this journey has no meeting to count from", node=node))
        if props.get("when") not in ("before", "after") or props.get("unit") not in flow_graph.UNITS \
                or as_int(props.get("amount"), 0, 10000) is None:
            issues.append(issue("bad_wait", "choose before or after, an amount and a unit", node=node))
        elif wait_delay(props) > timedelta(days=30):
            issues.append(issue("bad_wait", "at most 30 days from the meeting", node=node))
    elif kind == "condition":
        check = props.get("check")
        if check not in ("has_tag", *journey.checks):
            issues.append(issue("bad_check", "choose a condition", node=node))
        elif check == "has_tag" and props.get("value") not in {t.value for t in Tag}:
            issues.append(issue("bad_journey_tag", "choose a tag from the list", node=node))
        elif check == "no_answer_level" and as_int(props.get("value"), 1, 3) is None:
            issues.append(issue("bad_check", "the attempt is 1, 2 or 3", node=node))
    elif kind == "split" and as_int(props.get("percent_a"), 1, 99) is None:
        issues.append(issue("bad_split", "branch A share: 1–99 %", node=node))


def _must_link(kind: str, handle: str, props: dict[str, Any]) -> bool:
    if kind == "wait_meeting" and handle == "passed":
        return props.get("when") != "after"  # "after": a moment already gone just continues
    return kind in ("condition", "split", "trigger") or kind == "wait_meeting"


def validate(key: str, graph: Any, *, emails: Iterable[str] | None = None,
             whatsapp: dict[str, tuple[str, ...]] | None = None) -> list[dict]:
    """Every problem in a journey's graph. ``emails``: keys a journey may send; ``whatsapp``: catalog key →
    the variables its text uses. None skips those checks."""
    journey = JOURNEYS[key]
    known = set(emails) if emails is not None else None
    return flow_graph.validate(
        graph, NODE_TYPES,
        lambda node, kind, props, issues: _check_props(journey, node, kind, props, issues, emails=known, whatsapp=whatsapp),
        must_link=_must_link,
    )


# ---------------------------------------------------------------------------- engine helpers


def pure_check(props: dict[str, Any], *, moved: bool, level: int, is_deal: bool) -> bool | None:
    """The answer of a condition that needs no lookup; None = ask the database (``has_tag``)."""
    check = props.get("check")
    if check == "meeting_moved":
        return moved
    if check == "no_answer_level":
        return level == int(props.get("value") or 0)
    if check == "is_deal":
        return is_deal
    return None


def simulate(key: str, graph: Any, *, moved: bool = False, level: int = 1, is_deal: bool = False,
             meeting_in_hours: float = 72, tags: Iterable[str] = (), subject: str = "sample",
             max_steps: int = 200) -> dict[str, Any]:
    """Dry run of a customer who never answers: each step with its hours from the start. No side effects.

    ``meeting_in_hours``: how far away the meeting is when the ``meeting`` journey starts (``attended``
    starts at the meeting's end). Waits ignore the sending window here.
    """
    issues = validate(key, graph)
    if errors(issues):
        return {"ok": False, "issues": issues, "steps": [], "ended": "invalid"}
    g = read(graph)
    meeting = float(meeting_in_hours) if key == "meeting" else 0.0
    known = {*tags}
    steps: list[dict[str, Any]] = []
    hours = 0.0
    node: str | None = g.trigger
    ended = "end"
    while node is not None and len(steps) < max_steps:
        kind, props, handle = g.node(node)["type"], g.props(node), "next"
        step: dict[str, Any] = {"node": node, "type": kind, "at_hours": round(hours, 2)}
        if kind == "send_email":
            step["detail"] = props.get("template_key")
        elif kind == "whatsapp":
            step["detail"] = props.get("template")
        elif kind == "add_tag":
            known.add(str(props.get("tag")))
            step["detail"] = props.get("tag")
        elif kind == "move_status":
            step["detail"] = props.get("to")
        elif kind == "wait":
            hours += wait_delay(props).total_seconds() / 3600
            step["detail"] = f"{props.get('amount')} {props.get('unit')}"
        elif kind == "wait_meeting":
            offset = wait_delay(props).total_seconds() / 3600
            due = meeting - offset if props.get("when") == "before" else meeting + offset
            handle = "next" if due > hours else "passed"
            hours = max(hours, due)
            step["detail"] = handle
            if handle == "passed" and g.next(node, "passed") is None:
                handle = "next"
        elif kind == "condition":
            answer = pure_check(props, moved=moved, level=level, is_deal=is_deal)
            handle = "yes" if (props.get("value") in known if answer is None else answer) else "no"
            step["detail"] = handle
        elif kind == "split":
            handle = split_branch(subject, node, int(props.get("percent_a") or 50))
            step["detail"] = handle
        steps.append(step)
        if kind == "exit":
            ended = "exit"
            break
        if kind == "move_status":
            ended = "moved"
            break  # the new status starts its own run
        node = g.next(node, handle)
    else:
        if node is not None:
            ended = "step_limit"
    return {"ok": True, "issues": issues, "steps": steps, "ended": ended, "hours": round(hours, 2)}


def catalog() -> dict[str, Any]:
    """What the builder offers for journeys."""
    return {
        "node_types": [
            {"type": t.type, "group": t.group, "handles": list(t.handles), "label": {"ar": t.label_ar, "en": t.label_en}}
            for t in NODE_TYPES.values()
        ],
        "tags": list(TAGS),
        "check_tags": [t.value for t in Tag],
        "text_variables": list(TEXT_VARIABLES),
        "units": list(flow_graph.UNITS),
        "limits": {"nodes": flow_graph.MAX_NODES, "edges": flow_graph.MAX_EDGES, "wait_days": flow_graph.MAX_WAIT_DAYS},
    }


def describe(key: str) -> dict[str, Any]:
    j = JOURNEYS[key]
    palette = [k for k in NODE_TYPES if k != "trigger"
               and not (k == "wait_meeting" and not j.has_meeting)
               and not (k == "move_status" and not j.moves)
               and not (k == "start_nurture" and key == "nurture")]
    return {
        "key": key, "title": {"ar": j.title_ar, "en": j.title_en}, "starts": {"ar": j.starts_ar, "en": j.starts_en},
        "stops": {"ar": j.stops_ar, "en": j.stops_en}, "once_tag": j.once_tag.value if j.once_tag else None,
        "palette": palette, "checks": ["has_tag", *j.checks], "moves": list(j.moves), "has_meeting": j.has_meeting,
    }
