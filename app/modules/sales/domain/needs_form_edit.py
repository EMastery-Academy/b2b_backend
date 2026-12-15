"""Small, named edits to a needs form document (MCP ``pages.needs_form_edit``).

An agent rarely wants to resend a 60-question document to rename one step. These operations apply
to a copy of the document in order; the result is then checked with ``needs_form.validate_doc``
by the caller before it is saved. Pure code, no I/O.

Operations (``op`` plus its fields):

    step_update      {step_id, set: {title?, subtitle?, section?, section_title?, hidden?}}
    step_add         {step: {id, section, title, ...}, after?: step_id}     (no after = at the end)
    step_remove      {step_id}
    step_move        {step_id, to_index}                                    (0-based)
    question_add     {step_id, question: {id, type, label, ...}, after?: question_id}
    question_update  {question_id, set: {field: value | null}}             (null removes the field)
    question_remove  {question_id}
    question_move    {question_id, step_id, to_index?}                      (to another step or within one)
"""

from __future__ import annotations

import copy
from typing import Any

from app.modules.sales.domain.needs_form import live_form

STEP_FIELDS = ("title", "subtitle", "section", "section_title", "hidden")
OPS = ("step_update", "step_add", "step_remove", "step_move", "question_add", "question_update",
       "question_remove", "question_move")
MAX_OPS = 100


class FormEditError(Exception):
    def __init__(self, index: int, message: str) -> None:
        super().__init__(message)
        self.index = index
        self.message = message

    def as_issue(self) -> dict[str, Any]:
        return {"path": f"/ops/{self.index}", "message": self.message, "level": "error"}


def _steps(doc: dict[str, Any]) -> list[dict[str, Any]]:
    steps = doc.get("steps")
    if not isinstance(steps, list):
        steps = []
        doc["steps"] = steps
    return steps


def _step_index(doc: dict[str, Any], step_id: Any, i: int) -> int:
    for k, step in enumerate(_steps(doc)):
        if isinstance(step, dict) and step.get("id") == step_id:
            return k
    raise FormEditError(i, f"no step with id {step_id!r}")


def _find_question(doc: dict[str, Any], question_id: Any, i: int) -> tuple[dict[str, Any], int]:
    for step in _steps(doc):
        questions = step.get("questions") if isinstance(step, dict) else None
        for k, q in enumerate(questions or []):
            if isinstance(q, dict) and q.get("id") == question_id:
                return step, k
    raise FormEditError(i, f"no question with id {question_id!r}")


def _question_exists(doc: dict[str, Any], question_id: Any) -> bool:
    return any(isinstance(q, dict) and q.get("id") == question_id
               for step in _steps(doc) if isinstance(step, dict) for q in step.get("questions") or [])


def _clamp(index: Any, length: int, i: int) -> int:
    if index is None:
        return length
    if not isinstance(index, int) or isinstance(index, bool):
        raise FormEditError(i, "to_index must be an integer")
    return max(0, min(index, length))


def _apply(doc: dict[str, Any], op: dict[str, Any], i: int) -> None:
    kind = op.get("op")
    steps = _steps(doc)
    if kind == "step_update":
        fields = op.get("set")
        if not isinstance(fields, dict) or not fields:
            raise FormEditError(i, "set must be a non-empty object")
        unknown = sorted(set(fields) - set(STEP_FIELDS))
        if unknown:
            raise FormEditError(i, f"step fields you can set: {', '.join(STEP_FIELDS)} (not {', '.join(unknown)})")
        step = steps[_step_index(doc, op.get("step_id"), i)]
        for key, value in fields.items():
            if value is None:
                step.pop(key, None)
            else:
                step[key] = value
    elif kind == "step_add":
        step = op.get("step")
        if not isinstance(step, dict) or not step.get("id"):
            raise FormEditError(i, "step must be an object with an id")
        if any(isinstance(s, dict) and s.get("id") == step["id"] for s in steps):
            raise FormEditError(i, f"step id {step['id']!r} is already used")
        new = copy.deepcopy(step)
        new.setdefault("questions", [])
        at = len(steps) if op.get("after") is None else _step_index(doc, op["after"], i) + 1
        steps.insert(at, new)
    elif kind == "step_remove":
        steps.pop(_step_index(doc, op.get("step_id"), i))
    elif kind == "step_move":
        step = steps.pop(_step_index(doc, op.get("step_id"), i))
        steps.insert(_clamp(op.get("to_index"), len(steps), i), step)
    elif kind == "question_add":
        question = op.get("question")
        if not isinstance(question, dict) or not question.get("id"):
            raise FormEditError(i, "question must be an object with an id")
        if _question_exists(doc, question["id"]):
            raise FormEditError(i, f"question id {question['id']!r} is already used (use question_update)")
        step = steps[_step_index(doc, op.get("step_id"), i)]
        questions = step.setdefault("questions", [])
        if op.get("after") is None:
            at = len(questions)
        else:
            at = next((k + 1 for k, q in enumerate(questions) if isinstance(q, dict) and q.get("id") == op["after"]),
                      None)
            if at is None:
                raise FormEditError(i, f"no question {op['after']!r} in step {step.get('id')!r}")
        questions.insert(at, copy.deepcopy(question))
    elif kind == "question_update":
        fields = op.get("set")
        if not isinstance(fields, dict) or not fields:
            raise FormEditError(i, "set must be a non-empty object")
        if "id" in fields:
            raise FormEditError(i, "a question id cannot change (answers are stored under it): remove and add")
        step, k = _find_question(doc, op.get("question_id"), i)
        question = step["questions"][k]
        for key, value in fields.items():
            if value is None:
                question.pop(key, None)
            else:
                question[key] = copy.deepcopy(value)
    elif kind == "question_remove":
        step, k = _find_question(doc, op.get("question_id"), i)
        step["questions"].pop(k)
    elif kind == "question_move":
        step, k = _find_question(doc, op.get("question_id"), i)
        question = step["questions"].pop(k)
        target = steps[_step_index(doc, op.get("step_id"), i)]
        questions = target.setdefault("questions", [])
        questions.insert(_clamp(op.get("to_index"), len(questions), i), question)
    else:
        raise FormEditError(i, f"unknown op {kind!r}; one of: {', '.join(OPS)}")


def apply_ops(doc: dict[str, Any], ops: list[dict[str, Any]]) -> dict[str, Any]:
    """A new document with every operation applied in order; ``FormEditError`` names the failing op."""
    if len(ops) > MAX_OPS:
        raise FormEditError(MAX_OPS, f"at most {MAX_OPS} operations per call")
    out = copy.deepcopy(doc)
    for i, op in enumerate(ops):
        if not isinstance(op, dict):
            raise FormEditError(i, "each op must be an object")
        _apply(out, op, i)
    return out


def _short(text: Any, limit: int = 90) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def outline(doc: dict[str, Any], *, questions: bool = True) -> list[dict[str, Any]]:
    """Steps (and their questions) without the long texts: what an agent needs to plan edits."""
    live_ids = {s.get("id") for s in live_form(doc)["steps"]}
    out = []
    for index, step in enumerate(doc.get("steps") or []):
        if not isinstance(step, dict):
            continue
        row: dict[str, Any] = {
            "index": index, "id": step.get("id"), "section": step.get("section"), "title": step.get("title"),
            "hidden": bool(step.get("hidden")) or step.get("id") not in live_ids,
            "question_count": len(step.get("questions") or []),
        }
        if questions:
            row["questions"] = [
                {key: value for key, value in {
                    "id": q.get("id"), "code": q.get("code"), "type": q.get("type"), "label": _short(q.get("label")),
                    "required": bool(q.get("required")) or None, "hidden": bool(q.get("hidden")) or None,
                    "show_if": q.get("show_if"),
                    "options": len(q.get("options") or []) or None, "rows": len(q.get("rows") or []) or None,
                }.items() if value is not None}
                for q in step.get("questions") or [] if isinstance(q, dict)
            ]
        out.append(row)
    return out


__all__ = ["MAX_OPS", "OPS", "STEP_FIELDS", "FormEditError", "apply_ops", "outline"]
