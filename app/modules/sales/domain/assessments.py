"""Assessments: public quizzes with a score, a level and per-axis results.

A document is plain JSON, edited in the B2B dashboard and rendered by the Sales Academy site:

    {"schema_version": 1, "title", "summary", "minutes",
     "intro": {"title", "subtitle", "benefits": [str], "button", "trust"},
     "axes": [{"id", "label"}],
     "questions": [{"id", "axis": <axis id> | None, "label", "options": [{"id", "label", "points"}]}],
     "contact": {"title", "button", "privacy", "fields": [{"id", "label", "required", "options"?}]},
     "levels": [{"id", "min", "max", "name", "title", "body", "steps": [str], "solution", "solution_url"?}],
     "tie_break"?: {"question": <question id>, "axes": {<option id>: <axis id>}},
     "cta": {"title", "body", "book_label", "book_url", "whatsapp_label", "whatsapp_number"?, "whatsapp_text"}}

A question without an axis is not scored (it classifies the lead). Every question is answered with
one option. ``{score}`` in ``whatsapp_text`` becomes the person's score.

Scores are relative to what a question can give, so an axis with one question compares fairly with
an axis of two: ``(sum - lowest) / (highest - lowest)``. For two questions of 1–4 points that is
the brief's own banding (6–8 strong, 4–5 medium, 2–3 weak).

Pure code: no I/O.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

SCHEMA_VERSION = 1
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,39}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
RESERVED_SLUGS = frozenset({"r", "results"})
KEY_RE = re.compile(r"^[0-9a-f]{32}$")
CONTACT_FIELDS = ("full_name", "company", "job_title", "team_size", "phone", "email")
STRONG, MEDIUM, WEAK = "strong", "medium", "weak"
BAND_LABELS = {STRONG: "قوي", MEDIUM: "متوسط", WEAK: "يحتاج تدخل"}
PRIORITY_AXES = 2

MAX_AXES, MAX_QUESTIONS, MAX_OPTIONS, MAX_LEVELS, MAX_ITEMS = 12, 60, 12, 10, 10
MAX_LABEL, MAX_BODY, MAX_POINTS = 300, 2000, 100


@dataclass(frozen=True)
class Issue:
    path: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


# --------------------------------------------------------------------------- document rules


def validate_doc(doc: Any) -> list[Issue]:
    """Everything that must hold before a document is published. Drafts may be incomplete."""
    if not isinstance(doc, dict):
        return [Issue("", "المحتوى غير صالح")]
    issues: list[Issue] = []

    def bad(path: str, message: str) -> None:
        issues.append(Issue(path, message))

    def text(holder: Any, key: str, path: str, *, limit: int = MAX_LABEL, required: bool = True) -> None:
        value = holder.get(key)
        if value in (None, "") and not required:
            return
        if not isinstance(value, str) or not value.strip():
            bad(f"{path}/{key}", "مطلوب")
        elif len(value) > limit:
            bad(f"{path}/{key}", f"أطول من {limit} حرفًا")

    def section(key: str) -> dict[str, Any]:
        value = doc.get(key)
        if isinstance(value, dict):
            return value
        bad(f"/{key}", "مطلوب")
        return {}

    def items(holder: dict[str, Any], key: str, path: str, *, low: int, high: int) -> list[tuple[int, dict[str, Any]]]:
        value = holder.get(key)
        if not isinstance(value, list) or not low <= len(value) <= high:
            bad(f"{path}/{key}", f"العدد يجب أن يكون بين {low} و{high}")
        rows = [(i, v) for i, v in enumerate(value if isinstance(value, list) else [])]
        for i, v in rows:
            if not isinstance(v, dict):
                bad(f"{path}/{key}/{i}", "غير صالح")
        return [(i, v) for i, v in rows if isinstance(v, dict)]

    def ids(rows: list[tuple[int, dict[str, Any]]], path: str) -> set[str]:
        seen: set[str] = set()
        for i, row in rows:
            value = row.get("id")
            if not isinstance(value, str) or not ID_RE.match(value):
                bad(f"{path}/{i}/id", "معرّف غير صالح")
            elif value in seen:
                bad(f"{path}/{i}/id", "معرّف مكرر")
            else:
                seen.add(value)
        return seen

    def strings(holder: dict[str, Any], key: str, path: str) -> None:
        value = holder.get(key)
        if not isinstance(value, list) or len(value) > MAX_ITEMS:
            bad(f"{path}/{key}", f"قائمة من {MAX_ITEMS} عناصر كحد أقصى")
            return
        for i, v in enumerate(value):
            if not isinstance(v, str) or not v.strip() or len(v) > MAX_BODY:
                bad(f"{path}/{key}/{i}", "مطلوب")

    if doc.get("schema_version") != SCHEMA_VERSION:
        bad("/schema_version", "إصدار غير مدعوم")
    text(doc, "title", "", limit=200)
    text(doc, "summary", "", limit=MAX_BODY)
    minutes = doc.get("minutes")
    if not _is_int(minutes) or not 1 <= minutes <= 120:
        bad("/minutes", "بين 1 و120 دقيقة")
    intro = section("intro")
    for key in ("title", "subtitle", "button"):
        text(intro, key, "/intro", limit=MAX_BODY)
    text(intro, "trust", "/intro", limit=MAX_BODY, required=False)
    strings(intro, "benefits", "/intro")

    axes = items(doc, "axes", "", low=1, high=MAX_AXES)
    axis_ids = ids(axes, "/axes")
    for i, axis in axes:
        text(axis, "label", f"/axes/{i}")

    questions = items(doc, "questions", "", low=1, high=MAX_QUESTIONS)
    ids(questions, "/questions")
    option_ids: dict[str, set[str]] = {}
    used: set[str] = set()
    for i, q in questions:
        path = f"/questions/{i}"
        text(q, "label", path)
        options = items(q, "options", path, low=2, high=MAX_OPTIONS)
        option_ids[str(q.get("id"))] = ids(options, f"{path}/options")
        for k, option in options:
            text(option, "label", f"{path}/options/{k}")
        axis = q.get("axis")
        if axis is None:
            continue
        if axis not in axis_ids:
            bad(f"{path}/axis", "محور غير موجود")
            continue
        points = [o.get("points") for _, o in options]
        wrong = [k for (k, _), p in zip(options, points, strict=True) if not _is_int(p) or not 0 <= p <= MAX_POINTS]
        for k in wrong:
            bad(f"{path}/options/{k}/points", f"عدد صحيح بين 0 و{MAX_POINTS}")
        if not wrong and len(set(points)) < 2:
            bad(f"{path}/options", "كل الإجابات بنفس الدرجة")
        used.add(axis)
    for i, axis in axes:
        if axis.get("id") in axis_ids - used:
            bad(f"/axes/{i}", "لا يوجد سؤال بدرجة في هذا المحور")

    contact = section("contact")
    for key in ("title", "button", "privacy"):
        text(contact, key, "/contact", limit=MAX_BODY)
    fields = items(contact, "fields", "/contact", low=1, high=len(CONTACT_FIELDS))
    field_ids = ids(fields, "/contact/fields")
    for i, field in fields:
        path = f"/contact/fields/{i}"
        text(field, "label", path)
        if field.get("id") not in CONTACT_FIELDS:
            bad(f"{path}/id", "حقل غير معروف")
        if field.get("id") == "team_size":
            options = items(field, "options", path, low=2, high=MAX_OPTIONS)
            ids(options, f"{path}/options")
            for k, option in options:
                text(option, "label", f"{path}/options/{k}")
    # The result is emailed and the lead needs a name.
    for key in ("full_name", "email"):
        if key not in field_ids or not all(f.get("required") for _, f in fields if f.get("id") == key):
            bad("/contact/fields", f"الحقل {key} إلزامي")

    levels = items(doc, "levels", "", low=1, high=MAX_LEVELS)
    ids(levels, "/levels")
    expected = 0
    for i, level in levels:
        path = f"/levels/{i}"
        for key in ("name", "title", "body"):
            text(level, key, path, limit=MAX_BODY)
        text(level, "solution", path, limit=MAX_BODY, required=False)
        _url(level, "solution_url", path, bad)
        strings(level, "steps", path)
        low, high = level.get("min"), level.get("max")
        if not _is_int(low) or not _is_int(high) or low > high:
            bad(f"{path}/min", "حدود المستوى غير صالحة")
            continue
        if low != expected:
            bad(f"{path}/min", f"يجب أن يبدأ المستوى من {expected} بلا فجوة أو تداخل")
        expected = high + 1
    if levels and expected != 101:
        bad(f"/levels/{levels[-1][0]}/max", "آخر مستوى يجب أن ينتهي عند 100")

    tie = doc.get("tie_break")
    if tie is not None:
        mapping = tie.get("axes") if isinstance(tie, dict) else None
        if not isinstance(mapping, dict) or tie.get("question") not in option_ids:
            bad("/tie_break", "غير صالح")
        elif not set(mapping) <= option_ids[tie["question"]] or not all(v in axis_ids for v in mapping.values()):
            bad("/tie_break/axes", "إجابة أو محور غير موجود")

    cta = section("cta")
    for key in ("title", "body", "book_label"):
        text(cta, key, "/cta", limit=MAX_BODY)
    text(cta, "book_url", "/cta", limit=500)
    _url(cta, "book_url", "/cta", bad)
    number = cta.get("whatsapp_number")
    if number not in (None, ""):
        if not isinstance(number, str) or not re.fullmatch(r"\d{8,15}", number):
            bad("/cta/whatsapp_number", "أرقام فقط مع رمز الدولة")
        for key in ("whatsapp_label", "whatsapp_text"):
            text(cta, key, "/cta", limit=MAX_BODY)
    return issues


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _url(holder: dict[str, Any], key: str, path: str, bad: Any) -> None:
    value = holder.get(key)
    if value in (None, ""):
        return
    # A path on the site (never "//host") or an https address.
    if not isinstance(value, str) or not re.match(r"^(https://[^\s]+|/(?!/)[^\s\\]*)$", value):
        bad(f"{path}/{key}", "رابط https أو مسار داخل الموقع")


def slug_ok(slug: str) -> bool:
    return bool(SLUG_RE.match(slug or "")) and len(slug) <= 60 and slug not in RESERVED_SLUGS


def public_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """What the browser gets: no points, no axis of a question, no level texts."""
    return {
        **{key: doc.get(key) for key in ("title", "summary", "minutes", "intro", "contact")},
        "axes": [{"id": a["id"], "label": a["label"]} for a in doc["axes"]],
        "questions": [
            {"id": q["id"], "label": q["label"], "axis_label": _axis_label(doc, q.get("axis")),
             "options": [{"id": o["id"], "label": o["label"]} for o in q["options"]]}
            for q in doc["questions"]
        ],
    }


def _axis_label(doc: dict[str, Any], axis_id: str | None) -> str | None:
    return next((a["label"] for a in doc["axes"] if a["id"] == axis_id), None)


# --------------------------------------------------------------------------- answers and scoring


def clean_answers(doc: dict[str, Any], answers: Any, *, final: bool) -> tuple[dict[str, str], list[Issue]]:
    """Known questions with one of their own options; ``final`` also asks for every question."""
    given = answers if isinstance(answers, dict) else {}
    cleaned: dict[str, str] = {}
    issues: list[Issue] = []
    for q in doc["questions"]:
        value = given.get(q["id"])
        if value is None:
            if final:
                issues.append(Issue(f"/answers/{q['id']}", "أجب عن هذا السؤال"))
        elif value in {o["id"] for o in q["options"]}:
            cleaned[q["id"]] = value
        else:
            issues.append(Issue(f"/answers/{q['id']}", "إجابة غير معروفة"))
    return cleaned, issues


def points_of(doc: dict[str, Any], question_id: str, option_id: str) -> int | None:
    """The points of an answer; None for a question that is not scored."""
    for q in doc["questions"]:
        if q["id"] == question_id:
            if q.get("axis") is None:
                return None
            return next((o["points"] for o in q["options"] if o["id"] == option_id), None)
    return None


def _percent(got: int, span: int) -> int:
    return (200 * got + span) // (2 * span)  # half up, integers only


def _band(got: int, span: int) -> str:
    if 3 * got >= 2 * span:
        return STRONG
    return MEDIUM if 3 * got >= span else WEAK


def score(doc: dict[str, Any], answers: dict[str, str]) -> dict[str, Any]:
    """Score 0–100, level and axes for a complete set of answers."""
    totals = {a["id"]: [0, 0] for a in doc["axes"]}  # axis -> [points above the lowest, span]
    for q in doc["questions"]:
        if q.get("axis") is None:
            continue
        points = [o["points"] for o in q["options"]]
        chosen = next(o["points"] for o in q["options"] if o["id"] == answers[q["id"]])
        totals[q["axis"]][0] += chosen - min(points)
        totals[q["axis"]][1] += max(points) - min(points)
    value = _percent(sum(got for got, _ in totals.values()), sum(span for _, span in totals.values()))
    level = next(lv for lv in doc["levels"] if lv["min"] <= value <= lv["max"])
    axes = [
        {"id": a["id"], "label": a["label"], "percent": _percent(*totals[a["id"]]), "band": _band(*totals[a["id"]])}
        for a in doc["axes"]
    ]
    tie = doc.get("tie_break") or {}
    preferred = (tie.get("axes") or {}).get(answers.get(tie.get("question") or ""))
    # Weakest first; the axis behind the person's own biggest challenge wins a tie, then document order.
    ranked = sorted(axes, key=lambda a: (a["percent"], a["id"] != preferred))
    # An axis at 100% is never called a priority.
    priorities = [a["id"] for a in ranked[:PRIORITY_AXES] if a["percent"] < 100]
    return {"score": value, "level_id": level["id"], "axes": axes, "priorities": priorities}


def result_view(doc: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """The result page: the stored result plus the texts of the version the person answered."""
    level = next(lv for lv in doc["levels"] if lv["id"] == result["level_id"])
    cta = dict(doc["cta"])
    cta["whatsapp_text"] = str(cta.get("whatsapp_text") or "").replace("{score}", str(result["score"]))
    return {
        "title": doc["title"],
        "score": result["score"],
        "level": {key: level.get(key) for key in ("id", "name", "title", "body", "steps", "solution", "solution_url")},
        "axes": [{**a, "band_label": BAND_LABELS[a["band"]]} for a in result["axes"]],
        "priorities": result["priorities"],
        "cta": cta,
    }


def answer_rows(doc: dict[str, Any], answers: dict[str, str]) -> list[dict[str, Any]]:
    """Question, answer and points in document order (dashboard, export, team email)."""
    rows = []
    for number, q in enumerate(doc["questions"], start=1):
        option = next((o for o in q["options"] if o["id"] == answers.get(q["id"])), None)
        rows.append({
            "question_id": q["id"], "number": number, "axis": _axis_label(doc, q.get("axis")), "question": q["label"],
            "option_id": option["id"] if option else None, "answer": option["label"] if option else None,
            "points": option.get("points") if option and q.get("axis") is not None else None,
        })
    return rows


# --------------------------------------------------------------------------- contact

_EMAIL_FIELD, _PHONE_FIELD = "email", "phone"
PHONE_RE = re.compile(r"^\+?[1-9]\d{7,14}$")
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def clean_contact(doc: dict[str, Any], contact: Any) -> tuple[dict[str, str | None], list[Issue]]:
    from app.core.email_address import clean_email

    given = contact if isinstance(contact, dict) else {}
    out: dict[str, str | None] = dict.fromkeys(CONTACT_FIELDS)
    issues: list[Issue] = []
    for field in doc["contact"]["fields"]:
        key, path = field["id"], f"/contact/{field['id']}"
        raw = given.get(key)
        value = " ".join(raw.split()) if isinstance(raw, str) else ""
        if not value:
            if field.get("required"):
                issues.append(Issue(path, "هذا الحقل مطلوب"))
            continue
        if key == _EMAIL_FIELD:
            cleaned = clean_email(value)
            if cleaned is None or len(cleaned) > 320:
                issues.append(Issue(path, "البريد الإلكتروني غير صحيح"))
                continue
            value = cleaned
        elif key == _PHONE_FIELD:
            value = re.sub(r"[\s\-()]", "", value.translate(_ARABIC_DIGITS))
            value = "+" + value[2:] if value.startswith("00") else value
            if not PHONE_RE.match(value):
                issues.append(Issue(path, "اكتب الرقم مع رمز الدولة"))
                continue
        elif key == "team_size":
            if value not in {o["id"] for o in field.get("options") or []}:
                issues.append(Issue(path, "اختر من القائمة"))
                continue
        elif len(value) > 200:
            issues.append(Issue(path, "النص أطول من المسموح"))
            continue
        out[key] = value
    return out, issues


def team_size_label(doc: dict[str, Any], option_id: str | None) -> str | None:
    for field in doc["contact"]["fields"]:
        if field["id"] == "team_size":
            return next((o["label"] for o in field.get("options") or [] if o["id"] == option_id), option_id)
    return option_id
