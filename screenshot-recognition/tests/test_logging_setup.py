"""日志配置：文件与标准错误输出、级别设在包日志器上、界面面板的格式化。"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from queue import Queue

import pytest

from screenshot_recognition import logging_setup as ls

THIRD_PARTY = "third_party_module_used_by_tests"


@pytest.fixture
def clean_logging():
    """保存并恢复根日志器的处理器，以及各日志器的级别，避免影响其他测试。"""
    root = logging.getLogger()
    handlers_before = list(root.handlers)
    package = logging.getLogger(ls.PACKAGE_LOGGER)
    third = logging.getLogger(THIRD_PARTY)
    saved = (root.level, package.level, third.level)
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers_before:
        root.addHandler(handler)
    root.setLevel(saved[0])
    package.setLevel(saved[1])
    third.setLevel(saved[2])
    ls._configured_handlers.clear()


def read_log(path) -> str:
    for handler in ls._configured_handlers:
        handler.flush()
    return path.read_text(encoding="utf-8")


def test_setup_writes_a_rotating_file_and_reports_its_path(tmp_path, clean_logging):
    path = ls.setup_logging(tmp_path / "logs", level=logging.INFO)
    assert path == tmp_path / "logs" / ls.LOG_FILENAME
    root_handlers = logging.getLogger().handlers
    assert [type(handler) for handler in root_handlers] == [RotatingFileHandler, logging.StreamHandler]
    assert logging.getLogger(ls.PACKAGE_LOGGER).level == logging.INFO
    logging.getLogger(ls.PACKAGE_LOGGER + ".service").info("已加载 %d 张模板", 7)
    text = read_log(path)
    assert "INFO    screenshot_recognition.service: 已加载 7 张模板" in text
    assert ls.LOG_FILENAME in str(path)


def test_third_party_warnings_are_logged_but_not_their_debug_noise(tmp_path, clean_logging):
    path = ls.setup_logging(tmp_path / "logs", level=logging.DEBUG)
    third = logging.getLogger(THIRD_PARTY)
    third.debug("调试噪声")
    third.warning("第三方警告")
    text = read_log(path)
    assert "第三方警告" in text and THIRD_PARTY in text
    assert "调试噪声" not in text, "第三方库保持各自的默认级别（WARNING）"


def test_set_log_level_updates_package_and_handlers_not_the_root_logger(tmp_path, clean_logging):
    root_level = logging.getLogger().level
    ls.setup_logging(tmp_path / "logs", level=logging.INFO)
    ls.set_log_level(logging.DEBUG)
    assert logging.getLogger(ls.PACKAGE_LOGGER).level == logging.DEBUG
    assert all(handler.level == logging.DEBUG for handler in ls._configured_handlers)
    assert logging.getLogger().level == root_level
    assert logging.getLogger(THIRD_PARTY).level == logging.NOTSET


def test_set_package_level_leaves_file_handlers_alone(tmp_path, clean_logging):
    ls.setup_logging(tmp_path / "logs", level=logging.WARNING)
    ls.set_package_level(logging.DEBUG)
    assert logging.getLogger(ls.PACKAGE_LOGGER).level == logging.DEBUG
    assert all(handler.level == logging.WARNING for handler in ls._configured_handlers)


def test_setting_up_twice_does_not_duplicate_handlers(tmp_path, clean_logging):
    ls.setup_logging(tmp_path / "logs")
    ls.setup_logging(tmp_path / "logs")
    assert len(logging.getLogger().handlers) == 2
    assert len(ls._configured_handlers) == 2


def test_queue_handler_trims_own_logger_name_and_keeps_third_party_origin():
    queue: Queue = Queue()
    handler = ls.QueueLogHandler(queue)
    own = logging.LogRecord(ls.PACKAGE_LOGGER + ".service", logging.INFO, "x.py", 1, "帧 %d", (12,), None)
    other = logging.LogRecord(THIRD_PARTY, logging.WARNING, "y.py", 1, "出错了", (), None)
    handler.handle(own)
    handler.handle(other)
    _level, own_text = queue.get_nowait()
    _level, other_text = queue.get_nowait()
    assert own_text.endswith("INFO    帧 12")
    assert "screenshot_recognition" not in own_text
    assert other_text.endswith("WARNING 出错了 [" + THIRD_PARTY + "]")
