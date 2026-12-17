"""状态机参数、引用和图结构校验。"""

from dataclasses import dataclass
import math
from typing import Iterable

from .models import StateMachine
from .registry import NODE_DEFINITIONS


@dataclass(frozen=True)
class Diagnostic:
    severity: str
    message: str
    node_id: str | None = None

    def __str__(self):
        location = f" [{self.node_id}]" if self.node_id else ""
        return f"{'错误' if self.severity == 'error' else '提示'}{location}  {self.message}"


def check_value(value, rule, path, references):
    kind = rule.get("type")
    correct = {
        "string": isinstance(value, str) and bool(value.strip()),
        "integer": type(value) is int,
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
        "boolean": type(value) is bool,
    }
    if kind and not correct[kind]:
        yield f"{path} 类型不对，应为 {kind}"
        return
    if "enum" in rule and value not in rule["enum"]:
        yield f"{path} 必须是 {', '.join(rule['enum'])} 之一"
    names = references.get(rule.get("x-testbox-reference"))
    if names is not None and value not in names:
        yield f"{path} 引用不存在或未启用的项目 {value!r}"
    if kind == "integer" and not rule["minimum"] <= value <= rule["maximum"]:
        yield f"{path} 必须在 {rule['minimum']} 到 {rule['maximum']} 之间"
    if kind == "object":
        props = rule["properties"]
        for key in rule["required"]:
            if key not in value:
                yield f"{path} 缺少 {key}"
        for key, item in value.items():
            if key not in props:
                yield f"{path} 有未知字段 {key}"
            else:
                yield from check_value(item, props[key], f"{path}.{key}", references)
        if "metric" in props and "value" in value:
            metric, op, name, expected = (value.get(k) for k in ("metric", "op", "name", "value"))
            if metric in ("visible_count", "no_target_ms", "variable") and not (isinstance(name, str) and name.strip()):
                yield f"{path} 的 {metric} 条件需要 name"
            if metric in ("visible_count", "no_target_ms") and isinstance(name, str) and references.get("category") is not None and name not in references["category"]:
                yield f"{path} 引用不存在的类别 {name!r}"
            if metric in ("map_elapsed_ms", "no_target_ms", "visible_count", "empty_patrol_rounds"):
                if type(expected) not in (int, float) or not 0 <= expected <= 10**12:
                    yield f"{path}.value 应为非负数字"
            elif metric == "target_locked" and (type(expected) is not bool or op not in ("eq", "ne")):
                yield f"{path} 的 target_locked 需要布尔值及 eq 或 ne"
            elif metric == "map" and (not isinstance(expected, str) or op not in ("eq", "ne")):
                yield f"{path} 的 map 需要类别 ID 及 eq 或 ne"
            elif metric == "map" and references.get("category") is not None and expected not in references["category"]:
                yield f"{path} 引用不存在的地图 {expected!r}"
    elif kind == "array":
        if len(value) < rule.get("minItems", 0):
            yield f"{path} 不能为空"
        if rule.get("uniqueItems") and all(isinstance(item, str) for item in value) and len(set(value)) != len(value):
            yield f"{path} 不能有重复项"
        for i, item in enumerate(value):
            yield from check_value(item, rule["items"], f"{path}[{i}]", references)
    elif not kind:
        stack = [value]
        while stack:
            item = stack.pop()
            if isinstance(item, float) and not math.isfinite(item):
                yield f"{path} 包含非有限数字"
            elif isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)


def validate_machine(
    machine: StateMachine, *, categories: Iterable[str] | None = None,
    skills: Iterable[str] | None = None, skill_groups: Iterable[str] | None = None,
    machines: Iterable[str] | None = None, actions: Iterable[str] | None = None,
) -> list[Diagnostic]:
    result = []
    nodes = {node.id: node for node in machine.nodes}
    edges = {}
    outgoing = {node_id: [] for node_id in nodes}
    refs = {key: set(values) for key, values in (
        ("category", categories), ("skill", skills), ("group", skill_groups), ("machine", machines),
    ) if values is not None}
    starts = [node.id for node in machine.nodes if node.type == "start"]
    if starts != [machine.entry]:
        result.append(Diagnostic("error", "必须有且仅有一个开始节点，且入口指向该节点"))
    if len(nodes) != len(machine.nodes):
        result.append(Diagnostic("error", "节点 ID 重复"))
    action_set = None if actions is None else set(actions) | {"auto"}

    for node in machine.nodes:
        info = NODE_DEFINITIONS.get(node.type)
        if info is None:
            result.append(Diagnostic("error", f"未知节点类型 {node.type!r}", node.id))
            continue
        result.extend(Diagnostic("error", message, node.id) for message in check_value(node.params, info.params_schema(), "参数", refs))
        if node.type == "key_action" and action_set is not None:
            action = node.params.get("action")
            if isinstance(action, str) and action not in action_set:
                result.append(Diagnostic("error", f"未配置动作 {action!r}", node.id))
        if node.type == "mouse_action":
            keys = node.params.keys()
            if ("target" in keys and keys & {"x", "y"}) or ("target" not in keys and not {"x", "y"} <= keys):
                result.append(Diagnostic("error", "鼠标动作需要一个目标变量，或者同时填写截图坐标 x、y", node.id))
        if node.type == "call_machine" and node.params.get("machine") == machine.id:
            result.append(Diagnostic("error", "子状态机不能调用自身", node.id))

    for edge in machine.edges:
        if edge.source not in nodes or edge.target not in nodes:
            result.append(Diagnostic("error", f"连线引用不存在的节点 {edge.source!r} → {edge.target!r}", edge.source))
            continue
        info = NODE_DEFINITIONS.get(nodes[edge.source].type)
        if info is not None and edge.port not in info.ports(nodes[edge.source].params):
            result.append(Diagnostic("error", f"不存在输出端口 {edge.port!r}", edge.source))
            continue
        key = edge.source, edge.port
        if key in edges:
            result.append(Diagnostic("error", f"端口 {edge.port!r} 只能接一条连线", edge.source))
            continue
        edges[key] = edge.target
        outgoing[edge.source].append(edge.target)

    reached = set()
    pending = [machine.entry] if machine.entry in nodes else []
    while pending:
        current = pending.pop()
        if current not in reached:
            reached.add(current)
            pending.extend(outgoing[current])
    for node_id, node in nodes.items():
        if node_id not in reached:
            result.append(Diagnostic("warning", "从入口不可达", node_id))
        info = NODE_DEFINITIONS.get(node.type)
        if info:
            for port in info.ports(node.params):
                if port == "interrupted" and "interrupt" not in node.params:
                    continue
                if (node_id, port) not in edges:
                    severity = "error" if port == "next" or node.type == "condition" else "warning"
                    result.append(Diagnostic(severity, f"端口 {port!r} 未连接，触发时会停止", node_id))
    active, done = set(), set()

    def visit(node_id):
        if node_id in active:
            return node_id
        info = NODE_DEFINITIONS.get(nodes[node_id].type)
        if node_id in done or info is None or info.waits:
            return None
        active.add(node_id)
        loop = next((loop for dst in outgoing[node_id] if (loop := visit(dst)) is not None), None)
        active.remove(node_id)
        done.add(node_id)
        return loop

    for node_id in nodes:
        if (loop := visit(node_id)) is not None:
            result.append(Diagnostic("error", "存在不等待新帧或时间的循环", loop))
            break
    return result
