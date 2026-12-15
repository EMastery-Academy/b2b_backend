"""Step-by-step edits of a needs form (MCP pages.needs_form_edit)."""

from __future__ import annotations

import pytest

from app.modules.sales.domain import needs_form
from app.modules.sales.domain.needs_form_edit import FormEditError, apply_ops, outline


def _doc() -> dict:
    return needs_form.default_template()


def test_ops_apply_in_order_and_keep_the_original() -> None:
    doc = _doc()
    first = doc["steps"][0]["id"]
    out = apply_ops(doc, [
        {"op": "step_update", "step_id": first, "set": {"title": "بياناتكم", "hidden": True}},
        {"op": "question_add", "step_id": first, "question": {"id": "q_extra", "type": "text", "label": "سؤال"},
         "after": doc["steps"][0]["questions"][0]["id"]},
        {"op": "question_update", "question_id": "q_extra", "set": {"required": True, "hint": "تلميح"}},
        {"op": "question_update", "question_id": "q_extra", "set": {"hint": None}},
        {"op": "step_move", "step_id": first, "to_index": 99},
    ])
    assert doc["steps"][0]["id"] == first and "hidden" not in doc["steps"][0]  # untouched
    moved = out["steps"][-1]
    assert moved["id"] == first and moved["title"] == "بياناتكم" and moved["hidden"] is True
    extra = moved["questions"][1]
    assert extra == {"id": "q_extra", "type": "text", "label": "سؤال", "required": True}
    assert not needs_form.validate_doc(out)


def test_add_remove_and_move_between_steps() -> None:
    doc = _doc()
    out = apply_ops(doc, [
        {"op": "step_add", "step": {"id": "s_new", "section": "05", "section_title": "ختام", "title": "خطوة جديدة"},
         "after": doc["steps"][0]["id"]},
        {"op": "question_move", "question_id": doc["steps"][0]["questions"][-1]["id"], "step_id": "s_new"},
    ])
    assert out["steps"][1]["id"] == "s_new" and len(out["steps"][1]["questions"]) == 1
    out = apply_ops(out, [{"op": "question_remove", "question_id": out["steps"][1]["questions"][0]["id"]},
                          {"op": "step_remove", "step_id": "s_new"}])
    assert [s["id"] for s in out["steps"]] == [s["id"] for s in doc["steps"]]


@pytest.mark.parametrize(("op", "message"), [
    ({"op": "step_update", "step_id": "nope", "set": {"title": "x"}}, "no step"),
    ({"op": "step_update", "step_id": "s00", "set": {"questions": []}}, "step fields"),
    ({"op": "question_update", "question_id": "company", "set": {"id": "x"}}, "cannot change"),
    ({"op": "question_add", "step_id": "s00", "question": {"id": "company", "type": "text", "label": "x"}},
     "already used"),
    ({"op": "explode"}, "unknown op"),
])
def test_bad_ops_name_the_failing_index(op, message) -> None:
    with pytest.raises(FormEditError) as error:
        apply_ops(_doc(), [{"op": "step_update", "step_id": "s00", "set": {"subtitle": "ok"}}, op])
    assert error.value.index == 1 and message in error.value.message
    assert error.value.as_issue()["path"] == "/ops/1"


def test_an_edit_can_still_break_validation() -> None:
    out = apply_ops(_doc(), [{"op": "question_update", "question_id": "company", "set": {"type": "bogus"}}])
    assert needs_form.validate_doc(out)


def test_outline_is_short_and_marks_hidden_steps() -> None:
    doc = _doc()
    doc["steps"][1]["hidden"] = True
    rows = outline(doc)
    assert rows[1]["hidden"] is True and rows[0]["hidden"] is False
    assert all(len(q["label"]) <= 90 for row in rows for q in row["questions"])
    assert "questions" not in outline(doc, questions=False)[0]
