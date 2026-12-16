"""Small edits to a journey's graph: change one step, add, remove or relink it.

For callers that should not resend a whole graph to move one wait (the MCP tools). The result is an
ordinary graph: ``journey_flows.validate`` still decides whether it may go live.

    {"op": "set", "node": "a1-wait", "props": {"amount": 6}}            merge settings; null removes one
    {"op": "insert_after", "node": "a1", "step": {"type": "wait", "props": {...}}, "handle": "next"}
    {"op": "remove", "node": "a2", "keep": "next"}                      steps before it join the one after it
    {"op": "link", "node": "moved", "handle": "yes", "to": "r04"}       "to": null unlinks the exit
"""

from __future__ import annotations

import copy
from typing import Any

from app.modules.sales.domain.journey_flows import NODE_TYPES
from app.platform import flow_graph

MAX_OPS = 40
ROW = 140  # vertical distance between steps in the builder
OPS = {
    "set": "node, props: change some settings of a step (null removes a setting)",
    "insert_after": "node, step {type, props, id?}, handle (default next): put a step on that exit. Every exit of "
                    "the new step continues to the step that came next; use link to send one elsewhere",
    "remove": "node, keep (default its first exit): take a step out; the steps before it continue to where `keep` led",
    "link": "node, handle (default next), to: send an exit to another step (null unlinks it)",
}


class JourneyEditError(ValueError):
    def __init__(self, index: int, message: str) -> None:
        super().__init__(f"op {index + 1}: {message}")
        self.index = index

    def as_issue(self) -> dict[str, Any]:
        return {"path": f"/ops/{self.index}", "message": str(self), "level": "error"}


class _Edit:
    def __init__(self, graph: dict[str, Any]) -> None:
        self.graph = copy.deepcopy(graph)

    def node(self, node_id: Any) -> dict[str, Any]:
        found = next((n for n in self.graph["nodes"] if n.get("id") == node_id), None)
        if found is None:
            raise ValueError(f"there is no step '{node_id}'")
        return found

    def handle(self, node: dict[str, Any], handle: Any) -> str:
        handles = NODE_TYPES[node["type"]].handles
        if handle not in handles:
            raise ValueError(f"'{node['id']}' has no exit '{handle}' (exits: {', '.join(handles) or 'none'})")
        return str(handle)

    def target(self, source: str, handle: str) -> str | None:
        return next((e["target"] for e in self.graph["edges"]
                     if e["source"] == source and (e.get("handle") or "next") == handle), None)

    def link(self, source: str, handle: str, target: str | None) -> None:
        edges = [e for e in self.graph["edges"] if not (e["source"] == source and (e.get("handle") or "next") == handle)]
        if target is not None:
            used = {e.get("id") for e in edges}
            number = next(n for n in range(1, len(edges) + 2) if f"e{n}" not in used)
            edges.append({"id": f"e{number}", "source": source, "target": target, "handle": handle})
        self.graph["edges"] = edges

    # ------------------------------------------------------------------ operations

    def set(self, op: dict[str, Any]) -> None:
        node, props = self.node(op.get("node")), op.get("props")
        if not isinstance(props, dict) or not props:
            raise ValueError("props must name at least one setting")
        merged = {**(node.get("props") or {}), **props}
        node["props"] = {key: value for key, value in merged.items() if value is not None}

    def insert_after(self, op: dict[str, Any]) -> None:
        before, step = self.node(op.get("node")), op.get("step")
        if not isinstance(step, dict) or step.get("type") not in NODE_TYPES or step["type"] == "trigger":
            raise ValueError(f"step.type must be one of: {', '.join(k for k in NODE_TYPES if k != 'trigger')}")
        handle = self.handle(before, op.get("handle") or "next")
        props = step.get("props") or {}
        if not isinstance(props, dict):
            raise ValueError("step.props must be an object")
        ids = {n.get("id") for n in self.graph["nodes"]}
        node_id = step.get("id") or next(f"step-{n}" for n in range(1, len(ids) + 2) if f"step-{n}" not in ids)
        if node_id in ids:
            raise ValueError(f"step id '{node_id}' is already used")
        after = self.target(before["id"], handle)
        at = before.get("position") or {}
        x, y = at.get("x", 0), at.get("y", 0)
        for other in self.graph["nodes"]:  # make room below
            if (other.get("position") or {}).get("y", 0) > y:
                other["position"] = {**other["position"], "y": other["position"]["y"] + ROW}
        self.graph["nodes"].append({"id": node_id, "type": step["type"], "props": dict(props),
                                    "position": {"x": x, "y": y + ROW}})
        self.link(before["id"], handle, node_id)
        if after is not None:
            for exit_ in NODE_TYPES[step["type"]].handles:
                self.link(node_id, exit_, after)

    def remove(self, op: dict[str, Any]) -> None:
        node = self.node(op.get("node"))
        if node["type"] == "trigger":
            raise ValueError("the start cannot be removed")
        handles = NODE_TYPES[node["type"]].handles
        after = self.target(node["id"], self.handle(node, op.get("keep") or handles[0])) if handles else None
        incoming = [(e["source"], e.get("handle") or "next") for e in self.graph["edges"] if e["target"] == node["id"]]
        self.graph["edges"] = [e for e in self.graph["edges"] if node["id"] not in (e["source"], e["target"])]
        self.graph["nodes"] = [n for n in self.graph["nodes"] if n is not node]
        for source, handle in incoming:
            self.link(source, handle, after)

    def relink(self, op: dict[str, Any]) -> None:
        node = self.node(op.get("node"))
        if "to" not in op:
            raise ValueError("`to` names the next step (null unlinks the exit)")
        target = self.node(op["to"])["id"] if op["to"] is not None else None
        self.link(node["id"], self.handle(node, op.get("handle") or "next"), target)


_FIELDS = {"set": {"node", "props"}, "insert_after": {"node", "step", "handle"}, "remove": {"node", "keep"},
           "link": {"node", "handle", "to"}}


def apply_ops(graph: dict[str, Any], ops: list[dict[str, Any]]) -> dict[str, Any]:
    """``graph`` after every op, in order; the given graph is not changed. Raises ``JourneyEditError``."""
    edit = _Edit(graph)
    run = {"set": edit.set, "insert_after": edit.insert_after, "remove": edit.remove, "link": edit.relink}
    for index, op in enumerate(ops):
        name = op.get("op") if isinstance(op, dict) else None
        if name not in run:
            raise JourneyEditError(index, f"op must be one of: {', '.join(OPS)}")
        unknown = set(op) - _FIELDS[name] - {"op"}
        if unknown:
            raise JourneyEditError(index, f"unknown field for {name}: {', '.join(sorted(unknown))}")
        try:
            run[name](op)
        except ValueError as exc:
            raise JourneyEditError(index, str(exc)) from None
        except (AttributeError, KeyError, TypeError):  # a saved draft may be broken; only publishing checks it
            raise JourneyEditError(index, "the draft is damaged here: restore a version or send a whole graph") from None
    return edit.graph


def outline(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Each step with its settings and where its exits lead, top to bottom: shorter than nodes + edges."""
    known = [n for n in graph.get("nodes") or [] if isinstance(n, dict) and isinstance(n.get("id"), str)]
    nodes = sorted(known, key=lambda n: ((n.get("position") or {}).get("y", 0),
                                                            (n.get("position") or {}).get("x", 0)))
    g = flow_graph.read(graph)
    return [{"id": n["id"], "type": n.get("type"), "props": g.props(n["id"]),
             "next": {h: g.next(n["id"], h) for h in NODE_TYPES[n["type"]].handles} if n.get("type") in NODE_TYPES else {}}
            for n in nodes]


__all__ = ["MAX_OPS", "OPS", "JourneyEditError", "apply_ops", "outline"]
