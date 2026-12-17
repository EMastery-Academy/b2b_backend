"""One-off (Dec 2026): bring stored needs-analysis forms to the «every question required» form.

Pages and the edited template keep their own copy of the form, so a change of the built-in form does
not reach them. This applies the same changes to those copies and leaves wording that someone edited
in the dashboard alone:

  - remove q1_5, q1_16 and q4_4 (each repeated another question);
  - every question required; codes renumbered;
  - the sender's details in the closing section, before «معلومات ختامية» (they were first for a day);
  - q2_4 only when a system is chosen; q2_go gets «3 – 6 أشهر»; a few hints;
  - q2_2: no limit on how many features are «أساسي».

Run it AFTER migrations/20270224_crm_needs_versions.sql, which first keeps a copy of the old form
with the answers already sent. Safe to run again.

    python scripts/upgrade_needs_forms.py            show what would change
    python scripts/upgrade_needs_forms.py --apply    save

On the server: ansible-playbook infra/ansible/run-script.yml -e script=upgrade_needs_forms.py -e args=--apply
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
from pathlib import Path
from typing import Any

if "__file__" in globals():  # fed on stdin by infra/ansible/run-script.yml: PYTHONPATH is set there
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.modules.sales.domain import needs_form  # noqa: E402

REMOVED = {"q1_5", "q1_16", "q4_4"}
SENDER, CLOSING = "s00", "s05"
# What the old built-in form said; a stored value that differs was edited by someone and stays.
OLD_QUESTION: dict[str, dict[str, Any]] = {
    "q2_2": {"hint": "اختر «أساسي» لخمس مزايا فقط كحد أقصى، حتى تتضح أولوياتكم الفعلية", "max_essential": 5},
    "q2_go": {"columns": 3},
    "q2_4": {"label": "اسم النظام ومزوّده إن وُجد", "show_if": None},
    "q2_7": {"hint": None},
    "q3_9": {"label": "إن وُجد، ما نوعه وكميته التقريبية؟"},
    "q4_10": {"hint": None},
}
OLD_STEP: dict[str, dict[str, Any]] = {
    "s00": {"section_title": ("بيانات المرسل", "بيانات المستفيد"), "title": ("بيانات المستفيد",),
            "subtitle": ("معلومات التواصل مع الشخص المسؤول عن تعبئة النموذج",)},
    "s01b": {"title": ("لغة التدريب والممارسات",)},
}
OLD_MINUTES = "15 – 20"


def _take(target: dict[str, Any], source: dict[str, Any], field: str) -> None:
    if source.get(field) is None:
        target.pop(field, None)
    else:
        target[field] = copy.deepcopy(source[field])


def upgrade_form(doc: dict[str, Any]) -> dict[str, Any]:
    new = needs_form.default_template()
    new_questions, new_steps = needs_form.question_map(new), {s["id"]: s for s in new["steps"]}
    out = copy.deepcopy(doc)
    for step in out["steps"]:
        for field, old in OLD_STEP.get(step["id"], {}).items():
            if step.get(field) in old:
                _take(step, new_steps[step["id"]], field)
        step["questions"] = [q for q in step["questions"] if q["id"] not in REMOVED]
        for q in step["questions"]:
            for field, old in OLD_QUESTION.get(q["id"], {}).items():
                if q.get(field) == old:
                    _take(q, new_questions[q["id"]], field)
            if q["id"] == "q2_go" and not any(o["value"] == "3_6m" for o in q["options"]):
                at = next((i + 1 for i, o in enumerate(q["options"]) if o["value"] == "1_3m"), len(q["options"]))
                q["options"].insert(at, {"value": "3_6m", "label": "3 – 6 أشهر"})
            if q["type"] != "info":
                q.pop("optional", None)
                q["required"] = True
    out["steps"] = [s for s in out["steps"] if s["questions"]]
    sender = [s for s in out["steps"] if s["id"] == SENDER]
    rest = [s for s in out["steps"] if s["id"] != SENDER]
    for step in sender:
        step["section"] = new_steps[SENDER]["section"]
    at = next((i for i, s in enumerate(rest) if s["id"] == CLOSING), len(rest))
    out["steps"] = rest[:at] + sender + rest[at:]
    counters: dict[str, int] = {}
    for step in out["steps"]:
        for q in step["questions"]:
            if q.get("code"):
                counters[step["section"]] = counters.get(step["section"], 0) + 1
                q["code"] = f"{int(step['section'])}.{counters[step['section']]}"
    return out


def describe(before: dict[str, Any], after: dict[str, Any]) -> str:
    old, new = needs_form.question_map(before), needs_form.question_map(after)
    changed = [i for i in new if i in old and {k: v for k, v in new[i].items() if k not in ("code", "required", "optional")}
               != {k: v for k, v in old[i].items() if k not in ("code", "required", "optional")}]
    required = sum(1 for i in new if new[i].get("required") and not old.get(i, {}).get("required"))
    return f"removed {sorted(set(old) - set(new))}, newly required {required}, reworded {changed}"


async def main(apply: bool) -> None:
    from sqlalchemy import text

    from app.modules.sales.infrastructure.database import crm_session

    async with crm_session() as session:
        pages = (await session.execute(text(
            "SELECT page_hash, company, config_json, revision FROM crm.company_pages WHERE kind = N'needs'"))).mappings().all()
        for row in pages:
            config = json.loads(row["config_json"] or "{}")
            needs = config.get("needs") or {}
            form = needs.get("form")
            if not form:
                print(f"page {row['page_hash']} {row['company']}: no stored form")
                continue
            new = upgrade_form(form)
            text_copy = needs.get("copy") or {}
            minutes = text_copy.get("estimated_minutes") == OLD_MINUTES
            if new == form and not minutes:
                print(f"page {row['page_hash']} {row['company']}: up to date")
                continue
            print(f"page {row['page_hash']} {row['company']}: {describe(form, new)}")
            if problems := needs_form.validate_doc(new):
                raise SystemExit(f"the new form is not valid: {problems}")
            if apply:
                needs["form"] = new
                if minutes:
                    text_copy["estimated_minutes"] = needs_form.default_copy()["estimated_minutes"]
                done = await session.execute(text(
                    "UPDATE crm.company_pages SET config_json = :c, revision = revision + 1, updated_at = SYSUTCDATETIME() "
                    "WHERE page_hash = :h AND revision = :r"),
                    {"c": json.dumps(config, ensure_ascii=False), "h": row["page_hash"], "r": row["revision"]})
                print("  saved" if done.rowcount == 1 else "  NOT saved: someone edited the page meanwhile, run again")
        templates = (await session.execute(text("SELECT template_key, doc_json FROM crm.needs_templates"))).mappings().all()
        for row in templates:
            doc = json.loads(row["doc_json"])
            new = upgrade_form(doc)
            print(f"template {row['template_key']}: {'up to date' if new == doc else describe(doc, new)}")
            if apply and new != doc:
                await session.execute(text(
                    "UPDATE crm.needs_templates SET doc_json = :d, revision = revision + 1, updated_at = SYSUTCDATETIME() "
                    "WHERE template_key = :k"), {"d": json.dumps(new, ensure_ascii=False), "k": row["template_key"]})
        await session.commit()
    print("applied" if apply else "dry run: nothing saved")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    asyncio.run(main(parser.parse_args().apply))
