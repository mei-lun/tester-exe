"""动作、技能和技能组配置。"""

from dataclasses import dataclass
import json
from pathlib import Path

from .models import StateMachineError, strict_json
from .storage import read_document, write_atomic

MODIFIER_ALIASES = {"CTRL": "LEFTCTRL", "SHIFT": "LEFTSHIFT", "ALT": "LEFTALT",
                    "WIN": "LEFTMETA", "META": "LEFTMETA"}
KEYS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") | {f"F{i}" for i in range(1, 13)} | {
    f"KP{i}" for i in range(10)
} | set("""ENTER ESC BACKSPACE TAB SPACE MINUS EQUAL LEFTBRACE RIGHTBRACE BACKSLASH HASHTILDE
SEMICOLON APOSTROPHE GRAVE COMMA DOT SLASH CAPSLOCK SYSRQ SCROLLLOCK PAUSE INSERT HOME PAGEUP
DELETE END PAGEDOWN RIGHT LEFT DOWN UP NUMLOCK KPSLASH KPASTERISK KPMINUS KPPLUS KPENTER KPDOT
102ND COMPOSE LEFTCTRL LEFTSHIFT LEFTALT LEFTMETA RIGHTCTRL RIGHTSHIFT RIGHTALT RIGHTMETA""".split())
LABELS = {"left": "向左", "right": "向右", "up": "向上", "down": "向下", "jump": "跳跃",
          "drop": "下平台", "interact": "交互", "face_left": "面向左", "face_right": "面向右"}


def key_chord(value):
    if not isinstance(value, str):
        raise StateMachineError("按键必须是字符串，例如 A 或 S+SPACE")
    keys = tuple(MODIFIER_ALIASES.get(key, key) for key in (part.strip().upper() for part in value.split("+")))
    if len(keys) > 6 or len(set(keys)) != len(keys) or any(key not in KEYS for key in keys):
        raise StateMachineError(f"无效按键或组合键 {value!r}")
    return keys


@dataclass(frozen=True)
class Binding:
    keys: tuple[str, ...]
    hold_ms: int = 60

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict):
            raise StateMachineError("按键配置必须是对象")
        return cls(key_chord(raw.get("keys")), number(raw, "hold_ms", 60, 10, 2000))

    def to_dict(self):
        return {"keys": "+".join(self.keys), "hold_ms": self.hold_ms}


def number(raw, field, default, minimum=0, maximum=3_600_000):
    value = raw.get(field, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise StateMachineError(f"{field} 必须是 {minimum} 至 {maximum} 的整数")
    return value


@dataclass(frozen=True)
class Skill:
    name: str
    binding: Binding
    cooldown_ms: int = 300
    recovery_ms: int = 200
    range_px: int = 80
    priority: int = 0
    enabled: bool = True

    def to_dict(self):
        return {"name": self.name, **self.binding.to_dict(), "cooldown_ms": self.cooldown_ms,
                "recovery_ms": self.recovery_ms, "range_px": self.range_px, "priority": self.priority,
                "enabled": self.enabled}


@dataclass(frozen=True)
class SkillGroup:
    name: str
    skills: tuple[str, ...]
    mode: str = "priority"


@dataclass
class SkillBook:
    actions: dict[str, Binding]
    skills: dict[str, Skill]
    groups: dict[str, SkillGroup]

    @classmethod
    def defaults(cls):
        keys = ("A", "D", "W", "S", "SPACE", "S+SPACE", "W", "A", "D")
        return cls({name: Binding(key_chord(key)) for name, key in zip(LABELS, keys)}, {}, {})

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
            raise StateMachineError("不支持的技能配置版本")
        entries = [raw.get(k) for k in ("actions", "skills", "groups")]
        if any(not isinstance(table, dict) for table in entries):
            raise StateMachineError("技能配置须包含 actions、skills 和 groups 对象")
        actions, skills, groups = entries
        if set(LABELS) - actions.keys() or "auto" in actions:
            raise StateMachineError("缺少基础动作或使用了保留动作名 auto")
        if any(not name.strip() for table in entries for name in table):
            raise StateMachineError("动作、技能和技能组的 ID 不能为空")
        parsed_skills = {}
        for key, item in skills.items():
            binding = Binding.parse(item)
            name, enabled = item.get("name", key), item.get("enabled", True)
            if not isinstance(name, str) or not name.strip() or type(enabled) is not bool:
                raise StateMachineError(f"技能 {key} 的名称或启用字段不合法")
            parsed_skills[key] = Skill(name, binding, number(item, "cooldown_ms", 300),
                                       number(item, "recovery_ms", 200),
                                       number(item, "range_px", 80, 1, 10000),
                                       number(item, "priority", 0, -1000, 1000), enabled)
        parsed_groups = {}
        for key, item in groups.items():
            if not isinstance(item, dict):
                raise StateMachineError(f"技能组 {key} 必须是对象")
            members, mode, name = item.get("skills"), item.get("mode", "priority"), item.get("name", key)
            if (not isinstance(members, list) or not members or
                    any(not isinstance(member, str) or member not in skills for member in members)):
                raise StateMachineError(f"技能组 {key} 必须引用至少一个已配置技能")
            if mode not in ("priority", "sequence", "combo") or not isinstance(name, str) or not name.strip():
                raise StateMachineError(f"技能组 {key} 名称或模式不合法")
            parsed_groups[key] = SkillGroup(name, tuple(members), mode)
        return cls({key: Binding.parse(item) for key, item in actions.items()}, parsed_skills, parsed_groups)

    def to_dict(self):
        return {"version": 1, "actions": {k: v.to_dict() for k, v in self.actions.items()},
                "skills": {k: v.to_dict() for k, v in self.skills.items()},
                "groups": {k: {"name": v.name, "skills": list(v.skills), "mode": v.mode}
                           for k, v in self.groups.items()}}

    @classmethod
    def load(cls, path: Path):
        return cls.from_dict(strict_json(read_document(path))) if path.is_file() else cls.defaults()

    def save(self, path: Path):
        write_atomic(path, json.dumps(self.to_dict(), ensure_ascii=False, indent=2, allow_nan=False) + "\n")
