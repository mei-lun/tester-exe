"""配置：加载、校验、持久化。

配置保存在本地 config.json。校验是严格的：类型不对、取值越界、未知配置项都报 ConfigError，
不会悄悄退回默认值——否则用户改了配置却没生效，很难察觉。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from .matcher import METHOD_NAME
from .template_store import save_json_atomic
from .window_capture import AREAS, BACKENDS, SUPPORTED_AREAS

DEFAULT_CONFIG_PATH = Path("data") / "config.json"

# 采样间隔的取值范围。下限按本机实测的单次截图耗时（几毫秒到三十多毫秒）留出余量；
# 在目标机器上如需更细的间隔，先实测再调整这里。
MIN_INTERVAL_MS = 10
MAX_INTERVAL_MS = 60000


class ConfigError(ValueError):
    """配置内容无效。"""


@dataclass(frozen=True)
class TargetConfig:
    process_id: int | None = None
    process_name: str | None = None
    window_title_contains: str = ""


@dataclass(frozen=True)
class CaptureConfig:
    backend: str = "pillow_window"
    area: str = "client"
    interval_ms: int = 250
    expected_size: tuple[int, int] | None = None  # None 表示以运行中第一帧的尺寸为基准
    # PrintWindow 是否带 PW_RENDERFULLCONTENT 标志（请求绘制 DWM 合成/硬件加速内容）。
    print_window_full_content: bool = True


@dataclass(frozen=True)
class RecognitionConfig:
    method: str = METHOD_NAME
    default_threshold: float = 0.86
    nms_iou_threshold: float = 0.35
    preserve_color: bool = True


@dataclass(frozen=True)
class PipelineConfig:
    pending_frame_capacity: int = 1
    drop_stale_frames: bool = True


@dataclass(frozen=True)
class StorageConfig:
    root: str = "data"
    save_source_screenshots: bool = False


@dataclass(frozen=True)
class AppConfig:
    target: TargetConfig = TargetConfig()
    capture: CaptureConfig = CaptureConfig()
    recognition: RecognitionConfig = RecognitionConfig()
    pipeline: PipelineConfig = PipelineConfig()
    storage: StorageConfig = StorageConfig()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["capture"]["expected_size"] = (
            None if self.capture.expected_size is None else list(self.capture.expected_size)
        )
        return data

    @property
    def templates_dir(self) -> Path:
        """相对路径的 storage.root 以当前工作目录为基准。"""
        return Path(self.storage.root) / "templates"

    @property
    def logs_dir(self) -> Path:
        return Path(self.storage.root) / "logs"


def default_config() -> AppConfig:
    """程序内置的默认配置；必须与项目根目录的 config.example.json 保持一致。"""
    return AppConfig()


# ---------- 校验辅助 ----------

def _section(data: Any, name: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ConfigError("配置文件的顶层必须是 JSON 对象")
    if name not in data:
        return {}
    value = data[name]
    if not isinstance(value, dict):
        raise ConfigError(f"{name} 必须是 JSON 对象")
    unknown = set(value) - allowed
    if unknown:
        raise ConfigError(f"{name} 含有未知的配置项: {sorted(unknown)}")
    return value


def _typed(section: dict[str, Any], key: str, name: str, types: tuple[type, ...]) -> Any:
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, types):
        expected = " / ".join(t.__name__ for t in types)
        raise ConfigError(f"{name} 必须是 {expected}，实际为 {value!r}")
    return value


def _bool(section: dict[str, Any], key: str, name: str, default: bool) -> bool:
    if key not in section:
        return default
    value = section[key]
    if not isinstance(value, bool):
        raise ConfigError(f"{name} 必须是 true 或 false，实际为 {value!r}")
    return value


def _number(section: dict[str, Any], key: str, name: str, default: float, low: float, high: float, *, low_open: bool = False) -> float:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} 必须是数字，实际为 {value!r}")
    value = float(value)
    inside = low < value <= high if low_open else low <= value <= high
    if not inside:
        bracket = "(" if low_open else "["
        raise ConfigError(f"{name} 必须在 {bracket}{low}, {high}] 之间，实际为 {value!r}")
    return value


def _string(section: dict[str, Any], key: str, name: str, default: str, *, allow_empty: bool = True) -> str:
    if key not in section or section[key] is None:
        return default
    value = _typed(section, key, name, (str,))
    if not allow_empty and not value.strip():
        raise ConfigError(f"{name} 不能为空字符串")
    return value


def _choice(section: dict[str, Any], key: str, name: str, default: str, allowed: tuple[str, ...]) -> str:
    value = _string(section, key, name, default)
    if value not in allowed:
        raise ConfigError(f"{name} 必须是 {list(allowed)} 之一，实际为 {value!r}")
    return value


def _size_pair(section: dict[str, Any], key: str, name: str) -> tuple[int, int] | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if not isinstance(value, list) or len(value) != 2:
        raise ConfigError(f"{name} 必须是 [width, height] 或 null，实际为 {value!r}")
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            raise ConfigError(f"{name} 的宽和高必须是正整数，实际为 {value!r}")
    return int(value[0]), int(value[1])


def parse_interval_ms(value: Any) -> int:
    """校验采样间隔（毫秒）：必须是支持范围内的整数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"采样间隔必须是整数毫秒，实际为 {value!r}")
    if not MIN_INTERVAL_MS <= value <= MAX_INTERVAL_MS:
        raise ConfigError(
            f"采样间隔必须在 {MIN_INTERVAL_MS}..{MAX_INTERVAL_MS} 毫秒之间，实际为 {value!r}"
        )
    return value


def parse_config(data: Any) -> AppConfig:
    """把已解析的 JSON 对象校验并转换成 AppConfig；任何无效值都抛 ConfigError。"""
    if not isinstance(data, dict):
        raise ConfigError("配置文件的顶层必须是 JSON 对象")
    unknown = set(data) - {"target", "capture", "recognition", "pipeline", "storage"}
    if unknown:
        raise ConfigError(f"配置文件含有未知的配置节: {sorted(unknown)}")

    target = _section(data, "target", {"process_id", "process_name", "window_title_contains"})
    process_id = None
    if target.get("process_id") is not None:
        process_id = _typed(target, "process_id", "target.process_id", (int,))
        if process_id <= 0:
            raise ConfigError(f"target.process_id 必须是正整数，实际为 {process_id!r}")
    process_name = None
    if target.get("process_name") is not None:
        process_name = _string(target, "process_name", "target.process_name", "", allow_empty=False).strip()
    if process_id is not None and process_name is not None:
        raise ConfigError("target.process_id 与 target.process_name 只能配置其中一个")

    capture = _section(
        data, "capture",
        {"backend", "area", "interval_ms", "expected_size", "print_window_full_content"},
    )
    backend = _choice(capture, "backend", "capture.backend", default_config().capture.backend, BACKENDS)
    area = _choice(capture, "area", "capture.area", default_config().capture.area, AREAS)
    if area not in SUPPORTED_AREAS[backend]:
        raise ConfigError(
            f"capture.backend={backend} 不支持 capture.area={area}，"
            f"可选: {', '.join(SUPPORTED_AREAS[backend])}"
        )
    interval = parse_interval_ms(capture.get("interval_ms", default_config().capture.interval_ms))

    recognition = _section(
        data, "recognition",
        {"method", "default_threshold", "nms_iou_threshold", "preserve_color"},
    )
    method = _string(recognition, "method", "recognition.method", METHOD_NAME)
    if method != METHOD_NAME:
        raise ConfigError(f"recognition.method 首版只支持 {METHOD_NAME}，实际为 {method!r}")
    defaults = default_config().recognition

    pipeline = _section(data, "pipeline", {"pending_frame_capacity", "drop_stale_frames"})
    capacity = pipeline.get("pending_frame_capacity", 1)
    if isinstance(capacity, bool) or capacity != 1:
        raise ConfigError("pipeline.pending_frame_capacity 首版只支持 1")
    if not _bool(pipeline, "drop_stale_frames", "pipeline.drop_stale_frames", True):
        raise ConfigError("pipeline.drop_stale_frames 首版只支持 true")

    storage = _section(data, "storage", {"root", "save_source_screenshots"})

    return AppConfig(
        target=TargetConfig(
            process_id=process_id,
            process_name=process_name,
            window_title_contains=_string(target, "window_title_contains", "target.window_title_contains", ""),
        ),
        capture=CaptureConfig(
            backend=backend,
            area=area,
            interval_ms=interval,
            expected_size=_size_pair(capture, "expected_size", "capture.expected_size"),
            print_window_full_content=_bool(
                capture, "print_window_full_content", "capture.print_window_full_content",
                default_config().capture.print_window_full_content,
            ),
        ),
        recognition=RecognitionConfig(
            method=method,
            default_threshold=_number(
                recognition, "default_threshold", "recognition.default_threshold",
                defaults.default_threshold, 0.0, 1.0,
            ),
            nms_iou_threshold=_number(
                recognition, "nms_iou_threshold", "recognition.nms_iou_threshold",
                defaults.nms_iou_threshold, 0.0, 1.0, low_open=True,
            ),
            preserve_color=_bool(
                recognition, "preserve_color", "recognition.preserve_color", defaults.preserve_color
            ),
        ),
        pipeline=PipelineConfig(pending_frame_capacity=1, drop_stale_frames=True),
        storage=StorageConfig(
            root=_string(storage, "root", "storage.root", default_config().storage.root, allow_empty=False).strip(),
            save_source_screenshots=_bool(
                storage, "save_source_screenshots", "storage.save_source_screenshots", False
            ),
        ),
    )


def load_config(path: Path | str = DEFAULT_CONFIG_PATH) -> AppConfig:
    """读取并校验配置；文件不存在时写入默认配置。

    JSON 语法错误抛 ConfigError，无效值抛 ConfigError——都不会退回默认值。
    """
    path = Path(path)
    if not path.exists():
        config = default_config()
        save_config(config, path)
        return config
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"无法读取配置 {path}: {exc}") from exc
    return parse_config(data)


def save_config(config: AppConfig, path: Path | str = DEFAULT_CONFIG_PATH) -> None:
    """原子写入配置；写入失败时保留旧文件并把异常抛给调用方。"""
    save_json_atomic(Path(path), config.to_dict())


def with_interval(config: AppConfig, interval_ms: Any) -> AppConfig:
    """返回采样间隔更新后的配置副本；间隔无效时抛 ConfigError，原配置不变。"""
    return replace(config, capture=replace(config.capture, interval_ms=parse_interval_ms(interval_ms)))
