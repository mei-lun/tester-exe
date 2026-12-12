"""两端一致性：Python 端的常量必须与 C++ bridge 源码保持一致。

直接解析 bridge/src 下的源码逐项核对，任何一端改了协议或键表而没同步另一端，这里都会失败。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from input_controller import protocol
from input_controller.exceptions import UnsupportedOperation
from input_controller.keys import (
    KEY_ALIASES,
    KEY_MODIFIER,
    KEY_USAGE,
    MOUSE_BUTTONS,
    TYPABLE_CHARS,
    canonical_key,
    validate_button,
    validate_text,
)

COMPONENT = Path(__file__).resolve().parents[1]
BRIDGE_SRC = COMPONENT / "bridge" / "src"
UPSTREAM_KEYS = COMPONENT / "bridge" / "third_party" / "HIDDriver" / "HIDDriverLib" / "keys.h"


def source(name: str) -> str:
    return (BRIDGE_SRC / name).read_text(encoding="utf-8")


def test_key_table_matches_bridge() -> None:
    rows = re.findall(
        r'\{"([A-Z0-9]+)",\s*KeyKind::(Usage|Modifier),\s*(0x[0-9A-Fa-f]+)\}', source("key_table.cpp")
    )
    usage = {name: int(value, 16) for name, kind, value in rows if kind == "Usage"}
    modifier = {name: int(value, 16) for name, kind, value in rows if kind == "Modifier"}
    assert usage == KEY_USAGE
    assert modifier == KEY_MODIFIER
    assert len(KEY_USAGE) + len(KEY_MODIFIER) == 106


def test_aliases_match_bridge() -> None:
    table = source("key_table.cpp").split("kAliases[]")[1].split("};")[0]
    assert dict(re.findall(r'\{"([A-Z]+)",\s*"([A-Z]+)"\}', table)) == KEY_ALIASES


def test_key_values_match_the_upstream_library_constants() -> None:
    upstream = dict(
        (name, int(value, 16))
        for name, value in re.findall(r"#define\s+KEY_([A-Z0-9_]+)\s+0x([0-9A-Fa-f]+)", UPSTREAM_KEYS.read_text(encoding="utf-8"))
    )
    for name, value in KEY_USAGE.items():
        assert upstream[name] == value, name
    for name, value in KEY_MODIFIER.items():  # 修饰键的值是修饰键字节里的位，对应上游 KEY_MOD_* 常量
        assert upstream["MOD_" + name.replace("LEFT", "L").replace("RIGHT", "R")] == value, name


def test_typable_characters_match_bridge() -> None:
    body = source("key_table.cpp").split("std::optional<CharDef> mapAsciiChar")[1]
    typed = {escaped or literal for escaped, literal in re.findall(r"case '(?:\\(.)|(.))':", body)}
    punctuation = {chr(code) for code in range(0x20, 0x7F) if not chr(code).isalnum()}
    assert typed == punctuation | {"0", "n", "t"}  # 数字 0 单独占一行键，其余数字按范围处理
    assert TYPABLE_CHARS == frozenset(range(0x20, 0x7F)) | {0x0A, 0x09}


def test_versions_match_bridge() -> None:
    defines = dict(re.findall(r"#define\s+(HIDBRIDGE_\w+)\s+(.+?)\s*$", source("version.h"), re.M))
    assert int(defines["HIDBRIDGE_PROTOCOL_VERSION"]) == protocol.PROTOCOL_VERSION
    assert int(defines["HIDBRIDGE_KEY_TABLE_VERSION"]) == protocol.KEY_TABLE_VERSION


def test_limits_match_bridge() -> None:
    constants = dict(re.findall(r"constexpr\s+(?:std::int32_t|std::size_t|int)\s+(k\w+)\s*=\s*(\d+);",
                                source("bridge_core.h") + source("protocol.h")))
    expected = {
        "kMaxLineBytes": protocol.MAX_LINE_BYTES,
        "kMaxRelativeDelta": protocol.MAX_MOUSE_DELTA,
        "kHardMaxTextLength": protocol.HARD_MAX_TEXT_LENGTH,
        "kHardMaxHoldMs": protocol.HARD_MAX_HOLD_MS,
        "kHardMaxPressDelayMs": protocol.HARD_MAX_DELAY_MS,
        "kHardMaxTypeCharDelayMs": protocol.HARD_MAX_DELAY_MS,
        "kMinMoveTimeoutMs": protocol.MIN_MOVE_TIMEOUT_MS,
        "kHardMaxMoveTimeoutMs": protocol.HARD_MAX_MOVE_TIMEOUT_MS,
    }
    for name, value in expected.items():
        assert int(constants[name]) == value, name


EXPECTED_FIELDS = {
    "ping": set(), "status": set(), "disarm": set(), "release_all": set(), "shutdown": set(),
    "arm": {"context"},
    "move_relative": {"dx", "dy"},
    "move_to": {"x", "y"},
    "click": {"button", "x", "y"},
    "button_down": {"button"},
    "button_up": {"button"},
    "scroll": {"delta_x", "delta_y"},
    "key_tap": {"key", "modifiers"},
    "key_down": {"key"},
    "key_up": {"key"},
    "type_text": {"text"},
}


def test_command_whitelist_matches_bridge() -> None:
    body = source("protocol.cpp").split("bool lookupOp")[1].split("\n}\n")[0]
    named = dict(re.findall(r'const ArgSpec (\w+)\{"(\w+)"', body))
    actual: dict[str, set[str]] = {}
    branch: list[str] = []
    for line in body.splitlines():
        if "if (op ==" in line:
            branch = re.findall(r'"([a-z_]+)"', line)  # 同一分支里的命令共用字段表
            actual.update({op: set() for op in branch})
        elif "specs.push_back" in line:
            literal, name = re.findall(r'specs\.push_back\((?:\{"(\w+)"|(\w+))', line)[0]
            for op in branch:
                actual[op].add(literal or named[name])
    assert actual == EXPECTED_FIELDS
    assert set(actual) == protocol.OPS


def test_every_bridge_error_code_is_classified() -> None:
    codes: set[str] = set()
    for name in ("protocol.cpp", "bridge_core.cpp", "session.cpp"):
        codes |= set(re.findall(
            r'\b(?:errorLine|rejected|failDriverLocked|formatErrorLine)\([^)]*?"([A-Z_]+)"', source(name)
        ))
    assert "INTERNAL_ERROR" in codes  # 确认正则确实抓到了 bridge 的错误码
    assert codes == protocol.REJECTED_CODES | protocol.FAILED_CODES | protocol.MALFORMED_CODES


def test_only_idempotent_commands_are_retryable() -> None:
    assert protocol.SAFE_TO_RETRY == {"ping", "status"}
    assert not protocol.SAFE_TO_RETRY & {"click", "type_text", "key_tap", "move_to"}


def test_canonical_key_normalizes_case_and_aliases() -> None:
    assert canonical_key("a") == "A"
    assert canonical_key("ctrl") == "LEFTCTRL"
    assert canonical_key("Shift") == "LEFTSHIFT"
    assert canonical_key("RIGHTALT") == "RIGHTALT"
    assert canonical_key("f5") == "F5"
    assert canonical_key("102ND") == "102ND"
    for bad in ("FOO", "", "CONTROL", "A B", "KEY_A", "esc ", None, 5):
        with pytest.raises(ValueError):
            canonical_key(bad)  # type: ignore[arg-type]


def test_button_names_are_exact() -> None:
    assert MOUSE_BUTTONS == ("left", "right", "middle")
    for name in MOUSE_BUTTONS:
        assert validate_button(name) == name
    for bad in ("LEFT", "Left", "thumb", "", None, 1):
        with pytest.raises(ValueError):
            validate_button(bad)  # type: ignore[arg-type]


def test_text_validation_rejects_untypable_characters_as_a_whole() -> None:
    assert validate_text("Hello, world!\n\t", max_length=32) == "Hello, world!\n\t"
    for bad in ("中文", "café", "line\r", "tab\x00", "\x7f", "\x1b", "emoji😀"):
        with pytest.raises(ValueError):
            validate_text(bad, max_length=128)
    with pytest.raises(ValueError):
        validate_text("x" * 11, max_length=10)
    with pytest.raises(ValueError):
        validate_text(b"bytes", max_length=10)  # type: ignore[arg-type]
    assert UnsupportedOperation is not ValueError
