"""Rewrites tests/fixtures/needs_form_vectors.json after the default form or its rules change, then
copy the file to the page: b2b_sites/business/src/company/needs/needs.vectors.json.

    uv run python scripts/gen_needs_vectors.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.modules.sales.domain import needs_form as nf  # noqa: E402
from tests.unit.sales.needs_answers import full_answers  # noqa: E402

DOC = nf.default_template()
FULL = full_answers(DOC)
WATCH = ["q1_13", "q1_19", "q2_4", "q3_9"]
essential = list(FULL["q2_2"])


def without(*ids: str) -> dict:
    return {k: v for k, v in FULL.items() if k not in ids}


CASES = [
    ("empty draft is fine", False, {}),
    ("empty submit lists every visible question", True, {}),
    ("complete submit (no LMS)", True, FULL),
    ("one answer missing", True, without("q1_2")),
    ("LMS questions are required when used", True, {**FULL, "q1_12": "yes", "q1_13": "منصة داخلية", "q1_17": 3}),
    ("complete submit with every condition on", True,
     full_answers(DOC, q1_12="yes", q2_3=["hrms"], q3_8="large")),
    ("a table needs all its rows", True, {**FULL, "q1_4": {"top": "12", "frontline": "1,500"}}),
    ("a zero counts as an answer", True, {**FULL, "q1_6n": {"trainees": 40, "non_arabic": 0}}),
    ("the matrix needs all its rows", True, {**FULL, "q2_2": {"upload": "essential"}}),
    ("six essentials are too many", True,
     {**FULL, "q2_2": {r: "essential" if i < 6 else "no" for i, r in enumerate(essential)}}),
    ("five essentials are fine", True,
     {**FULL, "q2_2": {r: "essential" if i < 5 else "no" for i, r in enumerate(essential)}}),
    ("the ranking must be whole", True, {**FULL, "q4_3": {"gaps": 1, "idp": 2}}),
    ("rank numbers must be unique", True, {**FULL, "q4_3": {"gaps": 1, "idp": 1}}),
    ("rank beyond pick", True, {**FULL, "q4_3": {"gaps": 6}}),
    ("unknown option", True, {**FULL, "q1_12": "maybe"}),
    ("other needs its text", True, {**FULL, "q1_3": ["hr", "other"]}),
    ("other text kept", True, {**FULL, "q1_3": ["hr", "other"], "q1_3_other": "الاستدامة"}),
    ("bad email and phone", True, {**FULL, "email": "nope", "phone": "12"}),
    ("scale out of range", True, {**full_answers(DOC, q1_12="previous"), "q1_17": 9}),
    ("hidden show_if answer is ignored for required", True, {**FULL, "q1_13": "old"}),
    ("removed questions are dropped", False, {"q4_4": ["development"], "q1_5": "ar", "q1_6n": {"trainees": "120"}}),
    ("single answer to a multi question", False, {"q4_5": "idp"}),
]

out = []
for name, final, answers in CASES:
    cleaned, issues = nf.validate_answers(DOC, answers, final=final)
    qmap = nf.question_map(DOC)
    out.append({"name": name, "final": final, "answers": answers, "expected": {
        "cleaned": cleaned, "issues": sorted({i.path for i in issues}), "progress_pct": nf.progress_pct(DOC, cleaned),
        "visible": {q: nf.is_visible(qmap[q], cleaned) for q in WATCH}}})
path = ROOT / "tests/fixtures/needs_form_vectors.json"
path.write_text(json.dumps({"doc": DOC, "cases": out}, ensure_ascii=False, indent=1) + "\n")
for case in out:
    print(f"{case['name']}: {len(case['expected']['issues'])} issue(s), {case['expected']['progress_pct']}%")
