"""状态机回归使用合成识别帧，测试过程不注入系统输入。"""

from dataclasses import replace

import pytest

from screenshot_recognition.models import Detection, RecognitionResult
from state_machine import Edge, Node, StateMachine, StateMachineError, StateMachineStore, validate_machine
from state_machine.ai_spec import guide, schema
from state_machine.engine import Engine
from state_machine.example import side_scroller
from state_machine.inputs import KeyOutput
from state_machine.skills import SkillBook, key_chord


def machine(*nodes, edges=(), machine_id="main"):
    return StateMachine(machine_id, machine_id, "start", (Node("start", "start", "开始"), *nodes),
                        tuple(Edge(*edge) for edge in edges))


def book():
    raw = SkillBook.defaults().to_dict()
    raw["skills"] = {"normal": {"name": "普攻", "keys": "J", "range_px": 90, "recovery_ms": 100}}
    raw["groups"] = {"combat": {"skills": ["normal"], "mode": "priority"}}
    return SkillBook.from_dict(raw)


def frame(sequence, *positions):
    return RecognitionResult(sequence, sequence / 10, sequence / 10, (800, 480), 5.0,
        tuple(Detection(cat, cat, .97, (x - 5, y - 5, 10, 10), cat) for cat, x, y in positions))


def runner(machine, *, catalog=None, controller=None):
    logs = []
    output = KeyOutput(lambda _label, method, *args: method(*args), controller, lambda: None, logs.append)
    engine = Engine(catalog or {machine.id: machine}, book(), output, logs.append)
    engine.start(machine.id, 0)
    return engine, logs


def test_example_schema_and_roundtrip(tmp_path):
    machine = side_scroller("forest", "hero", "enemy", "door", ["old", "new"], "combat", "interact", "right", True)
    assert not validate_machine(machine, categories=["hero", "enemy", "door", "old", "new"],
                                skill_groups=["combat"], actions=["interact"])
    store = StateMachineStore(tmp_path)
    assert store.load(store.save(machine)) == machine
    assert not list(tmp_path.glob("*.tmp"))
    assert schema()["properties"]["version"]["const"] == 1
    text = guide({"hero": "主角"}, book(), ["forest"])
    assert "S+SPACE" in text and "map:<类别ID>" in text and "主角" in text


def test_import_rejects_unsafe_ids_and_duplicate_keys(tmp_path):
    minimal = machine(Node("end", "end", "结束"), edges=[("start", "next", "end")])
    for bad in ("../outside", "C:/outside", "CON", "a\\b"):
        with pytest.raises(StateMachineError):
            StateMachineStore(tmp_path).save(replace(minimal, id=bad))
        with pytest.raises(StateMachineError):
            StateMachine.from_dict({**minimal.to_dict(), "id": bad})
    with pytest.raises(StateMachineError, match="重复"):
        StateMachine.from_json('{"version": 1, "version": 1}')
    assert StateMachine.from_json(minimal.to_json()) == minimal


def test_validation_reports_wrong_reference_busy_cycle_and_duplicate_port():
    bad = machine(Node("log", "log", "循环", {"message": "a"}),
                  Node("search", "find_object", "找", {"category": "unknown"}),
                  edges=[("start", "next", "log"), ("log", "next", "log"), ("log", "next", "search")])
    errors = [str(d) for d in validate_machine(bad, categories=["hero"]) if d.severity == "error"]
    assert any("unknown" in error for error in errors)
    assert any("循环" in error for error in errors)
    assert any("一条" in error for error in errors)


def test_does_not_choose_newly_closer_enemy_or_count_invalid_frames():
    m = machine(Node("find", "find_nearest", "找", {"reference": "hero", "category": "enemy"}),
                Node("lock", "lock_target", "锁"), Node("wait", "wait", "等", {"duration_ms": 5000}),
                edges=[("start", "next", "find"), ("find", "found", "lock"), ("lock", "locked", "wait")])
    engine, _ = runner(m)
    engine.observe(frame(1, ("hero", 100, 100), ("enemy", 128, 100), ("enemy", 215, 100)), True, .1)
    for now in (.1, .2, .3):
        engine.tick(now)
    track = engine.locked
    assert engine.tracker.tracks[track].detection.center == (128, 100)
    engine.observe(frame(2, ("hero", 100, 100), ("enemy", 137, 100), ("enemy", 203, 100), ("enemy", 91, 100)),
                   True, .4)
    assert engine.locked == track
    assert engine.tracker.tracks[track].detection.center == (137, 100)
    for i in range(3, 8):
        engine.observe(frame(i), False, i / 10)
    assert engine.locked == track
    for i in (8, 9):
        engine.observe(frame(i, ("hero", 100, 100)), True, i / 10)
        assert engine.locked == track
    engine.observe(frame(10, ("hero", 100, 100)), True, 1)
    assert engine.locked is None


def test_move_face_attack_pause_and_releases():
    class Controller:
        actions = []
        def KeyDown(self, key):
            self.actions.append(key)
        def ReleaseAll(self):
            self.actions.append("up")
            return True
    m = machine(Node("move", "move_to", "移动", {"reference": "hero", "horizontal_range": 60}),
                Node("attack", "cast_group", "攻击", {"reference": "hero", "group": "combat"}),
                Node("end", "end", "结束"), edges=[("start", "next", "move"),
                                                  ("move", "arrived", "attack"), ("attack", "cast", "end")])
    controller = Controller()
    engine, _ = runner(m, controller=controller)
    engine.observe(frame(1, ("hero", 100, 100), ("enemy", 195, 100)), True, .1)
    engine.locked = engine.tracker.visible("enemy")[0].id
    engine.tick(.1)
    engine.tick(.2)
    assert controller.actions == ["D"]
    engine.observe(frame(2, ("hero", 100, 100), ("enemy", 150, 100)), True, .28)
    engine.tick(.3)
    engine.tick(.4)
    engine.tick(.5)
    assert controller.actions == ["D", "up", "D", "up", "J"]
    engine.pause(.51)
    assert controller.actions[-1] == "up"


def test_map_requires_distinct_frames_and_updates_map_timer():
    m = machine(Node("detect", "detect_map", "图", {"categories": ["old", "new"], "confirm_frames": 2}),
                Node("end", "end", "结束"), edges=[("start", "next", "detect"), ("detect", "map:new", "end")])
    engine, _ = runner(m)
    engine.map = "old"
    engine.tick(.1)
    same = frame(1, ("new", 20, 20))
    for now in (.2, .3, .4):
        engine.observe(same, True, now)
        engine.tick(now)
    assert engine.map == "old"
    engine.observe(frame(2, ("new", 20, 20)), True, .5)
    engine.tick(.5)
    assert (engine.map, engine.node, engine.timers["map"]) == ("new", "end", .5)


def test_submachine_return_and_timeout():
    parent = machine(Node("call", "call_machine", "调用", {"machine": "sub", "timeout_ms": 300}),
                     Node("good", "end", "成功"), Node("bad", "end", "超时"),
                     edges=[("start", "next", "call"), ("call", "returned", "good"), ("call", "failed", "bad")])
    child = machine(Node("return", "return", "返回"), edges=[("start", "next", "return")], machine_id="sub")
    engine, _ = runner(parent, catalog={"main": parent, "sub": child})
    for now in (.01, .02, .03, .04):
        engine.tick(now)
    assert (engine.machine, engine.node) == ("main", "good")
    engine, _ = runner(parent, catalog={"main": parent, "sub": child})
    for now in (.01, .02, .5):
        engine.tick(now)
    assert (engine.machine, engine.node) == ("main", "bad")


def test_key_aliases_and_skill_book_roundtrip(tmp_path):
    assert key_chord("S+Space") == ("S", "SPACE")
    assert key_chord("win+q") == ("LEFTMETA", "Q")
    with pytest.raises(StateMachineError):
        key_chord("ctrl+LEFTCTRL")
    path = tmp_path / "bindings.json"
    book().save(path)
    assert SkillBook.load(path) == book()


@pytest.mark.parametrize("interrupt", [True, False])
def test_example_runs_combat_patrol_enters_next_map_and_restarts(interrupt):
    m = side_scroller("forest", "hero", "enemy", "door", ["old", "new"], "combat", "interact", "right", interrupt)
    engine, logs = runner(m)
    steps = []
    # 近距离的怪物在实测到一次技能之后消失。入口在完成一轮无怪巡逻后出现。
    for tick in range(1, 240):
        now = tick * .1
        before = engine.node
        seen = [("hero", 200, 240), ("new" if before in ("new_map", "continue") or engine.map == "new" else "old", 10, 20)]
        if before in ("enemy_search", "lock", "approach", "attack") and not any("释放技能" in record for record in logs):
            seen.append(("enemy", 247, 240))
        if before in ("entry_search", "approach_entry", "enter"):
            seen.append(("door", 219, 240))
        engine.observe(frame(tick, *seen), True, now)
        engine.tick(now)
        steps.append(engine.node)
        if engine.map == "new" and engine.node == "hero":
            break
    assert engine.map == "new" and engine.node == "hero"
    assert "patrol" in steps and "entry_search" in steps
    assert engine.locked is None and engine.empty_rounds == 0
    assert any("按键 W" in record for record in logs)
    assert any("释放技能 普攻" in record for record in logs)


def test_interrupt_can_branch_before_locked_enemy_disappears():
    m = side_scroller("forest", "hero", "enemy", "door", ["old", "new"], "combat", "auto", "right", True)
    engine, _ = runner(m)
    for tick in range(1, 12):
        now = tick * .1
        engine.observe(frame(tick, ("hero", 200, 240), ("old", 10, 20), ("enemy", 250, 240)), True, now)
        engine.tick(now)
        if engine.node == "approach":
            break
    assert engine.locked is not None
    engine.timers["map"] = now - 180
    engine.tick(now + 1)
    assert engine.node == "clear_lock" and engine.locked is not None
    engine.tick(now + 1.1)
    assert engine.node == "entry_search" and engine.locked is None


def test_mouse_hold_maps_screenshot_coordinates_and_releases_on_stop():
    calls = []

    class Controller:
        def MoveTo(self, x, y):
            calls.append(("move", x, y))
        def ButtonDown(self, button):
            calls.append(("down", button))
        def ReleaseAll(self):
            calls.append(("release",))
            return True

    class Mapping:
        def to_screen(self, x, y):
            return x + 100, y + 200

    m = machine(Node("mouse", "mouse_action", "按住", {"action": "hold", "x": 20, "y": 30}),
                Node("end", "end", "结束"), edges=[("start", "next", "mouse"), ("mouse", "completed", "end")])
    output = KeyOutput(lambda _label, method, *args: method(*args), Controller(), lambda: None, calls.append, Mapping)
    engine = Engine({"main": m}, book(), output, lambda _message: None)
    engine.start("main", 0)
    engine.observe(frame(1), True, .1)
    engine.tick(.1)
    engine.tick(.2)
    assert ("move", 120, 230) in calls and ("down", "left") in calls
    engine.stop()
    assert calls[-1] == ("release",)
