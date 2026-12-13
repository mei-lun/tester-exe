"""配置：默认值、严格校验、加载与持久化。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from screenshot_recognition import config as c
from screenshot_recognition.config import (
    MAX_INTERVAL_MS,
    MIN_INTERVAL_MS,
    AppConfig,
    ConfigError,
    default_config,
    load_config,
    parse_config,
    parse_interval_ms,
    save_config,
    with_interval,
)
from screenshot_recognition.window_capture import SUPPORTED_AREAS

ROOT = Path(__file__).resolve().parents[1]


def test_defaults_match_the_shipped_example_file():
    shipped = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    assert shipped == default_config().to_dict()


def test_default_backend_and_area_are_compatible():
    capture = default_config().capture
    assert capture.backend == "pillow_window" and capture.area in SUPPORTED_AREAS[capture.backend]
    assert parse_config(default_config().to_dict()) == default_config()


def test_missing_config_file_is_created_with_defaults(tmp_path):
    path = tmp_path / "data" / "config.json"
    config = load_config(path)
    assert config == default_config()
    assert json.loads(path.read_text(encoding="utf-8")) == default_config().to_dict()
    assert load_config(path) == config


def test_minimal_config_fills_in_defaults(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"capture": {"interval_ms": 500}}), encoding="utf-8")
    config = load_config(path)
    assert config.capture.interval_ms == 500
    assert config.capture.backend == default_config().capture.backend
    assert config.recognition == default_config().recognition


def test_valid_config_round_trips(tmp_path):
    path = tmp_path / "config.json"
    config = parse_config(
        {
            "target": {"process_name": "Game.exe"},
            "capture": {"backend": "print_window", "area": "window", "interval_ms": 1000, "expected_size": [1280, 720]},
            "recognition": {"default_threshold": 0.9, "nms_iou_threshold": 0.5, "preserve_color": False},
            "storage": {"root": "D:/captures", "save_source_screenshots": True},
        }
    )
    save_config(config, path)
    assert load_config(path) == config
    assert config.templates_dir == Path("D:/captures") / "templates"


def test_pid_and_name_can_be_configured_but_not_both():
    assert parse_config({"target": {"process_id": 4242}}).target.process_id == 4242
    assert parse_config({"target": {"process_name": "Game.exe"}}).target.process_name == "Game.exe"
    with pytest.raises(ConfigError, match="只能配置其中一个"):
        parse_config({"target": {"process_id": 4242, "process_name": "Game.exe"}})


def test_both_unset_means_no_target_yet():
    assert parse_config({}).target == default_config().target


@pytest.mark.parametrize(
    "data, fragment",
    [
        ([], "JSON 对象"),
        ({"extra": {}}, "未知的配置节"),
        ({"capture": []}, "JSON 对象"),
        ({"capture": {"typo": 1}}, "未知的配置项"),
        ({"capture": {"backend": "nope"}}, "capture.backend"),
        ({"capture": {"backend": "pillow_window", "area": "window"}}, "不支持 capture.area"),
        ({"capture": {"area": "whole"}}, "capture.area"),
        ({"capture": {"interval_ms": 0}}, "采样间隔"),
        ({"capture": {"interval_ms": MAX_INTERVAL_MS + 1}}, "采样间隔"),
        ({"capture": {"interval_ms": 250.5}}, "整数"),
        ({"capture": {"interval_ms": "250"}}, "整数"),
        ({"capture": {"interval_ms": True}}, "整数"),
        ({"capture": {"expected_size": [1280]}}, "width, height"),
        ({"capture": {"expected_size": [0, 720]}}, "正整数"),
        ({"capture": {"expected_size": "1280x720"}}, "width, height"),
        ({"capture": {"print_window_full_content": "yes"}}, "true 或 false"),
        ({"recognition": {"method": "TM_SQDIFF_NORMED"}}, "只支持 TM_CCOEFF_NORMED"),
        ({"recognition": {"default_threshold": 1.2}}, "default_threshold"),
        ({"recognition": {"default_threshold": -0.1}}, "default_threshold"),
        ({"recognition": {"default_threshold": True}}, "数字"),
        ({"recognition": {"nms_iou_threshold": 0}}, "nms_iou_threshold"),
        ({"recognition": {"preserve_color": 1}}, "true 或 false"),
        ({"pipeline": {"pending_frame_capacity": 2}}, "只支持 1"),
        ({"pipeline": {"pending_frame_capacity": True}}, "只支持 1"),
        ({"pipeline": {"drop_stale_frames": False}}, "只支持 true"),
        ({"storage": {"root": "  "}}, "不能为空"),
        ({"storage": {"save_source_screenshots": 1}}, "true 或 false"),
        ({"target": {"process_id": 0}}, "正整数"),
        ({"target": {"process_id": "12"}}, "int"),
        ({"target": {"process_id": True}}, "int"),
        ({"target": {"process_name": "  "}}, "不能为空"),
        ({"target": {"window_title_contains": 5}}, "str"),
    ],
)
def test_invalid_values_are_rejected_with_a_reason(data, fragment):
    with pytest.raises(ConfigError) as info:
        parse_config(data)
    assert fragment in str(info.value)


def test_broken_json_is_reported_not_replaced(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{ broken", encoding="utf-8")
    with pytest.raises(ConfigError, match="无法读取配置"):
        load_config(path)
    assert path.read_text(encoding="utf-8") == "{ broken", "无效配置不会被默认值覆盖"


@pytest.mark.parametrize("value", [MIN_INTERVAL_MS, 250, MAX_INTERVAL_MS])
def test_interval_bounds_are_inclusive(value):
    assert parse_interval_ms(value) == value
    assert with_interval(default_config(), value).capture.interval_ms == value


@pytest.mark.parametrize("value", [0, -5, MIN_INTERVAL_MS - 1, MAX_INTERVAL_MS + 1, 12.0, "12", None, True])
def test_invalid_interval_leaves_config_untouched(value):
    config = default_config()
    with pytest.raises(ConfigError):
        with_interval(config, value)
    assert config == default_config()


def test_templates_and_logs_live_under_storage_root():
    config = parse_config({"storage": {"root": "out"}})
    assert config.templates_dir == Path("out") / "templates"
    assert config.logs_dir == Path("out") / "logs"


def test_saved_file_is_indented_utf8(tmp_path):
    path = tmp_path / "config.json"
    save_config(default_config(), path)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("{\n  \"target\"")
    assert not list(tmp_path.glob("*.tmp"))
