"""The numbers behind an assessment's analytics tab. Pure: rows in, chart data out.

Answer breakdowns, scores, levels and axes count finished attempts only, so they all describe the
same people. The funnel counts everyone who started.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, tzinfo
from typing import Any

from app.modules.sales.domain.assessments import MEDIUM, STRONG, WEAK

NO_SOURCE = "(none)"


def merged_questions(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Questions of every version (``docs`` newest first): the newest wording, plus questions and
    options that only older versions had, marked ``retired``."""
    out: dict[str, dict[str, Any]] = {}
    for index, doc in enumerate(docs):
        axes = {a["id"]: a["label"] for a in doc["axes"]}
        for q in doc["questions"]:
            entry = out.setdefault(q["id"], {"id": q["id"], "label": q["label"], "axis": axes.get(q.get("axis")),
                                             "scored": q.get("axis") is not None, "retired": index > 0, "options": {}})
            for o in q["options"]:
                entry["options"].setdefault(o["id"], {"id": o["id"], "label": o["label"], "retired": index > 0})
    return [{**q, "options": list(q["options"].values())} for q in out.values()]


def _average(values: list[int]) -> float | None:
    return round(sum(values) / len(values), 1) if values else None


def _share(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def analytics(
    *,
    docs: list[dict[str, Any]],
    responses: list[dict[str, Any]],
    answers: list[dict[str, Any]],
    days: list[date],
    tz: tzinfo,
    finished_only: bool,
) -> dict[str, Any]:
    """``docs``: the versions in scope, newest first. ``finished_only``: a filter is on that only
    finished attempts can match (team size, level, an answer), so starts and the funnel mean nothing."""
    questions = merged_questions(docs)
    newest = docs[0] if docs else {"axes": [], "levels": [], "contact": {"fields": []}, "questions": []}
    done = [r for r in responses if r["status"] == "completed"]
    done_ids = {r["response_id"] for r in done}
    scores = [int(r["score"]) for r in done]

    chosen: dict[str, Counter[str]] = {}
    reached: Counter[str] = Counter()
    by_response: dict[str, dict[str, str]] = {}
    for a in answers:
        reached[a["question_id"]] += 1
        if a["response_id"] in done_ids:
            chosen.setdefault(a["question_id"], Counter())[a["option_id"]] += 1
            by_response.setdefault(a["response_id"], {})[a["question_id"]] = a["option_id"]

    def local_day(value: datetime) -> date:
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(tz).date()

    started_on = Counter(local_day(r["started_at"]) for r in responses)
    finished_on = Counter(local_day(r["completed_at"]) for r in done)

    axis_rows: dict[str, list[dict[str, Any]]] = {}
    for r in done:
        for axis in (r.get("result") or {}).get("axes") or []:
            axis_rows.setdefault(axis["id"], []).append(axis)

    levels = Counter(r["level_id"] for r in done)
    sizes = next((f.get("options") or [] for f in newest["contact"]["fields"] if f["id"] == "team_size"), [])
    size_ids = [o["id"] for o in sizes]
    sources: dict[str, list[dict[str, Any]]] = {}
    for r in responses:
        sources.setdefault(r.get("utm_source") or NO_SOURCE, []).append(r)

    return {
        "totals": {
            "started": None if finished_only else len(responses),
            "completed": len(done),
            "completion_rate": None if finished_only else _share(len(done), len(responses)),
            "avg_score": _average(scores),
        },
        "days": [d.isoformat() for d in days],
        "series": [
            *([] if finished_only else [{"key": "started", "total": len(responses), "points": [started_on[d] for d in days]}]),
            {"key": "completed", "total": len(done), "points": [finished_on[d] for d in days]},
        ],
        # Questions of the newest version, in order; "lost" = gave the previous answer but not this one.
        "funnel": None if finished_only else _funnel(newest, len(responses), reached, len(done)),
        "scores": [{"from": low, "to": 100 if low == 90 else low + 9,
                    "count": sum(1 for s in scores if min(s // 10, 9) * 10 == low)} for low in range(0, 100, 10)],
        "levels": [{"id": lv["id"], "name": lv["name"], "min": lv["min"], "max": lv["max"], "count": levels[lv["id"]],
                    "percent": _share(levels[lv["id"]], len(done))} for lv in newest["levels"]],
        "axes": [
            {"id": a["id"], "label": a["label"], "average": _average([x["percent"] for x in axis_rows.get(a["id"], [])]),
             **{band: sum(1 for x in axis_rows.get(a["id"], []) if x["band"] == band) for band in (STRONG, MEDIUM, WEAK)}}
            for a in newest["axes"]
        ],
        "questions": [
            {**q, "answered": (n := sum(chosen.get(q["id"], Counter()).values())),
             "options": [{**o, "count": chosen.get(q["id"], Counter())[o["id"]],
                          "percent": _share(chosen.get(q["id"], Counter())[o["id"]], n)} for o in q["options"]]}
            for q in questions
        ],
        "team_sizes": [{"id": o["id"], "label": o["label"], "count": sum(1 for r in done if r["team_size"] == o["id"])}
                       for o in sizes],
        # Unscored questions («أكبر تحدٍّ») against the team size.
        "by_team_size": [
            {"question_id": q["id"], "label": q["label"], "team_sizes": sizes, "rows": [
                {"id": o["id"], "label": o["label"],
                 "counts": [sum(1 for r in done if r["team_size"] == size
                                and by_response.get(r["response_id"], {}).get(q["id"]) == o["id"]) for size in size_ids]}
                for o in q["options"]]}
            for q in questions if not q["scored"] and size_ids
        ],
        "sources": sorted(
            ({"source": key, "started": None if finished_only else len(rows),
              "completed": len(mine := [r for r in rows if r["status"] == "completed"]),
              "avg_score": _average([int(r["score"]) for r in mine])} for key, rows in sources.items()),
            key=lambda s: (-(s["started"] or s["completed"]), s["source"]),
        ),
    }


def _funnel(doc: dict[str, Any], started: int, reached: Counter[str], completed: int) -> list[dict[str, Any]]:
    steps = [("started", None, started), *((q["id"], q["label"], reached[q["id"]]) for q in doc["questions"]),
             ("completed", None, completed)]
    out, previous = [], started
    for key, label, count in steps:
        out.append({"key": key, "label": label, "count": count, "lost": max(previous - count, 0),
                    "percent": _share(count, started)})
        previous = count
    return out
