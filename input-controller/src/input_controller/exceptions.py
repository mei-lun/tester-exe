"""输入控制器的异常类型。

提交动作时能立即判定的问题（参数非法、未 ARMED、队列满）直接抛异常；
动作进入执行阶段后的结果一律放在 ActionResult 里，由 raise_for_status() 或同步接口再转成异常。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .actions import ActionResult


class InputControllerError(Exception):
    """输入控制器错误基类。"""


class NotStartedError(InputControllerError):
    """控制器还没有 start()，或者已经 close()。"""


class ControllerDisarmed(InputControllerError):
    """控制器未 ARMED，动作没有进入队列。"""


class ControllerFaulted(InputControllerError):
    """控制器处于 FAULTED：桥接失联或命令结果无法确认，需要 close() 后重新 start()。"""


class DriverUnavailable(InputControllerError):
    """输入后端的设备不可用：HIDDriver 驱动没有安装、没有启动，或者运行中消失。

    默认的 SendInput 后端不依赖设备，不会抛这个异常。
    """


class QueueFull(InputControllerError):
    """动作队列已满。队列策略是 reject_new：立即拒绝，不阻塞、不静默丢弃。"""


class UnsupportedOperation(InputControllerError):
    """输入后端不支持的能力，例如滚轮。"""


class CoordinatesUnverified(InputControllerError):
    """绝对坐标在坐标语义、DPI 和显示布局通过测试之前不可用。"""


class BridgeProtocolError(InputControllerError):
    """bridge 的输出不符合协议：握手版本不对、响应 id 对不上、无法解析的行。"""

    def __init__(self, message: str, *, sent: bool = True) -> None:
        super().__init__(message)
        # sent 为 true 表示出错时已有请求交给 bridge，它可能已经执行。
        self.sent = sent


class BridgeResponseTimeout(BridgeProtocolError):
    """请求已经交给 bridge，但在期限内没有收到响应。结果未知，组件不会重发。"""


class BridgeProcessError(BridgeProtocolError):
    """bridge 进程无法启动、提前退出，或者管道断开。"""


class BridgeCallError(BridgeProtocolError):
    """bridge 对一条请求返回了 ok=false。

    code 是 bridge 的错误码，data 是错误对象里可选的附加数据（例如 released、typed）。
    """

    def __init__(self, code: str, message: str, data: dict | None = None) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.data = dict(data or {})


class ActionError(InputControllerError):
    """动作已经结束，但结果不是 COMPLETED。result 里有完整的结构化结果。"""

    def __init__(self, result: "ActionResult", message: str | None = None) -> None:
        detail = result.error_message or result.error_code or ""
        super().__init__(message or f"{result.op} {result.status.value}: {detail}")
        self.result = result

    @property
    def error_code(self) -> str | None:
        return self.result.error_code


class ActionRejected(ActionError):
    """动作被拒绝，确认没有发出任何输入。"""


class ActionFailed(ActionError):
    """动作执行失败；bridge 已报告是否确认释放。"""


class ActionDriverUnavailable(ActionFailed, DriverUnavailable):
    """动作因为输入后端的设备不可用而失败。既能按 ActionFailed 也能按 DriverUnavailable 捕获。"""


class ActionOutcomeUnknown(ActionError):
    """动作可能已经执行，但结果无法确认。调用方必须自行决定后续处理，组件不会重发。"""


class ActionTimeout(ActionOutcomeUnknown):
    """请求已发出，但在期限内没有收到响应。"""


class DriverStateUnknown(InputControllerError):
    """无法确认按键和按钮已经全部释放，设备状态必须当作未知处理。

    这不是某个动作的结果异常，而是控制器级的：disarm()、stop_and_release() 和 close()
    在释放得不到 bridge 确认时抛出。
    """
