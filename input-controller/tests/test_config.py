"""配置：加载、校验、持久化。"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from input_controller.config import (
    ConfigError,
    ControllerConfig,
    config_from_dict,
    load_config,
    resolve_executable,
    save_config,
    validate_config,
)

FULL_DOCUMENT = {
    "bridge": {
        "executable": "bin/HIDDriverBridge.exe",
        "startup_timeout_ms": 5000,
        "command_timeout_ms": 1500,
        "press_delay_ms": 30,
        "type_char_delay_ms": 30,
        "move_timeout_ms": 2000,
    },
    "input": {
        "start_armed": False,
        "queue_capacity": 64,
        "queue_policy": "reject_new",
        "max_mouse_delta": 127,
        "max_text_length": 128,
        "max_key_hold_ms": 3000,
        "min_action_interval_ms": 80,
    },
    "coordinate": {"mode": "unverified", "display": "primary", "dpi_aware": True},
    "logging": {"record_text_payload": False},
}


def test_default_config_is_valid() -> None:
    validate_config(ControllerConfig())
    assert config_from_dict({}) == ControllerConfig()
    assert ControllerConfig().coordinate.mode == "unverified"


def test_full_document_round_trips(tmp_path: Path) -> None:
    config = config_from_dict(FULL_DOCUMENT)
    assert config.input.max_text_length == 128
    path = tmp_path / "config.json"
    save_config(config, path)
    assert load_config(path) == config
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "start_armed" not in saved["input"]  # 写出的是规范形式
    expected = {**FULL_DOCUMENT, "input": {k: v for k, v in FULL_DOCUMENT["input"].items() if k != "start_armed"}}
    assert saved == expected
    assert [item.name for item in tmp_path.iterdir()] == ["config.json"]  # 不留临时文件


def test_example_config_is_valid() -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.json"
    config = load_config(example)
    assert config == ControllerConfig()
    assert config.coordinate.mode == "unverified"
    assert config.input.max_text_length == 128


def test_sections_may_be_omitted() -> None:
    config = config_from_dict({"input": {"max_text_length": 32}})
    assert config.input.max_text_length == 32
    assert config.bridge == ControllerConfig().bridge


@pytest.mark.parametrize(
    "section, name, value",
    [
        ("bridge", "startup_timeout_ms", 10),
        ("bridge", "command_timeout_ms", 0),
        ("bridge", "press_delay_ms", 1001),
        ("bridge", "press_delay_ms", -1),
        ("bridge", "move_timeout_ms", 5),
        ("bridge", "move_timeout_ms", 30001),
        ("bridge", "executable", "  "),
        ("input", "queue_capacity", 0),
        ("input", "queue_policy", "drop_oldest"),
        ("input", "max_mouse_delta", 128),
        ("input", "max_mouse_delta", 0),
        ("input", "max_text_length", 257),
        ("input", "max_key_hold_ms", 60001),
        ("input", "max_key_hold_ms", True),
        ("input", "min_action_interval_ms", 60001),
        ("coordinate", "mode", "absolute"),
        ("coordinate", "display", "virtual"),
        ("coordinate", "dpi_aware", False),
        ("logging", "record_text_payload", "yes"),
    ],
)
def test_out_of_range_or_mistyped_values_are_rejected(section: str, name: str, value: object) -> None:
    document = {section: {name: value}}
    with pytest.raises(ConfigError, match=f"{section}\\.{name}"):
        config_from_dict(document)


def test_unknown_sections_and_keys_are_rejected() -> None:
    with pytest.raises(ConfigError, match="未知配置节"):
        config_from_dict({"driver": {}})
    with pytest.raises(ConfigError, match="未知配置项"):
        config_from_dict({"input": {"speed": 1}})
    with pytest.raises(ConfigError):
        config_from_dict({"input": []})
    with pytest.raises(ConfigError):
        config_from_dict([])


def test_component_can_never_start_armed_from_config() -> None:
    for value in (True, "false", 0):
        with pytest.raises(ConfigError, match="start_armed"):
            config_from_dict({"input": {"start_armed": value}})
    assert "start_armed" not in {field.name for field in dataclasses.fields(ControllerConfig().input.__class__)}


def test_hold_must_outlast_the_press_delay() -> None:
    with pytest.raises(ConfigError, match="max_key_hold_ms"):
        config_from_dict({"bridge": {"press_delay_ms": 500}, "input": {"max_key_hold_ms": 500}})
    config_from_dict({"bridge": {"press_delay_ms": 500}, "input": {"max_key_hold_ms": 501}})


def test_bad_files_are_reported(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="找不到配置文件"):
        load_config(tmp_path / "absent.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="不是合法的 JSON"):
        load_config(broken)


def test_save_refuses_to_write_an_invalid_config(tmp_path: Path) -> None:
    config = dataclasses.replace(ControllerConfig(), input=dataclasses.replace(
        ControllerConfig().input, max_mouse_delta=9999
    ))
    with pytest.raises(ConfigError):
        save_config(config, tmp_path / "config.json")
    assert not (tmp_path / "config.json").exists()


def test_relative_executable_resolves_against_the_base_directory(tmp_path: Path) -> None:
    assert resolve_executable("bin/HIDDriverBridge.exe", tmp_path) == tmp_path / "bin" / "HIDDriverBridge.exe"
    absolute = tmp_path / "bridge.exe"
    assert resolve_executable(str(absolute), tmp_path) == absolute
