"""生成可编辑的横版战斗巡逻示例。"""

from .models import Edge, Node, StateMachine, StateMachineError, check_machine_id
from .registry import NODE_DEFINITIONS


def side_scroller(machine_id, hero, enemy, entry, maps, group, action, direction, interrupt, next_machine=""):
    check_machine_id(machine_id)
    if len(maps) < 2 or len(set(maps)) != len(maps):
        raise StateMachineError("请选择至少两个不同的地图名称类别")
    condition = {"mode": "any", "rules": [{"metric": "map_elapsed_ms", "op": "ge", "value": 180_000},
                                         {"metric": "empty_patrol_rounds", "op": "ge", "value": 1}]}
    time_limit = {"mode": "any", "rules": condition["rules"][:1]}
    cancel = {"interrupt": time_limit} if interrupt else {}
    nodes, edges = [], []

    def add(node_id, kind, params=None, **exits):
        nodes.append(Node(node_id, kind, NODE_DEFINITIONS[kind].label, params or {}))
        edges.extend(Edge(node_id, port, target) for port, target in exits.items())

    add("start", "start", next="old_map")
    add("old_map", "detect_map", {"categories": maps, "require_change": False}, unknown="end",
        **{f"map:{cat}": "hero" for cat in maps})
    add("hero", "find_object", {"category": hero, "output": "hero_candidate"}, found="decision", not_found="wait_hero")
    add("wait_hero", "wait", {"duration_ms": 300}, completed="hero")
    add("decision", "condition", {"expression": condition}, true="entry_search", false="enemy_search")
    add("enemy_search", "find_nearest", {"reference": hero, "category": enemy, "output": "enemy_candidate"},
        found="lock", not_found="patrol")
    add("lock", "lock_target", {"target": "enemy_candidate"}, locked="approach", not_found="hero")
    exit_branch = {"interrupted": "clear_lock"} if interrupt else {}
    add("approach", "move_to", {"reference": hero, "horizontal_range": 60, "vertical_range": 35, **cancel},
        arrived="attack", lost="hero", timeout="end", **exit_branch)
    add("attack", "cast_group", {"group": group, "reference": hero, **cancel},
        cast="approach", cooldown="wait_attack", target_lost="hero", **exit_branch)
    add("wait_attack", "wait", {"duration_ms": 150}, completed="approach")
    if interrupt:
        add("clear_lock", "unlock_target", next="entry_search")
    add("patrol", "patrol", {"category": enemy, "direction": direction, "exit": time_limit},
        found="decision", completed="decision", condition_met="entry_search")
    add("entry_search", "find_object", {"category": entry, "output": "entry_candidate"},
        found="approach_entry", not_found="patrol_entry")
    add("patrol_entry", "move_direction", {"category": entry, "direction": direction},
        found="entry_search", completed="entry_search", condition_met="entry_search")
    add("approach_entry", "move_to", {"reference": hero, "target": "entry_candidate", "horizontal_range": 20,
                                     "vertical_range": 30}, arrived="enter", lost="entry_search", timeout="end")
    add("enter", "key_action", {"action": action}, completed="new_map")
    add("new_map", "detect_map", {"categories": maps}, unknown="end",
        **{f"map:{cat}": "continue" for cat in maps})
    if next_machine:
        add("continue", "switch_machine", {"machine": next_machine})
    else:
        add("continue", "log", {"message": "新地图已确认，继续当前流程"}, next="hero")
    add("end", "end")
    return StateMachine(machine_id, "横版战斗、巡逻与切图", "start", tuple(nodes), tuple(edges))
