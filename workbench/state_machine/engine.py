"""在界面线程中推进的状态机。每次 tick 至多转移一个节点。"""

from dataclasses import dataclass
import math
import operator

from .registry import NODE_DEFINITIONS
from .tracker import Tracker


class RunError(RuntimeError):
    pass


@dataclass
class Call:
    machine: str
    node: str
    deadline: float


class Engine:
    def __init__(self, machines, book, inputs, log):
        self.machines, self.book, self.inputs, self.log = machines, book, inputs, log
        self.graphs = {key: ({n.id: n for n in m.nodes}, {(e.source, e.port): e.target for e in m.edges})
                       for key, m in machines.items()}
        self.tracker = Tracker()
        self.machine = self.node = None
        self.variables, self.timers, self.cooldowns, self.group_index = {}, {}, {}, {}
        self.stack = []
        self.target_variables = {}
        self.memory = {}
        self.locked = self.map = self.sequence = None
        self.lost_frames = 3
        self.valid = False
        self.image_size = None
        self.empty_rounds = 0
        self.no_target_since = {}
        self.status = "stopped"
        self.node_since = self.started = self.last_vertical = 0.0
        self.paused_at = None
        self.transitions = 0
        self.last_edge = None
        self.direction = None

    def start(self, machine, now):
        self.started = now
        self.timers["map"] = now
        self.status = "running"
        self._enter(machine, self.machines[machine].entry, now)

    def _enter(self, machine, node, now):
        self.machine, self.node, self.node_since, self.memory = machine, node, now, {}
        self.direction = None
        self.transitions += 1
        self.log(f"{machine} / {node}")

    def stop(self):
        self.status = "stopped"
        self.inputs.release()

    def pause(self, now):
        if self.status != "running":
            return
        self.status, self.paused_at = "paused", now
        self.inputs.release()

    def resume(self, now):
        if self.status != "paused":
            return
        delta = now - self.paused_at
        self.node_since += delta
        self.timers = {name: start + delta for name, start in self.timers.items()}
        for frame in self.stack:
            frame.deadline += delta
        self.no_target_since.clear()
        # 取消暂停前未完成的手势。下一步基于新的识别结果重新评估。
        self.memory = {}
        self.status = "running"

    def observe(self, result, valid, now):
        self.valid = valid and result is not None
        if not self.valid:
            self.no_target_since.clear()
            self.memory.pop("confirm", None)
            return
        if result.frame_sequence == self.sequence:
            return
        self.sequence = result.frame_sequence
        self.image_size = result.image_size
        self.tracker.update(result.detections, lost_frames=self.lost_frames)
        if self.locked is not None and self.locked not in self.tracker.tracks:
            self.log(f"目标 #{self.locked} 已消失")
            self.locked = None
        for category in self.no_target_since:
            if self.tracker.visible(category):
                self.no_target_since[category] = None
            elif self.no_target_since[category] is None:
                self.no_target_since[category] = now

    def _advance(self, port, now):
        target = self.graphs[self.machine][1].get((self.node, port))
        if target is None:
            raise RunError(f"节点 {self.node} 的端口 {port} 没有连线")
        self.log(f"{self.node} → {port} → {target}")
        self.last_edge = self.machine, self.node, port, target
        self._enter(self.machine, target, now)

    def _finish(self, now, port="returned"):
        if not self.stack:
            self.stop()
        else:
            frame = self.stack.pop()
            self._enter(frame.machine, frame.node, now)
            self._advance(port, now)

    def _best(self, category):
        return max(self.tracker.visible(category), key=lambda track: track.detection.score, default=None)

    def _target(self, name):
        track_id = self.locked if name == "locked_target" else self.target_variables.get(name)
        track = self.tracker.tracks.get(track_id) if type(track_id) is int else None
        return track

    def _test(self, expression, now):
        def matches(rule):
            metric, name = rule["metric"], rule.get("name")
            if metric == "map_elapsed_ms":
                actual = (now - self.timers.get(name or "map", self.started)) * 1000
            elif metric == "visible_count":
                if not self.valid:
                    return False
                actual = len(self.tracker.visible(name))
            elif metric == "no_target_ms":
                if not self.valid:
                    return False
                start = self.no_target_since.setdefault(name, now if not self.tracker.visible(name) else None)
                actual = (now - start) * 1000 if start is not None else 0
            elif metric == "empty_patrol_rounds":
                actual = self.empty_rounds
            elif metric == "map":
                actual = self.map
            elif metric == "target_locked":
                actual = self.locked is not None
            else:
                actual = self.variables.get(name)
            try:
                return {"eq": operator.eq, "ne": operator.ne, "ge": operator.ge, "gt": operator.gt,
                        "le": operator.le, "lt": operator.lt}[rule["op"]](actual, rule["value"])
            except TypeError:
                return False
        results = [matches(rule) for rule in expression["rules"]]
        return all(results) if expression["mode"] == "all" else any(results)

    def tick(self, now):
        if self.status != "running":
            return
        if not self.inputs.poll(now):
            return  # 等待一个短按释放
        for i, frame in enumerate(self.stack):
            if now >= frame.deadline:
                del self.stack[i:]
                self.inputs.release()
                self._enter(frame.machine, frame.node, now)
                self._advance("failed", now)
                return
        node = self.graphs[self.machine][0][self.node]
        info = NODE_DEFINITIONS[node.type]
        params = {k: v["default"] for k, v in info.fields.items() if "default" in v}
        params.update(node.params)
        result = self._execute(node.type, params, now)
        if result is not None:
            self._advance(result, now)

    def _execute(self, kind, p, now):
        elapsed = (now - self.node_since) * 1000
        if kind == "start":
            return "next"
        if kind in ("end", "return"):
            self._finish(now)
            return
        if kind == "call_machine":
            target = p["machine"]
            chain = {frame.machine for frame in self.stack} | {self.machine}
            if target in chain or target not in self.machines or len(self.stack) >= 16:
                return "failed"
            self.stack.append(Call(self.machine, self.node, now + p["timeout_ms"] / 1000))
            self._enter(target, self.machines[target].entry, now)
            return
        if kind == "switch_machine":
            target = p["machine"]
            if target not in self.machines:
                raise RunError(f"没有状态机 {target}")
            self.stack.clear()
            self._enter(target, self.machines[target].entry, now)
            return
        if kind == "condition":
            return "true" if self._test(p["expression"], now) else "false"
        if kind == "wait":
            return "completed" if elapsed >= p["duration_ms"] else None
        if kind == "set_variable":
            self.variables[p["name"]] = p["value"]
            return "next"
        if kind == "reset_timer":
            self.timers[p["name"]] = now
            return "next"
        if kind == "log":
            self.log(p["message"])
            return "next"
        if kind == "unlock_target":
            self.locked = None
            return "next"
        if kind == "stop_move":
            self.inputs.release()
            return "next"
        if not self.valid:
            if kind == "detect_map" and elapsed >= p["timeout_ms"]:
                return "unknown"
            return None
        if kind in ("find_object", "find_nearest"):
            if kind == "find_object":
                target = self._best(p["category"])
            else:
                reference, choices = self._best(p["reference"]), self.tracker.visible(p["category"])
                target = min(choices, key=lambda track: math.dist(track.detection.center, reference.detection.center),
                             default=None) if reference else None
            self.target_variables[p["output"]] = target.id if target else None
            if target and kind == "find_nearest":
                self.empty_rounds = 0
            return "found" if target else "not_found"
        if kind == "count_objects":
            self.variables[p["output"]] = len(self.tracker.visible(p["category"]))
            return "next"
        if kind == "lock_target":
            if self.locked is not None:
                return "locked"
            track = self._target(p["target"])
            if track is None or track.missed:
                return "not_found"
            self.locked, self.lost_frames = track.id, p["lost_frames"]
            self.log(f"锁定 {track.detection.category_name} #{track.id}")
            return "locked"
        if kind == "target_exists":
            target = self._target(p["target"])
            return ("lost" if target is None else None if target.missed else "exists")
        if kind == "detect_map":
            return self._detect_map(p, now, elapsed)
        if kind in ("patrol", "move_direction"):
            return self._patrol(kind, p, now, elapsed)
        if "interrupt" in p and self._test(p["interrupt"], now):
            return "interrupted"
        if kind == "move_to":
            return self._move(p, now, elapsed)
        if kind in ("cast_skill", "cast_group"):
            return self._cast(kind, p, now)
        if kind == "mouse_action":
            if self.memory.get("sent"):
                return "completed"
            if "target" in p:
                target = self._target(p["target"])
                if target is None:
                    return "target_lost"
                if target.missed:
                    return None
                x, y = target.detection.center
            else:
                x, y = p["x"], p["y"]
            width, height = self.image_size
            if not 0 <= x < width or not 0 <= y < height:
                raise RunError("鼠标操作坐标超出当前截图")
            self.inputs.mouse(p["action"], p["button"], x, y, p["hold_ms"], now)
            self.memory["sent"] = True
            return None
        if kind in ("jump", "drop_platform", "key_action"):
            action = p.get("action") if kind == "key_action" else ("jump" if kind == "jump" else "drop")
            if action == "auto" or self.memory.get("sent"):
                return "completed"
            self.inputs.press(self.book.actions[action], now)
            self.memory["sent"] = True
            return None
        raise RunError(f"尚不支持节点 {kind}")

    def _detect_map(self, p, now, elapsed):
        if elapsed >= p["timeout_ms"]:
            return "unknown"
        if self.memory.get("frame") == self.sequence:
            return None
        self.memory["frame"] = self.sequence
        names = [name for name in p["categories"] if self._best(name)]
        name = names[0] if len(names) == 1 else None
        if p["require_change"] and name == self.map:
            name = None
        count = self.memory.get("confirm", 0) + 1 if name == self.memory.get("name") else 1
        self.memory.update(name=name, confirm=count)
        if not name or count < p["confirm_frames"]:
            return None
        if name != self.map:
            self.map = name
            self.timers["map"] = now
            self.locked = None
            self.target_variables.clear()
            self.empty_rounds = 0
            self.no_target_since.clear()
            self.tracker = Tracker()
            self.sequence = None
            self.log(f"确认地图 {name}")
        return f"map:{name}"

    def _patrol(self, kind, p, now, elapsed):
        category = p.get("category")
        if category and self.tracker.visible(category):
            self.empty_rounds = 0
            return "found"
        if "exit" in p and self._test(p["exit"], now):
            return "condition_met"
        leg, turn = p["leg_ms"], p.get("turn_ms", 0)
        both = kind == "patrol" and p["mode"] == "ping_pong"
        direction = p["direction"]
        if elapsed >= leg:
            if not both or elapsed >= 2 * leg + turn:
                if kind == "patrol":
                    self.empty_rounds += 1
                return "completed"
            if elapsed < leg + turn:
                self.direction = None
                return None
            direction = "right" if direction == "left" else "left"
        self.direction = direction
        self.inputs.press(self.book.actions[direction], now, cap_ms=220)

    def _move(self, p, now, elapsed):
        target, hero = self._target(p["target"]), self._best(p["reference"])
        if target is None:
            return "lost"
        if elapsed >= p["timeout_ms"]:
            return "timeout"
        if target.missed or hero is None:
            return None
        dx = target.detection.center[0] - hero.detection.center[0]
        dy = target.detection.center[1] - hero.detection.center[1]
        horizontal = abs(dx) > p["horizontal_range"]
        vertical = abs(dy) > p["vertical_range"]
        if not horizontal and not vertical:
            return "arrived"
        direction = ("left" if dx < 0 else "right") if horizontal else None
        self.direction = direction
        jump = ("jump" if dy < 0 and p["allow_jump"] else "drop" if dy > 0 and p["allow_drop"] else None)
        if vertical and jump and now >= self.last_vertical + p["jump_interval_ms"] / 1000:
            self.last_vertical = now
            self.inputs.press(self.book.actions[jump], now, extra=self.book.actions[direction].keys if direction else ())
        elif direction:
            self.inputs.press(self.book.actions[direction], now, cap_ms=220)

    def _cast(self, kind, p, now):
        if self.memory.get("recovery", 0) > now:
            return None
        if self.memory.pop("fired", False):
            if not self.memory.get("combo"):
                return "cast"
            self.memory.pop("facing", None)
        target, hero = self._target(p["target"]), self._best(p["reference"])
        if not target:
            return "target_lost"
        if target.missed or not hero:
            return None
        dist = math.dist(target.detection.center, hero.detection.center)
        if kind == "cast_skill":
            candidates = [p["skill"]]
        else:
            group = self.book.groups[p["group"]]
            candidates = list(group.skills)
            if group.mode == "priority":
                candidates.sort(key=lambda skill: -self.book.skills[skill].priority)
            elif group.mode == "sequence":
                offset = self.group_index.get(p["group"], 0) % len(candidates)
                candidates = candidates[offset:offset + 1]
            else:
                combo = self.memory.setdefault("combo", candidates[:])
                candidates = combo[:1]
        chosen = next((key for key in candidates if self.book.skills[key].enabled
                       and dist <= self.book.skills[key].range_px and now >= self.cooldowns.get(key, 0)), None)
        if chosen is None:
            return "cooldown"
        dx = target.detection.center[0] - hero.detection.center[0]
        face = "face_left" if dx < 0 else "face_right" if dx > 0 else None
        if face and self.memory.get("facing") != face:
            self.inputs.press(self.book.actions[face], now)
            self.memory["facing"] = face
            return None
        skill = self.book.skills[chosen]
        self.inputs.press(skill.binding, now)
        self.log(f"释放技能 {skill.name}")
        self.cooldowns[chosen] = now + skill.cooldown_ms / 1000
        self.memory.update(fired=True, recovery=now + (skill.binding.hold_ms + skill.recovery_ms) / 1000)
        if kind == "cast_group":
            group = self.book.groups[p["group"]]
            if group.mode == "sequence":
                self.group_index[p["group"]] = self.group_index.get(p["group"], 0) + 1
            elif group.mode == "combo":
                self.memory["combo"].pop(0)
