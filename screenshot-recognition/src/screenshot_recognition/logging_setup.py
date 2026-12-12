"""日志：滚动文件 + 标准错误；界面日志经队列交给 Tk 主线程显示。

默认日志只记录耗时、丢帧数量、帧年龄、错误和匹配分数，不保存完整截图，也不记录任何凭据。

日志级别设在包日志器（screenshot_recognition）上，而不是根日志器：用户把级别调到 DEBUG
时只有本程序的调试信息会变多，第三方库不会跟着刷屏；第三方库的警告和错误照常输出。
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from queue import Queue

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
LOG_FILENAME = "app.log"
PACKAGE_LOGGER = "screenshot_recognition"

_configured_handlers: list[logging.Handler] = []


def setup_logging(
    log_dir: Path,
    *,
    level: int = logging.INFO,
    max_bytes: int = 1_000_000,
    backup_count: int = 3,
) -> Path:
    """配置日志：滚动文件 + 标准错误，输出到根日志器；级别设在包日志器上。返回日志文件路径。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / LOG_FILENAME
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    formatter = logging.Formatter(LOG_FORMAT)
    file_handler = RotatingFileHandler(
        path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    _configured_handlers[:] = [file_handler, stream_handler]
    set_log_level(level)
    return path


def set_log_level(level: int) -> None:
    """调整包日志器和 setup_logging 创建的处理器；不影响第三方库各自的日志级别。"""
    set_package_level(level)
    for handler in _configured_handlers:
        handler.setLevel(level)


def set_package_level(level: int) -> None:
    """只调整本程序日志器的级别。界面启动时用它让实际级别与日志级别选择框一致。"""
    logging.getLogger(PACKAGE_LOGGER).setLevel(level)


class QueueLogHandler(logging.Handler):
    """把格式化后的日志记录放进队列；Tk 控件只能在主线程操作，所以由界面线程取出显示。"""

    def __init__(self, queue: Queue) -> None:
        super().__init__()
        self.queue = queue
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"))

    def format(self, record: logging.LogRecord) -> str:
        # 本程序的日志省略日志器名（面板里一行能多显示一些内容）；第三方库的日志保留来源。
        text = super().format(record)
        if record.name == PACKAGE_LOGGER or record.name.startswith(PACKAGE_LOGGER + "."):
            return text
        return f"{text} [{record.name}]"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait((record.levelname, self.format(record)))
        except Exception:  # noqa: BLE001 - emit 失败按 logging 的约定交给 handleError
            self.handleError(record)
