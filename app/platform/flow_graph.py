"""Step graphs drawn in the dashboard's visual builder: reading, structural checks, small helpers.

Shared by marketing flows (``marketing/domain/flows.py``) and the sales journeys
(``sales/domain/journey_flows.py``). Each of them owns its step types and what their settings mean;
this module only knows nodes, links and exits:

    {"schema_version": 1,
     "nodes": [{"id": "n1", "type": "trigger", "props": {...}, "position": {"x": 0, "y": 0}}, ...],
     "edges": [{"id": "e1", "source": "n1", "target": "n2", "handle": "next"}, ...]}

Pure and deterministic: safe to import from workflow code.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from app.core.booking_links import BLOCKED_MESSAGE, contains_booking_link

SCHEMA_VERSION = 1
MAX_NODES = 80
MAX_EDGES = 200
MAX_WAIT_DAYS = 180
UNITS = {"minutes": 60, "hours": 3600, "days": 86400}
_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


@dataclass(frozen=True)
class NodeType:
    type: str
    group: str  # trigger | action | control | logic
    handles: tuple[str, ...]
    label_ar: str
    label_en: str


class FlowGraphError(ValueError):
    """The graph cannot be read at all (not a dict, no node list)."""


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
    """Index a graph that already passed its checks (or the engine's pinned copy)."""
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        raise FlowGraphError("graph must be an object with a node list")
    nodes = {str(n["id"]): n for n in graph["nodes"] if isinstance(n, dict) and n.get("id") is not None}
    edges: dict[tuple[str, str], str] = {}
    for e in graph.get("edges") or []:
        if isinstance(e, dict) and e.get("source") in nodes and e.get("target") in nodes:
            edges.setdefault((str(e["source"]), str(e.get("handle") or "next")), str(e["target"]))
    trigger = next((i for i, n in nodes.items() if n.get("type") == "trigger"), None)
    return Graph(nodes, edges, trigger)


def issue(code: str, message: str, *, node: str | None = None, edge: str | None = None, level: str = "error") -> dict:
    out: dict[str, Any] = {"level": level, "code": code, "message": message}
    if node is not None:
        out["node"] = node
    if edge is not None:
        out["edge"] = edge
    return out


def as_int(value: Any, lo: int, hi: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if lo <= number <= hi and float(value) == number else None


def check_wait(props: dict[str, Any], node: str, issues: list[dict]) -> None:
    unit = props.get("unit")
    amount = as_int(props.get("amount"), 1, 100000)
    if unit not in UNITS or amount is None:
        issues.append(issue("bad_wait", "wait needs an amount and a unit", node=node))
    elif amount * UNITS[unit] > MAX_WAIT_DAYS * 86400:
        issues.append(issue("bad_wait", f"wait at most {MAX_WAIT_DAYS} days", node=node))


def validate(
    graph: Any,
    node_types: Mapping[str, NodeType],
    check_props: Callable[[str, str, dict[str, Any], list[dict]], None],
    *,
    must_link: Callable[[str, str, dict[str, Any]], bool],
) -> list[dict]:
    """Every problem in ``graph``. ``level`` error blocks publishing; warning does not.

    ``check_props(node id, type, props, issues)`` checks one step's settings; ``must_link(type, exit,
    props)`` says which unlinked exits are errors (the others only warn: the run ends there).
    """
    issues: list[dict] = []
    if not isinstance(graph, dict):
        return [issue("bad_graph", "graph must be an object")]
    if graph.get("schema_version") != SCHEMA_VERSION:
        issues.append(issue("bad_version", f"schema_version must be {SCHEMA_VERSION}"))
    nodes, edges = graph.get("nodes"), graph.get("edges", [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        return [*issues, issue("bad_graph", "nodes and edges must be lists")]
    if len(nodes) > MAX_NODES or len(edges) > MAX_EDGES:
        return [*issues, issue("too_big", f"at most {MAX_NODES} steps and {MAX_EDGES} links")]
    for n in nodes:
        if isinstance(n, dict) and contains_booking_link(n.get("props")):
            issues.append(issue("booking_link", BLOCKED_MESSAGE, node=str(n.get("id"))))

    types: dict[str, str] = {}
    settings: dict[str, dict[str, Any]] = {}
    for n in nodes:
        node_id = n.get("id") if isinstance(n, dict) else None
        if not isinstance(node_id, str) or not _ID.match(node_id):
            issues.append(issue("bad_id", f"bad step id {node_id!r}"))
            continue
        if node_id in types:
            issues.append(issue("duplicate_id", f"step id '{node_id}' is used twice", node=node_id))
            continue
        kind = n.get("type")
        if kind not in node_types:
            issues.append(issue("bad_type", f"unknown step type '{kind}'", node=node_id))
            continue
        types[node_id] = kind
        settings[node_id] = n.get("props") if isinstance(n.get("props"), dict) else {}
        check_props(node_id, kind, settings[node_id], issues)

    triggers = [i for i, k in types.items() if k == "trigger"]
    if len(triggers) != 1:
        issues.append(issue("trigger_count", "a flow has exactly one trigger"))

    out: dict[str, list[str]] = {i: [] for i in types}
    seen: dict[tuple[str, str], str] = {}
    edge_ids: set[str] = set()
    for e in edges:
        if not isinstance(e, dict):
            issues.append(issue("bad_edge", "bad link"))
            continue
        edge_id = str(e.get("id") or "")
        if not _ID.match(edge_id) or edge_id in edge_ids:
            issues.append(issue("bad_edge", f"bad or repeated link id {edge_id!r}"))
            continue
        edge_ids.add(edge_id)
        source, target, handle = e.get("source"), e.get("target"), str(e.get("handle") or "next")
        if source not in types or target not in types:
            issues.append(issue("dangling_edge", "a link points at a missing step", edge=edge_id))
            continue
        if source == target:
            issues.append(issue("self_loop", "a step cannot link to itself", edge=edge_id))
            continue
        if types[target] == "trigger":
            issues.append(issue("into_trigger", "nothing can link into the trigger", edge=edge_id))
            continue
        if handle not in node_types[types[source]].handles:
            issues.append(issue("bad_handle", f"'{handle}' is not an exit of this step", edge=edge_id))
            continue
        if (source, handle) in seen:
            issues.append(issue("double_edge", "one exit can link to one step only", edge=edge_id))
            continue
        seen[(source, handle)] = target
        out[source].append(target)

    for node_id, kind in types.items():
        for handle in node_types[kind].handles:
            if (node_id, handle) not in seen:
                level = "error" if must_link(kind, handle, settings[node_id]) else "warning"
                issues.append(issue("open_exit", f"exit '{handle}' is not linked", node=node_id, level=level))

    if len(triggers) == 1:
        reached = _reach(triggers[0], out)
        for node_id in types:
            if node_id not in reached:
                issues.append(issue("unreachable", "this step can never run", node=node_id))
        if not any(node_types[types[i]].group == "action" for i in reached):
            issues.append(issue("no_action", "the flow does nothing yet", level="warning"))
    if _cyclic(out):
        issues.append(issue("cycle", "the flow loops back on itself"))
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


def wait_delay(props: dict[str, Any]) -> timedelta:
    return timedelta(seconds=int(props.get("amount") or 0) * UNITS.get(str(props.get("unit")), 0))


def duration_props(delta: timedelta) -> dict[str, Any]:
    """The largest whole unit that says ``delta`` (``{"amount": 2, "unit": "days"}``)."""
    seconds = int(delta.total_seconds())
    if seconds % 86400 == 0:
        return {"amount": seconds // 86400, "unit": "days"}
    if seconds % 3600 == 0:
        return {"amount": seconds // 3600, "unit": "hours"}
    return {"amount": max(1, seconds // 60), "unit": "minutes"}


def split_branch(subject: str, node_id: str, percent_a: int) -> str:
    """Stable A/B bucket: the same contact always takes the same branch of the same split."""
    bucket = int(hashlib.sha256(f"{subject}:{node_id}".encode()).hexdigest()[:8], 16) % 100
    return "a" if bucket < int(percent_a) else "b"
