"""动作与状态的数据结构。"""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from . import protocol
from .exceptions import (
    ActionDriverUnavailable,
    ActionFailed,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionTimeout,
)


class ActionStatus(enum.Enum):
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"  # 执行前被拒绝，确认没有发出任何输入
    FAILED = "FAILED"      # 执行中失败；bridge 已报告是否确认释放
    UNKNOWN = "UNKNOWN"    # 可能已经执行，但结果无法确认；组件不会重发


class ControllerState(enum.Enum):
    STOPPED = "STOPPED"
    CONNECTING = "CONNECTING"
    DISARMED = "DISARMED"
    ARMED = "ARMED"
    FAULTED = "FAULTED"


@dataclass(frozen=True)
class ActionResult:
    """一次动作的结构化结果。开始/结束时间都是 time.monotonic() 秒。"""

    action_id: str
    op: str
    status: ActionStatus
    request_id: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    started_at: float | None = None  # None 表示动作没有开始执行
    finished_at: float | None = None
    data: Mapping[str, Any] = field(default_factory=dict)

    @property
    def completed(self) -> bool:
        return self.status is ActionStatus.COMPLETED

    @property
    def duration(self) -> float | None:
        if self.started_at is None or self.finished_at is None:
            return None
        return self.finished_at - self.started_at

    def raise_for_status(self) -> "ActionResult":
        """结果不是 COMPLETED 时抛出对应的异常，返回自身。"""
        if self.completed:
            return self
        if self.status is ActionStatus.REJECTED:
            raise ActionRejected(self)
        if self.status is ActionStatus.FAILED:
            if self.error_code == "DRIVER_UNAVAILABLE":
                raise ActionDriverUnavailable(self)
            raise ActionFailed(self)
        if self.error_code == protocol.CODE_TIMEOUT:
            raise ActionTimeout(self)
        raise ActionOutcomeUnknown(self)


@dataclass(frozen=True)
class InputAction:
    """识别/策略层提交给动作队列的中间动作对象。

    kind 取 click / key_tap / type_text / move_to。坐标是 Windows 虚拟桌面的物理像素，
    deadline_monotonic 是 time.monotonic() 秒，超过之后动作不再执行。
    """

    action_id: str
    kind: str
    target_category: str | None = None
    screen_x: int | None = None
    screen_y: int | None = None
    key: str | None = None
    text: str | None = None
    deadline_monotonic: float | None = None


@dataclass(frozen=True)
class ControllerStatus:
    """控制器状态的不可变快照。"""

    state: ControllerState
    driver_connected: bool | None  # None 表示还没有完成握手
    armed: bool
    queue_depth: int
    in_flight: bool
    held_keys: tuple[str, ...]
    held_buttons: tuple[str, ...]
    last_error: str | None
    bridge_version: str | None
    capabilities: Mapping[str, bool]
    release_confirmed: bool  # False 表示设备上可能还有未释放的按键或按钮

    @property
    def stopped(self) -> bool:
        return self.state is ControllerState.STOPPED


def monotonic_deadline(seconds: float | None) -> float | None:
    """把相对秒数换算成 time.monotonic() 截止时间。"""
    return None if seconds is None else time.monotonic() + seconds
