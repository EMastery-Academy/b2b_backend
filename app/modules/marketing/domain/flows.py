"""Custom marketing flows built in the operations dashboard (visual automation builder).

A flow is a graph the dashboard draws with xyflow:

    {"schema_version": 1,
     "nodes": [{"id": "n1", "type": "trigger", "props": {...}, "position": {"x": 0, "y": 0}}, ...],
     "edges": [{"id": "e1", "source": "n1", "target": "n2", "handle": "next"}, ...]}

One ``FlowRunWorkflow`` (workflows/flow_workflow.py) walks one published version for one marketing
contact. Its input is a pinned copy of the graph, so editing or publishing a flow only changes runs
that start afterwards. Every action goes through marketing's ``crm_step`` guard like the built-in
automations (marketing email with unsubscribe link and daily cap, rep task as a
``marketing.sales_signal`` event, tag mirror, CRM note through the neutral CRM port), so the
global gates hold. WhatsApp steps are accepted (same contract as the B2C backend) but skipped:
sending WhatsApp belongs to sales, which marketing may not call.

Node types (``NODE_TYPES``):

    trigger      what starts a run: a lifecycle event, a tag, an intent signal or a score; who may
                 enter (required / excluded tags, leads only); when a run ends early (exit tags,
                 intent goal); re-entry once per contact or once a month
    send_email   one studio / marketing template (``branch`` picks a {key}_{value} variant)
    rep_task     task for the lead's rep (a SALES_SIGNAL_KEYS key; sales creates it)
    add_tag      mirror a tag onto the marketing contact (reserved groups refused)
    comment      note on the lead's CRM timeline (deal, else lead)
    whatsapp     one approved WhatsApp template (catalog key); skipped in b2b (not_available_in_b2b)
    wait         a duration (business hours by default)
    wait_event   wait for an event / tag / signal, with a timeout ("event" | "timeout" handles)
    condition    has tag / intent at least / is a lead ("yes" | "no" handles)
    split        A/B split by a stable hash of the contact ("a" | "b" handles)
    exit         end of the run

Pure and deterministic: safe to import from workflow code.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from app.modules.marketing.domain.automations import AUTOMATIONS, LEAD_DONE, Action, Key
from app.modules.marketing.domain.events import SALES_SIGNAL_KEYS, MarketingEvent
from app.modules.marketing.domain.intent import POINTS

SCHEMA_VERSION = 1
MAX_NODES = 80
MAX_EDGES = 200
MAX_WAIT_DAYS = 180
MAX_EVENT_TIMEOUT_DAYS = 90
MAX_LIST = 20
DEFAULT_DAILY_CAP = 500
STATUSES = ("draft", "published", "paused", "archived")
# Every custom flow ends for duplicates and customers unless the author removes these.
DEFAULT_EXIT_TAGS = ("flag:duplicate",)

TRIGGER_ON = ("event", "tag_added", "signal", "intent", "stage")
WAIT_ON = ("event", "tag_added", "signal", "stage")
EVENTS = tuple(e.value for e in MarketingEvent) + ("pricing_visit",)
SIGNALS = tuple(POINTS)
CONDITION_CHECKS = ("has_tag", "intent_at_least", "is_lead")
UNITS = {"minutes": 60, "hours": 3600, "days": 86400}
# Groups the journeys own: a flow may read them (conditions, exit tags) but never write them.
RESERVED_TAG_PREFIXES = ("stage:", "flag:", "evt:", "time:", "form:", "sa-")

_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_TAG = re.compile(r"^[a-z0-9_-]{1,30}:[a-z0-9_.-]{1,60}$")
_KEY = re.compile(r"^[a-z0-9_]{1,60}$")
FLOW_ID = re.compile(r"^[a-z0-9]{10,16}$")
# A CRM stage: "lead:<status id>" or "deal:<stage id>" (deal ids may carry Bitrix's "C<n>:" prefix).
STAGE = re.compile(r"^(lead|deal):[A-Za-z0-9_\-]{1,40}(:[A-Za-z0-9_\-]{1,40})?$")
# What a "update CRM fields" step may set (neutral names; the CRM port maps them).
CRM_UPDATE_FIELDS = ("title", "comments", "assignee_id", "source_description", "amount")


@dataclass(frozen=True)
class NodeType:
    type: str
    group: str  # trigger | action | control | logic
    handles: tuple[str, ...]
    label_ar: str
    label_en: str


NODE_TYPES: dict[str, NodeType] = {
    t.type: t
    for t in (
        NodeType("trigger", "trigger", ("next",), "البداية", "Trigger"),
        NodeType("send_email", "action", ("next",), "إرسال بريد", "Send email"),
        NodeType("rep_task", "action", ("next",), "مهمة للمندوب", "Rep task"),
        NodeType("add_tag", "action", ("next",), "إضافة وسم", "Add tag"),
        NodeType("comment", "action", ("next",), "ملاحظة في Bitrix", "Bitrix note"),
        NodeType("whatsapp", "action", ("next",), "قالب واتساب", "WhatsApp template"),
        NodeType("crm_move", "action", ("next",), "نقل إلى مرحلة", "Move to stage"),
        NodeType("crm_update", "action", ("next",), "تحديث بيانات Bitrix", "Update CRM fields"),
        NodeType("wait", "control", ("next",), "انتظار", "Wait"),
        NodeType("wait_event", "control", ("event", "timeout"), "انتظار حدث", "Wait for event"),
        NodeType("condition", "logic", ("yes", "no"), "شرط", "Condition"),
        NodeType("split", "logic", ("a", "b"), "تقسيم A/B", "A/B split"),
        NodeType("exit", "control", (), "النهاية", "Exit"),
    )
}
ACTION_TYPES = frozenset(t for t, spec in NODE_TYPES.items() if spec.group == "action")


class FlowGraphError(ValueError):
    """The graph cannot be read at all (not a dict, no node list)."""


# ---------------------------------------------------------------------------- reading


@dataclass(frozen=True)
class Graph:
    nodes: dict[str, dict[str, Any]]
    edges: dict[tuple[str, str], str]  # (source, handle) -> target
    trigger: str | None

    def node(self, node_id: str) -> dict[str, Any]:
        return self.nodes[node_id]

    def props(self, node_id: str) -> dict[str, Any]:
        props = self.nodes[node_id].get("props")
        return props if isinstance(props, dict) else {}

    def next(self, node_id: str, handle: str = "next") -> str | None:
        return self.edges.get((node_id, handle))


def read(graph: Any) -> Graph:
    """Index a graph that already passed ``validate`` (or the engine's pinned copy)."""
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        raise FlowGraphError("graph must be an object with a node list")
    nodes = {str(n["id"]): n for n in graph["nodes"] if isinstance(n, dict) and n.get("id") is not None}
    edges: dict[tuple[str, str], str] = {}
    for e in graph.get("edges") or []:
        if isinstance(e, dict) and e.get("source") in nodes and e.get("target") in nodes:
            edges.setdefault((str(e["source"]), str(e.get("handle") or "next")), str(e["target"]))
    trigger = next((i for i, n in nodes.items() if n.get("type") == "trigger"), None)
    return Graph(nodes, edges, trigger)


def trigger_props(graph: Any) -> dict[str, Any]:
    g = read(graph)
    return g.props(g.trigger) if g.trigger else {}


def email_keys(graph: Any) -> list[str]:
    """Base template keys the flow sends (the publish check wants published copy for each)."""
    g = read(graph)
    return list(dict.fromkeys(
        str(g.props(i).get("template_key")) for i, n in g.nodes.items()
        if n.get("type") == "send_email" and g.props(i).get("template_key")
    ))


# ---------------------------------------------------------------------------- validation


def _issue(code: str, message: str, *, node: str | None = None, edge: str | None = None, level: str = "error") -> dict:
    out: dict[str, Any] = {"level": level, "code": code, "message": message}
    if node is not None:
        out["node"] = node
    if edge is not None:
        out["edge"] = edge
    return out


def _tags(value: Any, field: str, node: str, issues: list[dict]) -> None:
    if value in (None, []):
        return
    if not isinstance(value, list) or len(value) > MAX_LIST:
        issues.append(_issue("bad_tags", f"{field}: a list of at most {MAX_LIST} tags", node=node))
        return
    for tag in value:
        if not isinstance(tag, str) or not _TAG.match(tag):
            issues.append(_issue("bad_tag", f"{field}: '{tag}' is not group:value", node=node))


def _int(value: Any, lo: int, hi: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if lo <= number <= hi and float(value) == number else None


def _stage(value: Any, node: str, issues: list[dict], known: dict[str, set[str]]) -> None:
    if not (isinstance(value, str) and STAGE.match(value)):
        issues.append(_issue("bad_stage", "stage looks like lead:<status id> or deal:<stage id>", node=node))
    elif "stages" in known and value not in known["stages"]:
        issues.append(_issue("unknown_stage", f"'{value}' is not a CRM stage (sync the stages first)", node=node))


def _on_value(props: dict, node: str, issues: list[dict], allowed_on: tuple[str, ...],
              known: dict[str, set[str]] | None = None) -> None:
    on, value = props.get("on"), props.get("value")
    if on not in allowed_on:
        issues.append(_issue("bad_on", f"choose what starts it: {', '.join(allowed_on)}", node=node))
        return
    if on == "event" and value not in EVENTS:
        issues.append(_issue("bad_event", f"unknown event '{value}'", node=node))
    elif on == "tag_added" and not (isinstance(value, str) and _TAG.match(value)):
        issues.append(_issue("bad_tag", "tag must look like group:value", node=node))
    elif on == "signal" and value not in SIGNALS and not (isinstance(value, str) and value.startswith("pricing_click_")):
        issues.append(_issue("bad_signal", f"unknown signal '{value}'", node=node))
    elif on == "intent" and _int(value, 1, 500) is None:
        issues.append(_issue("bad_intent", "score must be 1–500", node=node))
    elif on == "stage":
        _stage(value, node, issues, known or {})


def _check_props(node_id: str, kind: str, props: dict, issues: list[dict], known: dict[str, set[str]]) -> None:
    if kind == "trigger":
        _on_value(props, node_id, issues, TRIGGER_ON, known)
        for field in ("require_tags", "exclude_tags", "exit_tags"):
            _tags(props.get(field), field, node_id, issues)
        if props.get("exit_intent") not in (None, "") and _int(props.get("exit_intent"), 1, 500) is None:
            issues.append(_issue("bad_intent", "exit score must be 1–500", node=node_id))
        if props.get("reentry", "once") not in ("once", "monthly"):
            issues.append(_issue("bad_reentry", "re-entry is once or monthly", node=node_id))
    elif kind == "send_email":
        key = props.get("template_key")
        if not (isinstance(key, str) and _KEY.match(key)):
            issues.append(_issue("missing_template", "choose an email", node=node_id))
        elif "emails" in known and key not in known["emails"]:
            issues.append(_issue("unpublished_email", f"'{key}' has no published copy", node=node_id))
        branch = props.get("branch")
        if branch not in (None, "") and not (isinstance(branch, str) and re.match(r"^[a-z0-9_-]{1,30}$", branch)):
            issues.append(_issue("bad_branch", "variant group is a tag group like pain or sector", node=node_id))
    elif kind == "rep_task":
        if props.get("signal") not in SALES_SIGNAL_KEYS:
            issues.append(_issue("bad_signal", "choose a rep task", node=node_id))
    elif kind == "add_tag":
        tag = props.get("tag")
        if not (isinstance(tag, str) and _TAG.match(tag)):
            issues.append(_issue("bad_tag", "tag must look like group:value", node=node_id))
        elif tag.startswith(RESERVED_TAG_PREFIXES):
            issues.append(_issue("reserved_tag", f"'{tag}' belongs to the journeys and cannot be set by a flow", node=node_id))
    elif kind == "comment":
        text = props.get("text")
        if not (isinstance(text, str) and text.strip()) or len(text) > 1000:
            issues.append(_issue("bad_text", "note text: 1–1000 characters", node=node_id))
    elif kind == "whatsapp":
        key = props.get("template")
        if not (isinstance(key, str) and _KEY.match(key)):
            issues.append(_issue("missing_template", "choose a WhatsApp template", node=node_id))
        elif "whatsapp" in known and key not in known["whatsapp"]:
            issues.append(_issue("unknown_whatsapp", f"'{key}' is not in the WhatsApp catalog", node=node_id))
    elif kind == "crm_move":
        _stage(props.get("stage"), node_id, issues, known)
    elif kind == "crm_update":
        fields = props.get("fields")
        if not isinstance(fields, dict) or not fields:
            issues.append(_issue("bad_fields", f"set at least one of: {', '.join(CRM_UPDATE_FIELDS)}", node=node_id))
        else:
            for key, value in fields.items():
                if key not in CRM_UPDATE_FIELDS:
                    issues.append(_issue("bad_field", f"'{key}' cannot be set by a flow ({', '.join(CRM_UPDATE_FIELDS)})", node=node_id))
                elif not isinstance(value, (str, int, float)) or isinstance(value, bool) or len(str(value)) > 1000:
                    issues.append(_issue("bad_field", f"'{key}': a text or number of at most 1000 characters", node=node_id))
    elif kind == "wait":
        unit = props.get("unit")
        amount = _int(props.get("amount"), 1, 100000)
        if unit not in UNITS or amount is None:
            issues.append(_issue("bad_wait", "wait needs an amount and a unit", node=node_id))
        elif amount * UNITS[unit] > MAX_WAIT_DAYS * 86400:
            issues.append(_issue("bad_wait", f"wait at most {MAX_WAIT_DAYS} days", node=node_id))
    elif kind == "wait_event":
        _on_value(props, node_id, issues, WAIT_ON, known)
        if _int(props.get("timeout_days"), 1, MAX_EVENT_TIMEOUT_DAYS) is None:
            issues.append(_issue("bad_timeout", f"timeout 1–{MAX_EVENT_TIMEOUT_DAYS} days", node=node_id))
    elif kind == "condition":
        check = props.get("check")
        if check not in CONDITION_CHECKS:
            issues.append(_issue("bad_check", "choose a condition", node=node_id))
        elif check == "has_tag" and not (isinstance(props.get("value"), str) and _TAG.match(props["value"])):
            issues.append(_issue("bad_tag", "tag must look like group:value", node=node_id))
        elif check == "intent_at_least" and _int(props.get("value"), 1, 500) is None:
            issues.append(_issue("bad_intent", "score must be 1–500", node=node_id))
    elif kind == "split":
        if _int(props.get("percent_a"), 1, 99) is None:
            issues.append(_issue("bad_split", "branch A share: 1–99 %", node=node_id))


def validate(graph: Any, *, emails: Iterable[str] | None = None, whatsapp: Iterable[str] | None = None,
             stages: Iterable[str] | None = None) -> list[dict]:
    """Every problem in ``graph``. ``level`` error blocks publishing; warning does not.

    ``emails`` / ``whatsapp`` / ``stages``: keys that may be used (published copy, catalog, the
    synced CRM stages as ``lead:<id>`` / ``deal:<id>``); None skips the check.
    """
    issues: list[dict] = []
    if not isinstance(graph, dict):
        return [_issue("bad_graph", "graph must be an object")]
    if graph.get("schema_version") != SCHEMA_VERSION:
        issues.append(_issue("bad_version", f"schema_version must be {SCHEMA_VERSION}"))
    nodes, edges = graph.get("nodes"), graph.get("edges", [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        return [*issues, _issue("bad_graph", "nodes and edges must be lists")]
    if len(nodes) > MAX_NODES or len(edges) > MAX_EDGES:
        return [*issues, _issue("too_big", f"at most {MAX_NODES} steps and {MAX_EDGES} links")]
    known: dict[str, set[str]] = {}
    if emails is not None:
        known["emails"] = set(emails)
    if whatsapp is not None:
        known["whatsapp"] = set(whatsapp)
    if stages is not None:
        known["stages"] = set(stages)

    types: dict[str, str] = {}
    for n in nodes:
        node_id = n.get("id") if isinstance(n, dict) else None
        if not isinstance(node_id, str) or not _ID.match(node_id):
            issues.append(_issue("bad_id", f"bad step id {node_id!r}"))
            continue
        if node_id in types:
            issues.append(_issue("duplicate_id", f"step id '{node_id}' is used twice", node=node_id))
            continue
        kind = n.get("type")
        if kind not in NODE_TYPES:
            issues.append(_issue("bad_type", f"unknown step type '{kind}'", node=node_id))
            continue
        types[node_id] = kind
        props = n.get("props") if isinstance(n.get("props"), dict) else {}
        _check_props(node_id, kind, props, issues, known)

    triggers = [i for i, k in types.items() if k == "trigger"]
    if len(triggers) != 1:
        issues.append(_issue("trigger_count", "a flow has exactly one trigger"))

    out: dict[str, list[str]] = {i: [] for i in types}
    seen: dict[tuple[str, str], str] = {}
    edge_ids: set[str] = set()
    for e in edges:
        if not isinstance(e, dict):
            issues.append(_issue("bad_edge", "bad link"))
            continue
        edge_id = str(e.get("id") or "")
        if not _ID.match(edge_id) or edge_id in edge_ids:
            issues.append(_issue("bad_edge", f"bad or repeated link id {edge_id!r}"))
            continue
        edge_ids.add(edge_id)
        source, target, handle = e.get("source"), e.get("target"), str(e.get("handle") or "next")
        if source not in types or target not in types:
            issues.append(_issue("dangling_edge", "a link points at a missing step", edge=edge_id))
            continue
        if source == target:
            issues.append(_issue("self_loop", "a step cannot link to itself", edge=edge_id))
            continue
        if types[target] == "trigger":
            issues.append(_issue("into_trigger", "nothing can link into the trigger", edge=edge_id))
            continue
        if handle not in NODE_TYPES[types[source]].handles:
            issues.append(_issue("bad_handle", f"'{handle}' is not an exit of this step", edge=edge_id))
            continue
        if (source, handle) in seen:
            issues.append(_issue("double_edge", "one exit can link to one step only", edge=edge_id))
            continue
        seen[(source, handle)] = target
        out[source].append(target)

    for node_id, kind in types.items():
        for handle in NODE_TYPES[kind].handles:
            if (node_id, handle) not in seen:
                level = "error" if kind in ("condition", "split", "wait_event", "trigger") else "warning"
                issues.append(_issue("open_exit", f"exit '{handle}' is not linked", node=node_id, level=level))

    if len(triggers) == 1:
        reached = _reach(triggers[0], out)
        for node_id in types:
            if node_id not in reached:
                issues.append(_issue("unreachable", "this step can never run", node=node_id))
        if not any(types[i] in ACTION_TYPES for i in reached):
            issues.append(_issue("no_action", "the flow does nothing yet", level="warning"))
    if _cyclic(out):
        issues.append(_issue("cycle", "the flow loops back on itself"))
    return issues


def errors(issues: Iterable[dict]) -> list[dict]:
    return [i for i in issues if i.get("level") == "error"]


def _reach(start: str, out: dict[str, list[str]]) -> set[str]:
    seen, stack = set(), [start]
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        stack.extend(out.get(node, []))
    return seen


def _cyclic(out: dict[str, list[str]]) -> bool:
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        state[node] = 1
        for nxt in out.get(node, []):
            if state.get(nxt) == 1 or (state.get(nxt) is None and visit(nxt)):
                return True
        state[node] = 2
        return False

    return any(state.get(n) is None and visit(n) for n in out)


# ---------------------------------------------------------------------------- runtime helpers


def matches(trigger: dict[str, Any], on: str, value: Any, tags: Iterable[str], *, is_lead: bool) -> bool:
    """Does an occurrence (``on``, ``value``) start this trigger for a contact with ``tags``?"""
    if trigger.get("on") != on:
        return False
    if on == "intent":
        threshold = _int(trigger.get("value"), 1, 500)
        if threshold is None or _int(value, 0, 100000) is None or int(value) < threshold:
            return False
    elif trigger.get("value") != value:
        return False
    return admits(trigger, tags, is_lead=is_lead)


def admits(trigger: dict[str, Any], tags: Iterable[str], *, is_lead: bool) -> bool:
    tagset = set(tags)
    if trigger.get("require_lead") and not is_lead:
        return False
    if not set(trigger.get("require_tags") or []) <= tagset:
        return False
    return not set(trigger.get("exclude_tags") or []) & tagset


def stop_reason(trigger: dict[str, Any], tags: Iterable[str], intent: int | None) -> str | None:
    hit = sorted(set(tags) & set(trigger.get("exit_tags") or []))
    if hit:
        return f"tag:{hit[0]}"
    goal = _int(trigger.get("exit_intent"), 1, 500)
    if goal is not None and intent is not None and intent >= goal:
        return "goal:intent"
    return None


def wait_delay(props: dict[str, Any]) -> timedelta:
    return timedelta(seconds=int(props.get("amount") or 0) * UNITS.get(str(props.get("unit")), 0))


def split_branch(email_key: str, node_id: str, percent_a: int) -> str:
    """Stable A/B bucket: the same contact always takes the same branch of the same split."""
    bucket = int(hashlib.sha256(f"{email_key}:{node_id}".encode()).hexdigest()[:8], 16) % 100
    return "a" if bucket < int(percent_a) else "b"


def check(props: dict[str, Any], tags: Iterable[str], intent: int | None, *, is_lead: bool) -> bool:
    kind = props.get("check")
    if kind == "has_tag":
        return props.get("value") in set(tags)
    if kind == "intent_at_least":
        return intent is not None and intent >= int(props.get("value") or 0)
    if kind == "is_lead":
        return is_lead
    return False


def variant_keys(props: dict[str, Any], tags: Iterable[str]) -> list[str]:
    base = str(props.get("template_key"))
    branch = props.get("branch")
    if not branch:
        return [base]
    prefix = f"{branch}:"
    values = [t[len(prefix):] for t in tags if t.startswith(prefix) and len(t) > len(prefix)]
    return [*(f"{base}_{v}" for v in values), base]


def flow_workflow_id(flow_id: str, email_key: str, ref: str | None = None) -> str:
    return f"crm-flow-{flow_id}-{email_key[:24]}" + (f"-{ref}" if ref else "")


def run_automation(flow_id: str) -> str:
    """``crm.marketing_runs.automation`` value of a flow's runs (NVARCHAR(40))."""
    return f"flow:{flow_id}"


def event_matches(props: dict[str, Any], on: str, value: Any) -> bool:
    """Does an occurrence answer a ``wait_event`` step?"""
    return props.get("on") == on and props.get("value") == value


# ---------------------------------------------------------------------------- simulation


def simulate(
    graph: Any,
    *,
    tags: Iterable[str] = (),
    intent: int = 0,
    is_lead: bool = True,
    events: Iterable[dict[str, Any]] = (),
    email_key: str = "simulation",
    max_steps: int = 200,
) -> dict[str, Any]:
    """Dry run: the steps a contact would take, with hours from the start. No side effects.

    ``events``: ``[{"on": "event"|"tag_added"|"signal", "value": ..., "after_hours": n}]`` that
    arrive during the run (answer ``wait_event`` steps). Waits ignore business hours here.
    """
    issues = validate(graph)
    if errors(issues):
        return {"ok": False, "issues": issues, "steps": [], "ended": "invalid"}
    g = read(graph)
    trigger = g.props(g.trigger)  # type: ignore[arg-type]
    tagset = set(tags)
    pending = sorted(
        (dict(e) for e in events if isinstance(e, dict)), key=lambda e: float(e.get("after_hours") or 0)
    )
    steps: list[dict[str, Any]] = []
    hours = 0.0
    if not admits(trigger, tagset, is_lead=is_lead):
        return {"ok": True, "issues": issues, "steps": [], "ended": "not_admitted"}
    node: str | None = g.trigger
    ended = "end"
    while node is not None and len(steps) < max_steps:
        kind = g.node(node)["type"]
        props = g.props(node)
        if kind in ACTION_TYPES:
            reason = stop_reason(trigger, tagset, intent)
            if reason:
                ended = f"stopped:{reason}"
                break
        step: dict[str, Any] = {"node": node, "type": kind, "at_hours": round(hours, 2)}
        handle = "next"
        if kind == "send_email":
            step["detail"] = variant_keys(props, tagset)[0]
        elif kind == "add_tag":
            tagset.add(str(props.get("tag")))
            step["detail"] = props.get("tag")
        elif kind == "rep_task":
            step["detail"] = props.get("signal") if is_lead else "skipped: not a lead"
        elif kind in ("comment", "whatsapp"):
            step["detail"] = (props.get("template") or "note") if is_lead else "skipped: not a lead"
        elif kind == "wait":
            hours += wait_delay(props).total_seconds() / 3600
            step["detail"] = f"{props.get('amount')} {props.get('unit')}"
        elif kind == "wait_event":
            limit = hours + int(props.get("timeout_days") or 0) * 24
            hit = next(
                (e for e in pending if hours <= float(e.get("after_hours") or 0) <= limit and event_matches(props, str(e.get("on")), e.get("value"))),
                None,
            )
            if hit is not None:
                hours = float(hit.get("after_hours") or 0)
                pending.remove(hit)
                if hit.get("on") == "tag_added":
                    tagset.add(str(hit.get("value")))
                handle = "event"
            else:
                hours = limit
                handle = "timeout"
            step["detail"] = handle
        elif kind == "condition":
            handle = "yes" if check(props, tagset, intent, is_lead=is_lead) else "no"
            step["detail"] = handle
        elif kind == "split":
            handle = split_branch(email_key, node, int(props.get("percent_a") or 50))
            step["detail"] = handle
        elif kind == "exit":
            steps.append(step)
            ended = "exit"
            break
        steps.append(step)
        node = g.next(node, handle)
    else:
        if node is not None:
            ended = "step_limit"
    return {"ok": True, "issues": issues, "steps": steps, "ended": ended, "hours": round(hours, 2)}


# ---------------------------------------------------------------------------- built-ins as graphs

_BUILTIN_TRIGGERS: dict[str, dict[str, Any]] = {
    Key.HOT: {"on": "event", "value": "lead_created", "require_tags": ["time:month"]},
    Key.WARM: {"on": "event", "value": "lead_created", "require_tags": ["time:3months"]},
    Key.EXPLORING: {"on": "event", "value": "lead_created", "require_tags": ["time:exploring"]},
    Key.COMMITTEE: {"on": "event", "value": "lead_created", "require_tags": ["committee:missing_dm"]},
    Key.DM_INVITE: {"on": "event", "value": "dm_invited"},
    Key.DM_BOOKED: {"on": "event", "value": "dm_meeting_booked"},
    Key.PRICING_RETURN: {
        "on": "event", "value": "pricing_visit", "require_tags": ["stage:lead"], "exclude_tags": sorted(LEAD_DONE),
    },
    Key.ONBOARDING: {"on": "event", "value": "deal_won"},
    Key.EXPANSION: {"on": "event", "value": "deal_won"},
    Key.KNOWN_VISITOR: {"on": "event", "value": "visitor_known"},
}


def _duration(delta: timedelta) -> dict[str, Any]:
    seconds = int(delta.total_seconds())
    if seconds % 86400 == 0:
        return {"amount": seconds // 86400, "unit": "days"}
    if seconds % 3600 == 0:
        return {"amount": seconds // 3600, "unit": "hours"}
    return {"amount": max(1, seconds // 60), "unit": "minutes"}


def builtin_graph(key: str) -> dict[str, Any]:
    """A built-in automation drawn with flow nodes (read-only view; cloning makes a custom flow)."""
    automation = AUTOMATIONS[key]
    trigger = {
        **_BUILTIN_TRIGGERS.get(automation.key, {"on": "event", "value": "lead_created"}),
        "require_lead": automation.lead_only,
        "exit_tags": sorted(automation.stop_tags),
        "exit_intent": automation.stop_intent,
        "reentry": "monthly" if automation.per_month else "once",
    }
    nodes: list[dict[str, Any]] = [{"id": "trigger", "type": "trigger", "props": trigger, "position": {"x": 0, "y": 0}}]
    edges: list[dict[str, Any]] = []
    previous, last_offset, y = "trigger", timedelta(0), 0

    def add(node_id: str, kind: str, props: dict[str, Any]) -> None:
        nonlocal previous, y
        y += 140
        nodes.append({"id": node_id, "type": kind, "props": props, "position": {"x": 0, "y": y}})
        edges.append({"id": f"e-{previous}-{node_id}", "source": previous, "target": node_id, "handle": "next"})
        previous = node_id

    for row in automation.rows:
        gap = row.offset - last_offset
        if gap > timedelta(0):
            add(f"wait-{row.key}", "wait", {**_duration(gap), "business_hours": True})
        last_offset = row.offset
        if row.action == Action.EMAIL:
            add(row.key, "send_email", {"template_key": row.message, "branch": row.branch, "capped": row.capped})
        else:
            add(row.key, "rep_task", {"signal": row.message})
    add("end", "exit", {"then": automation.then} if automation.then else {})
    return {"schema_version": SCHEMA_VERSION, "nodes": nodes, "edges": edges}


def builtins() -> list[dict[str, Any]]:
    return [
        {"key": a.key, "title": a.title, "then": a.then, "graph": builtin_graph(a.key)} for a in AUTOMATIONS.values()
    ]


def blank_graph() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "nodes": [
            {
                "id": "trigger",
                "type": "trigger",
                "props": {"on": "event", "value": "lead_created", "exit_tags": list(DEFAULT_EXIT_TAGS), "reentry": "once"},
                "position": {"x": 0, "y": 0},
            },
            {"id": "end", "type": "exit", "props": {}, "position": {"x": 0, "y": 200}},
        ],
        "edges": [{"id": "e-trigger-end", "source": "trigger", "target": "end", "handle": "next"}],
    }


def catalog(rep_tasks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """What the builder palette and pickers offer (keys the server accepts).

    ``rep_tasks``: ``[{key, title}]`` from sales (registered at the composition root); default:
    the keys, titled with themselves."""
    return {
        "node_types": [
            {"type": t.type, "group": t.group, "handles": list(t.handles), "label": {"ar": t.label_ar, "en": t.label_en}}
            for t in NODE_TYPES.values()
        ],
        "trigger_on": list(TRIGGER_ON),
        "stage_format": "lead:<status id> | deal:<stage id> (see the CRM stage map)",
        "crm_update_fields": list(CRM_UPDATE_FIELDS),
        "wait_on": list(WAIT_ON),
        "events": list(EVENTS),
        "signals": list(SIGNALS),
        "rep_tasks": rep_tasks if rep_tasks is not None else [{"key": k, "title": k} for k in sorted(SALES_SIGNAL_KEYS)],
        "condition_checks": list(CONDITION_CHECKS),
        "units": list(UNITS),
        "reserved_tag_prefixes": list(RESERVED_TAG_PREFIXES),
        "limits": {"nodes": MAX_NODES, "edges": MAX_EDGES, "wait_days": MAX_WAIT_DAYS, "event_timeout_days": MAX_EVENT_TIMEOUT_DAYS},
    }


__all__ = [
    "ACTION_TYPES",
    "CRM_UPDATE_FIELDS",
    "STAGE",
    "DEFAULT_DAILY_CAP",
    "FLOW_ID",
    "NODE_TYPES",
    "SCHEMA_VERSION",
    "STATUSES",
    "FlowGraphError",
    "Graph",
    "admits",
    "blank_graph",
    "builtin_graph",
    "builtins",
    "catalog",
    "check",
    "email_keys",
    "errors",
    "event_matches",
    "flow_workflow_id",
    "matches",
    "read",
    "run_automation",
    "simulate",
    "split_branch",
    "stop_reason",
    "trigger_props",
    "validate",
    "variant_keys",
    "wait_delay",
]
