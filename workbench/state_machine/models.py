"""Strict, dependency-free data model for imported and edited state machines."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any

FORMAT = "testbox-fsm"
VERSION = 1
MACHINE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\Z")
WINDOWS_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])\Z", re.IGNORECASE)


class StateMachineError(ValueError):
    """Invalid or unsupported state-machine document."""


def check_machine_id(value: str) -> None:
    if not isinstance(value, str) or not MACHINE_ID.fullmatch(value) or WINDOWS_RESERVED.fullmatch(value):
        raise StateMachineError("状态机 ID 必须是 1–64 位字母、数字、下划线或连字符，以字母或数字开头，且不能使用 Windows 保留名称")


def strict_json(text: str) -> Any:
    def reject_constant(value):
        raise ValueError(f"不支持的数字 {value}")

    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"重复字段 {key!r}")
            obj[key] = value
        return obj

    try:
        return json.loads(text, parse_constant=reject_constant, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise StateMachineError(f"JSON 格式错误。{exc}") from exc


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise StateMachineError(f"{label} must be a JSON object")
    return value


def _keys(value: dict[str, Any], required: set[str], optional: set[str], label: str) -> None:
    missing = required - value.keys()
    unknown = value.keys() - required - optional
    if missing:
        raise StateMachineError(f"{label} is missing fields: {', '.join(sorted(missing))}")
    if unknown:
        raise StateMachineError(f"{label} has unknown fields: {', '.join(sorted(unknown))}")


@dataclass(frozen=True)
class Node:
    id: str
    type: str
    name: str
    params: dict[str, Any] = field(default_factory=dict)
    position: tuple[float, float] | None = None

    @classmethod
    def from_dict(cls, raw: Any, index: int) -> "Node":
        data = _object(raw, f"nodes[{index}]")
        _keys(data, {"id", "type"}, {"name", "params", "position"}, f"nodes[{index}]")
        node_id, node_type = data["id"], data["type"]
        if not isinstance(node_id, str) or not node_id.strip():
            raise StateMachineError(f"nodes[{index}].id must be a non-empty string")
        if not isinstance(node_type, str) or not node_type.strip():
            raise StateMachineError(f"nodes[{index}].type must be a non-empty string")
        name = data.get("name", node_type)
        params = data.get("params", {})
        if not isinstance(name, str) or not name.strip():
            raise StateMachineError(f"node {node_id}.name must be a non-empty string")
        if not isinstance(params, dict):
            raise StateMachineError(f"node {node_id}.params must be an object")
        position = data.get("position")
        if position is not None:
            if (not isinstance(position, list) or len(position) != 2 or
                    any(type(v) not in (int, float) or not -1_000_000 <= v <= 1_000_000 for v in position)):
                raise StateMachineError(f"node {node_id}.position must be two finite numbers")
            position = (float(position[0]), float(position[1]))
        return cls(node_id, node_type, name.strip(), dict(params), position)

    def to_dict(self) -> dict[str, Any]:
        result = {"id": self.id, "type": self.type, "name": self.name, "params": self.params}
        if self.position is not None:
            result["position"] = list(self.position)
        return result


@dataclass(frozen=True)
class Edge:
    source: str
    port: str
    target: str
    input: str | None = None

    @classmethod
    def from_dict(cls, raw: Any, index: int) -> "Edge":
        data = _object(raw, f"edges[{index}]")
        _keys(data, {"from", "port", "to"}, {"input"}, f"edges[{index}]")
        if any(not isinstance(data[k], str) or not data[k].strip() for k in ("from", "port", "to")):
            raise StateMachineError(f"edges[{index}] from, port and to must be non-empty strings")
        input_name = data.get("input")
        if input_name is not None and (not isinstance(input_name, str) or not input_name.strip()):
            raise StateMachineError(f"edges[{index}].input must be a non-empty string")
        if input_name not in (None, "in"):
            raise StateMachineError(f"edges[{index}].input 仅支持 in")
        return cls(data["from"], data["port"], data["to"], input_name)

    def to_dict(self) -> dict[str, Any]:
        result = {"from": self.source, "port": self.port, "to": self.target}
        if self.input is not None:
            result["input"] = self.input
        return result


@dataclass(frozen=True)
class StateMachine:
    id: str
    name: str
    entry: str
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Any) -> "StateMachine":
        data = _object(raw, "document")
        _keys(data, {"format", "version", "id", "name", "entry", "nodes", "edges"}, {"metadata"}, "document")
        if data["format"] != FORMAT:
            raise StateMachineError(f"unsupported format {data['format']!r}")
        if type(data["version"]) is not int or data["version"] != VERSION:
            raise StateMachineError(f"unsupported state-machine version {data['version']!r}")
        for key in ("id", "name", "entry"):
            if not isinstance(data[key], str) or not data[key].strip():
                raise StateMachineError(f"{key} must be a non-empty string")
        if not isinstance(data["nodes"], list) or not isinstance(data["edges"], list):
            raise StateMachineError("nodes and edges must be arrays")
        check_machine_id(data["id"])
        if len(data["nodes"]) > 500 or len(data["edges"]) > 3000:
            raise StateMachineError("状态机最多支持 500 个节点和 3000 条连线")
        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            raise StateMachineError("metadata must be an object")
        machine = cls(
            data["id"].strip(), data["name"].strip(), data["entry"].strip(),
            tuple(Node.from_dict(item, i) for i, item in enumerate(data["nodes"])),
            tuple(Edge.from_dict(item, i) for i, item in enumerate(data["edges"])),
            dict(metadata),
        )
        machine.validate_unique_ids()
        return machine

    @classmethod
    def from_json(cls, text: str) -> "StateMachine":
        return cls.from_dict(strict_json(text))

    def validate_unique_ids(self) -> None:
        ids = [node.id for node in self.nodes]
        if len(ids) != len(set(ids)):
            raise StateMachineError("node IDs must be unique")
        if not any(node.id == self.entry for node in self.nodes):
            raise StateMachineError(f"entry node {self.entry!r} does not exist")

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": FORMAT, "version": VERSION, "id": self.id, "name": self.name,
            "entry": self.entry, "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges], "metadata": self.metadata,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, allow_nan=False) + "\n"
