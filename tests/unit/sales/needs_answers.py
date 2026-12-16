"""A complete set of answers to a needs form (every question is required)."""

from __future__ import annotations

from typing import Any

from app.modules.sales.domain import needs_form

SENDER = {"company": "ساسكو", "sector": "خدمات السيارات والمحطات", "name": "سارة", "job_title": "مديرة التدريب",
          "email": "sara@client.co", "phone": "+966551234567", "city": "الرياض"}


def full_answers(doc: dict[str, Any], **over: Any) -> dict[str, Any]:
    """Answers every visible question; by default with no LMS, no integration and no own content."""
    out: dict[str, Any] = {}
    chosen = {**SENDER, "q1_1": "gt3000", "q1_12": "no", "q2_3": ["none"], "q3_8": "no", "q5_5": "الأحد 10 صباحاً", **over}
    for q in needs_form.questions(doc):
        qid, kind = q["id"], q["type"]
        if kind == "info" or not needs_form.is_visible(q, out):
            continue
        rows = [r["id"] for r in q.get("rows") or []]
        if qid in chosen:
            out[qid] = chosen[qid]
        elif kind == "single":
            out[qid] = q["options"][0]["value"]
        elif kind == "multi":
            out[qid] = [q["options"][0]["value"]]
        elif kind == "count_table":
            out[qid] = dict.fromkeys(rows, 10)
        elif kind == "importance_matrix":
            out[qid] = {r: "essential" if i < 3 else "desired" for i, r in enumerate(rows)}
        elif kind == "rank":
            out[qid] = {r: i + 1 for i, r in enumerate(rows[: q["pick"]])}
        elif kind == "scale":
            out[qid] = 4
        else:
            out[qid] = "لا يوجد"
    return out
