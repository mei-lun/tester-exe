"""配置：加载、校验、持久化。

校验是严格的：类型不对、取值越界、未知配置项都报 ConfigError，不会悄悄退回默认值——
否则用户改了配置却没生效，很难察觉。Python 端的配置也不能突破 bridge 的硬上限。
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from . import protocol

COORDINATE_MODES = ("unverified", "desktop")
DISPLAYS = ("primary",)
QUEUE_POLICIES = ("reject_new",)


class ConfigError(ValueError):
    """配置内容无效。"""


@dataclass(frozen=True)
class BridgeConfig:
    executable: str = "bin/HIDDriverBridge.exe"  # 相对路径相对于配置文件所在目录
    startup_timeout_ms: int = 5000
    command_timeout_ms: int = 1500
    press_delay_ms: int = 30
    type_char_delay_ms: int = 30
    move_timeout_ms: int = 2000


@dataclass(frozen=True)
class InputConfig:
    queue_capacity: int = 64
    queue_policy: str = "reject_new"
    max_mouse_delta: int = 127
    max_text_length: int = 128
    max_key_hold_ms: int = 3000
    min_action_interval_ms: int = 80


@dataclass(frozen=True)
class CoordinateConfig:
    # unverified：move_to 和带坐标的 click 一律拒绝；坐标语义、DPI 和显示布局通过测试后才改成 desktop。
    mode: str = "unverified"
    display: str = "primary"
    dpi_aware: bool = True


@dataclass(frozen=True)
class LoggingConfig:
    record_text_payload: bool = False


@dataclass(frozen=True)
class ControllerConfig:
    bridge: BridgeConfig = BridgeConfig()
    input: InputConfig = InputConfig()
    coordinate: CoordinateConfig = CoordinateConfig()
    logging: LoggingConfig = LoggingConfig()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_SECTION_TYPES = {
    "bridge": BridgeConfig,
    "input": InputConfig,
    "coordinate": CoordinateConfig,
    "logging": LoggingConfig,
}


def _check_int(section: str, name: str, value: Any, minimum: int, maximum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{section}.{name} 必须是整数，实际是 {value!r}")
    if not minimum <= value <= maximum:
        raise ConfigError(f"{section}.{name} 必须在 {minimum}..{maximum} 之间，实际是 {value}")


def validate_config(config: ControllerConfig) -> None:
    """检查取值范围和各参数之间是否自洽；不合法时抛 ConfigError。"""
    bridge, inputs, coordinate, logging = config.bridge, config.input, config.coordinate, config.logging
    if not isinstance(bridge.executable, str) or not bridge.executable.strip():
        raise ConfigError("bridge.executable 必须是非空字符串")
    _check_int("bridge", "startup_timeout_ms", bridge.startup_timeout_ms, 200, 60000)
    _check_int("bridge", "command_timeout_ms", bridge.command_timeout_ms, 100, 60000)
    _check_int("bridge", "press_delay_ms", bridge.press_delay_ms, 0, protocol.HARD_MAX_DELAY_MS)
    _check_int("bridge", "type_char_delay_ms", bridge.type_char_delay_ms, 0, protocol.HARD_MAX_DELAY_MS)
    _check_int("bridge", "move_timeout_ms", bridge.move_timeout_ms, protocol.MIN_MOVE_TIMEOUT_MS, protocol.HARD_MAX_MOVE_TIMEOUT_MS)

    _check_int("input", "queue_capacity", inputs.queue_capacity, 1, 10000)
    if inputs.queue_policy not in QUEUE_POLICIES:
        raise ConfigError(f"input.queue_policy 只能是 {QUEUE_POLICIES}，实际是 {inputs.queue_policy!r}")
    _check_int("input", "max_mouse_delta", inputs.max_mouse_delta, 1, protocol.MAX_MOUSE_DELTA)
    _check_int("input", "max_text_length", inputs.max_text_length, 1, protocol.HARD_MAX_TEXT_LENGTH)
    _check_int("input", "max_key_hold_ms", inputs.max_key_hold_ms, bridge.press_delay_ms + 1, protocol.HARD_MAX_HOLD_MS)
    _check_int("input", "min_action_interval_ms", inputs.min_action_interval_ms, 0, 60000)

    if coordinate.mode not in COORDINATE_MODES:
        raise ConfigError(f"coordinate.mode 只能是 {COORDINATE_MODES}，实际是 {coordinate.mode!r}")
    if coordinate.display not in DISPLAYS:
        raise ConfigError(f"coordinate.display 只能是 {DISPLAYS}，实际是 {coordinate.display!r}")
    if coordinate.dpi_aware is not True:
        raise ConfigError("coordinate.dpi_aware 只能为 true：坐标一律按 Per-Monitor DPI 感知的物理像素处理")
    if not isinstance(logging.record_text_payload, bool):
        raise ConfigError("logging.record_text_payload 必须是布尔值")


def config_from_dict(data: Any) -> ControllerConfig:
    """由已解析的 JSON 对象构造配置，未知配置项和非法取值都报 ConfigError。"""
    if not isinstance(data, dict):
        raise ConfigError("配置必须是 JSON 对象")
    if unknown := sorted(set(data) - set(_SECTION_TYPES)):
        raise ConfigError(f"含有未知配置节：{', '.join(unknown)}")

    sections: dict[str, Any] = {}
    for name, cls in _SECTION_TYPES.items():
        raw = data.get(name)
        if raw is None:
            sections[name] = cls()
            continue
        if not isinstance(raw, dict):
            raise ConfigError(f"{name} 必须是对象")
        allowed = {item.name for item in fields(cls)} | ({"start_armed"} if name == "input" else set())
        if unknown := sorted(set(raw) - allowed):
            raise ConfigError(f"{name} 含有未知配置项：{', '.join(unknown)}")
        if name == "input" and "start_armed" in raw:
            # 组件默认 DISARMED，只能由调用方通过 arm() 显式启用；配置里不允许绕过这一点。
            if raw["start_armed"] is not False:
                raise ConfigError("input.start_armed 只能为 false：组件必须通过 arm() 显式启用")
            raw = {key: value for key, value in raw.items() if key != "start_armed"}
        sections[name] = cls(**raw)

    config = ControllerConfig(**sections)
    validate_config(config)
    return config


def default_base_dir() -> Path:
    """未从文件加载配置时，相对的可执行文件路径从这里算起。"""
    packaged = Path(__file__).resolve().parents[2] / "bin" / "HIDDriverBridge.exe"
    if packaged.is_file():
        return packaged.parent.parent
    return Path.cwd()


def resolve_executable(executable: str, base_dir: Path | None = None) -> Path:
    """把配置里的可执行文件路径解析成绝对路径。相对路径相对于 base_dir，默认是配置文件所在目录。"""
    path = Path(executable)
    if path.is_absolute():
        return path
    return (base_dir or default_base_dir()) / path


def load_config(path: str | os.PathLike[str]) -> ControllerConfig:
    """从 JSON 文件加载配置。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError as e:
        raise ConfigError(f"找不到配置文件：{path}") from e
    except ValueError as e:
        raise ConfigError(f"配置文件不是合法的 JSON：{path}（{e}）") from e
    return config_from_dict(data)


def save_config(config: ControllerConfig, path: str | os.PathLike[str]) -> None:
    """校验后原子写入配置文件：先写临时文件再替换，不会留下写了一半的配置。"""
    validate_config(config)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(config.to_dict(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
