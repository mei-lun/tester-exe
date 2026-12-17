"""节点目录及参数约束。编辑器、文件校验和 AI 说明共用。"""

from dataclasses import dataclass, field
from typing import Any


def string(**kwargs):
    return {"type": "string", "minLength": 1, **kwargs}


def integer(default, minimum=0, maximum=3_600_000):
    return {"type": "integer", "minimum": minimum, "maximum": maximum, "default": default}


def choice(default, *values):
    return {"type": "string", "enum": list(values), "default": default}


def flag(default=True):
    return {"type": "boolean", "default": default}


def ref(kind):
    return string(**{"x-testbox-reference": kind})


def obj(properties, required=()):
    return {"type": "object", "properties": properties, "additionalProperties": False, "required": list(required)}


# 条件只使用声明式比较。value 始终是 JSON 数据。
COMPARISON = obj(
    {"metric": choice("map_elapsed_ms", "map_elapsed_ms", "visible_count", "no_target_ms",
                      "empty_patrol_rounds", "map", "variable", "target_locked"),
     "name": string(), "op": choice("ge", "eq", "ne", "ge", "gt", "le", "lt"), "value": {}},
    ("metric", "op", "value"),
)
EXPRESSION = obj({"mode": choice("any", "all", "any"),
                  "rules": {"type": "array", "minItems": 1, "items": COMPARISON}}, ("mode", "rules"))


@dataclass(frozen=True)
class NodeDefinition:
    type: str
    label: str
    outputs: tuple[str, ...]
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    waits: bool = False

    def params_schema(self):
        return obj(self.fields, self.required)

    def ports(self, params):
        if self.type == "detect_map" and isinstance(params.get("categories"), list):
            return self.outputs + tuple(f"map:{cat}" for cat in params["categories"] if isinstance(cat, str))
        return self.outputs


TARGET = {"target": string(default="locked_target")}
PATROL = {"category": ref("category"), "leg_ms": integer(5000, 100, 120_000), "exit": EXPRESSION,
          "direction": choice("right", "left", "right")}
NODE_DEFINITIONS = {
    d.type: d for d in (
        NodeDefinition("start", "开始", ("next",)),
        NodeDefinition("end", "结束", (), {"reason": string()}),
        NodeDefinition("find_object", "获取对象", ("found", "not_found"),
                       {"category": ref("category"), "output": string(default="target")}, ("category",), True),
        NodeDefinition("find_nearest", "寻找最近对象", ("found", "not_found"),
                       {"reference": ref("category"), "category": ref("category"), "output": string(default="target")},
                       ("reference", "category"), True),
        NodeDefinition("lock_target", "锁定目标", ("locked", "not_found"),
                       {"target": string(default="target"), "lost_frames": integer(3, 1, 60)}),
        NodeDefinition("target_exists", "目标状态", ("exists", "lost"), TARGET, waits=True),
        NodeDefinition("count_objects", "对象数量", ("next",),
                       {"category": ref("category"), "output": string(default="count")}, ("category",), True),
        NodeDefinition("move_to", "直线移动到目标", ("arrived", "lost", "timeout", "interrupted"),
                       {**TARGET, "reference": ref("category"), "horizontal_range": integer(80),
                        "vertical_range": integer(40), "allow_jump": flag(), "allow_drop": flag(),
                        "jump_interval_ms": integer(800, 50), "timeout_ms": integer(30_000, 100), "interrupt": EXPRESSION},
                       ("reference",), True),
        NodeDefinition("move_direction", "方向移动", ("completed", "found", "condition_met"),
                       PATROL, waits=True),
        NodeDefinition("stop_move", "停止移动", ("next",)),
        NodeDefinition("jump", "跳跃", ("completed",), waits=True),
        NodeDefinition("drop_platform", "下平台", ("completed",), waits=True),
        NodeDefinition("patrol", "巡逻", ("found", "completed", "condition_met"),
                       {**PATROL, "mode": choice("ping_pong", "ping_pong", "single"),
                        "turn_ms": integer(200)}, waits=True),
        NodeDefinition("cast_skill", "释放技能", ("cast", "cooldown", "target_lost", "interrupted"),
                       {**TARGET, "skill": ref("skill"), "reference": ref("category"), "interrupt": EXPRESSION},
                       ("skill", "reference"), True),
        NodeDefinition("cast_group", "释放技能组", ("cast", "cooldown", "target_lost", "interrupted"),
                       {**TARGET, "group": ref("group"), "reference": ref("category"), "interrupt": EXPRESSION},
                       ("group", "reference"), True),
        NodeDefinition("condition", "条件判断", ("true", "false"), {"expression": EXPRESSION}, ("expression",)),
        NodeDefinition("wait", "等待", ("completed",), {"duration_ms": integer(250, 1)}, waits=True),
        NodeDefinition("detect_map", "识别地图名", ("unknown",),
                       {"categories": {"type": "array", "items": ref("category"), "minItems": 1, "uniqueItems": True},
                        "confirm_frames": integer(3, 1, 60), "timeout_ms": integer(15000, 100), "require_change": flag()},
                       ("categories",), True),
        NodeDefinition("key_action", "执行按键或交互", ("completed",), {"action": string()}, ("action",), True),
        NodeDefinition("mouse_action", "鼠标操作", ("completed", "target_lost"),
                       {"action": choice("click", "move", "click", "hold"),
                        "button": choice("left", "left", "right", "middle"),
                        "target": string(), "x": integer(0, 0, 100_000), "y": integer(0, 0, 100_000),
                        "hold_ms": integer(100, 10, 2000)}, waits=True),
        NodeDefinition("call_machine", "调用状态机", ("returned", "failed"),
                       {"machine": ref("machine"), "timeout_ms": integer(180_000, 100)}, ("machine",)),
        NodeDefinition("switch_machine", "切换状态机", (),
                       {"machine": ref("machine")}, ("machine",), True),
        NodeDefinition("return", "返回调用方", ()),
        NodeDefinition("unlock_target", "解除目标锁定", ("next",)),
        NodeDefinition("set_variable", "设置变量", ("next",), {"name": string(), "value": {}}, ("name", "value")),
        NodeDefinition("reset_timer", "重置计时器", ("next",), {"name": string(default="map")}),
        NodeDefinition("log", "输出日志", ("next",), {"message": string()}, ("message",)),
    )
}
