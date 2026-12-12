"""测试夹具：跑得快的配置，以及假 bridge 的启动命令和请求日志。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from input_controller.config import BridgeConfig, ControllerConfig, CoordinateConfig, InputConfig
from input_controller.controller import InputController

FAKE_BRIDGE = Path(__file__).with_name("fake_bridge.py")


def fast_config(
    *, coordinate_mode: str = "unverified", queue_capacity: int = 64, min_action_interval_ms: int = 0
) -> ControllerConfig:
    """去掉敲击延迟、缩短超时的配置，让测试不必真的等待。"""
    return ControllerConfig(
        bridge=BridgeConfig(
            startup_timeout_ms=2000,
            command_timeout_ms=500,
            press_delay_ms=0,
            type_char_delay_ms=0,
            move_timeout_ms=200,
        ),
        input=InputConfig(queue_capacity=queue_capacity, min_action_interval_ms=min_action_interval_ms),
        coordinate=CoordinateConfig(mode=coordinate_mode),
    )


def fake_command(log: Path, *args: Any) -> list[str]:
    return [sys.executable, "-I", "-u", str(FAKE_BRIDGE), "--log", str(log), *[str(arg) for arg in args]]


def read_log(log: Path) -> list[dict[str, Any]]:
    """假 bridge 收到的请求，按到达顺序。"""
    if not log.exists():
        return []
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return [record for record in records if "op" in record]


def startup_record(log: Path) -> dict[str, Any]:
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return next(record for record in records if record.get("startup"))


def wait_until(condition: Callable[[], Any], timeout: float = 5.0) -> None:
    """轮询到条件成立；超时则失败。用于等待另一个线程或子进程完成某件事。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("等待的条件在 %.1f 秒内没有成立" % timeout)


@pytest.fixture
def make_controller(tmp_path: Path):
    """工厂：建一个连到假 bridge 的控制器。测试结束时统一关闭，避免留下子进程。"""
    created: list[InputController] = []

    def make(*bridge_args: Any, config: ControllerConfig | None = None, guard: Any = None) -> tuple[InputController, Path]:
        log = tmp_path / f"bridge-{len(created)}.log"
        controller = InputController(
            config or fast_config(), executable=fake_command(log, *bridge_args), guard=guard
        )
        created.append(controller)
        return controller, log

    yield make
    for controller in created:
        try:
            controller.close()
        except Exception:
            pass
