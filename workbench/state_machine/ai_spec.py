"""从节点注册表导出可用的构造说明与 JSON Schema。"""

import json

from .models import FORMAT, VERSION, Edge, Node, StateMachine
from .registry import NODE_DEFINITIONS, obj, string


def schema():
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        **obj({
            "format": {"const": FORMAT}, "version": {"const": VERSION},
            "id": string(pattern="^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$"), "name": string(), "entry": string(),
            "nodes": {"type": "array", "minItems": 1, "maxItems": 500, "items": {"oneOf": [
                obj({"id": string(), "name": string(), "type": {"const": kind}, "params": node.params_schema(),
                     "position": {"type": "array", "minItems": 2, "maxItems": 2,
                                  "items": {"type": "number", "minimum": -1_000_000, "maximum": 1_000_000}}},
                    ("id", "type", "params") if node.required else ("id", "type"))
                for kind, node in NODE_DEFINITIONS.items()
            ]}},
            "edges": {"type": "array", "maxItems": 3000, "items": obj(
                {"from": string(), "port": string(), "to": string(), "input": {"const": "in"}}, ("from", "port", "to"))},
            "metadata": {"type": "object"},
        }, ("format", "version", "id", "name", "entry", "nodes", "edges")),
    }


def guide(categories, book, machines):
    def dump(data):
        return json.dumps(data, ensure_ascii=False, indent=2)

    example = StateMachine("wait_example", "等待示例", "start",
                           (Node("start", "start", "开始"), Node("wait", "wait", "等待", {"duration_ms": 500}),
                            Node("end", "end", "结束")),
                           (Edge("start", "next", "wait"), Edge("wait", "completed", "end")))
    lines = [
        "# TestBox 外部 AI 状态机构造说明", "",
        "根据用户描述输出一份符合以下规范的完整 JSON 文件。将文件导入工作台后先校验、试运行。",
        "只能使用注册节点和下列可用 ID。禁止生成脚本、系统命令、任意表达式和模型 API 调用。", "",
        "## 当前可引用 ID", "", "```json",
        dump({"categories": categories, "actions": {"auto": "到达后自动进入", **{
            k: "+".join(v.keys) for k, v in book.actions.items()}}, "skills": {
            k: v.name for k, v in book.skills.items() if v.enabled},
            "groups": {k: v.name for k, v in book.groups.items()},
            "machines": machines}), "```", "",
        "## 构造规则", "",
        "- 每个文件只包含一个图。唯一 start 节点必须是 entry，每个输出端口最多连一条边。",
        "- 传感坐标为截图像素，X 向右，Y 向下。先用 find_nearest 找到目标，output 是目标变量名。",
        "- 用 lock_target 引用候选变量，后续动作使用 locked_target。只有连续有效帧丢失或显式 unlock_target 才解除锁定。",
        "- 切图优先级由连线决定。等待锁定消失后再检查切图条件，或在 move_to、cast_skill、cast_group 设置 interrupt 条件，将 interrupted 接到 unlock_target。",
        "- 无怪巡逻使用 patrol。leg_ms 为单方向持续时间，ping_pong 完成两个方向后计一轮。",
        "- 用 key_action 引用交互动作，或使用 auto。detect_map 输出 map:<类别ID>，unknown 表示超时。",
        "- mouse_action 可移动、点击或限时按住。坐标使用 x 和 y，或使用 target 引用当前可见目标。两种写法选其一。",
        "- 若需要核实离开旧地图，先在入口检测前识别旧地图，再在新图节点启用 require_change。",
        "- call_machine 挂起调用方，子图 return 或 end 返回 returned，超时或递归调用返回 failed。共享变量和技能冷却。",
        "- switch_machine 丢弃调用栈并运行指定图。重复当前流程可以使用 switch_machine，或连回开始节点之后的普通节点。",
        "- 比较规则使用 eq/ne/ge/gt/le/lt。visible_count、no_target_ms 的 name 是类别 ID，variable 的 name 是变量名。",
        "- 所有时间字段使用毫秒。未连接的出口触发时停止运行。循环应包含新帧、动作或等待节点。",
        "- position 可省略，导入后自动安排布局。", "",
        "## 构造横版战斗流程", "",
        "1. 从当前清单选择主角、怪物、关卡入口、当前和候选地图名的类别 ID，以及技能组 ID。",
        "2. start 接 detect_map（require_change 为 false）建立初始地图，再检查主角和切图条件。"
        "将 map_elapsed_ms ≥ 180000 与 empty_patrol_rounds ≥ 1 用 any 组合，或使用用户指定的条件。",
        "3. 未满足切图条件时，find_nearest 的 found 接 lock_target，not_found 接 patrol。"
        "巡逻找到怪物或走完一轮时回到切图判断。巡逻方向和每段时长按用户要求填。",
        "4. 锁定后 move_to 的 arrived 接 cast_group，cast 与 cooldown 回到 move_to。"
        "cooldown 分支先接一个短 wait。lost 和 target_lost 回到获取主角。"
        "试图等当前怪物消失时不设置 interrupt。需要时间到立刻切图时，给两个动作填 interrupt 并接解除锁定。",
        "5. 用 find_object 找入口，未找到时使用 move_direction 搜索。找到后移动到入口附近，"
        "执行 key_action，再用 require_change 为 true 的 detect_map 确认新地图。",
        "6. 切图确认后连回主角检查或切换到指定图。地图或移动超时连接到 end。"
        "子流程需要继续调用者时选择 call_machine，结束整个调用链时使用 switch_machine。",
        "", "单图也可在第三页通过“横版示例”生成同类流程，再导出为完整的 AI 参考样例。", "",
        "## 节点输出端口", "",
        *[f"- `{key}` · {node.label} · {', '.join(node.outputs) or '终止或切换'}"
          for key, node in NODE_DEFINITIONS.items()],
        "", "detect_map 另有动态端口 `map:<类别ID>`。", "",
        "## 合法实例", "", "```json", example.to_json().rstrip(), "```",
        "", "## JSON Schema", "", "```json", dump(schema()), "```", "",
    ]
    return "\n".join(lines)
