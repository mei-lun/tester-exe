"""输入控制组件：经一个桥接进程产生鼠标键盘输入。

默认后端用 Windows 自带的 SendInput，不依赖任何驱动；也可以选 HIDDriver 的虚拟 HID 设备（需要那台机器装了驱动）。
对外入口是 InputController（异步，返回 Future）和 SyncInputController（同步）。
组件启动后默认 DISARMED，必须由调用方显式 arm() 才会发出输入。
"""
from .actions import ActionStatus, ActionResult, ControllerState, ControllerStatus, InputAction
from .config import (
    BridgeConfig,
    ConfigError,
    ControllerConfig,
    CoordinateConfig,
    InputConfig,
    LoggingConfig,
    load_config,
    save_config,
)
from .controller import InputController, SyncInputController
from .coordinates import (
    AxisFit,
    CalibrationError,
    CaptureMapping,
    CoordinateError,
    OutOfCaptureError,
)
from .exceptions import (
    ActionDriverUnavailable,
    ActionError,
    ActionFailed,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionTimeout,
    BridgeCallError,
    BridgeProcessError,
    BridgeProtocolError,
    BridgeResponseTimeout,
    ControllerDisarmed,
    ControllerFaulted,
    CoordinatesUnverified,
    DriverStateUnknown,
    DriverUnavailable,
    InputControllerError,
    NotStartedError,
    QueueFull,
    UnsupportedOperation,
)

__version__ = "0.1.0"

__all__ = [
    "ActionDriverUnavailable",
    "ActionError",
    "ActionFailed",
    "ActionOutcomeUnknown",
    "ActionRejected",
    "ActionStatus",
    "ActionTimeout",
    "ActionResult",
    "AxisFit",
    "BridgeCallError",
    "BridgeConfig",
    "BridgeProcessError",
    "BridgeProtocolError",
    "BridgeResponseTimeout",
    "CalibrationError",
    "CaptureMapping",
    "ConfigError",
    "ControllerConfig",
    "ControllerDisarmed",
    "ControllerFaulted",
    "ControllerState",
    "ControllerStatus",
    "CoordinateConfig",
    "CoordinateError",
    "CoordinatesUnverified",
    "DriverStateUnknown",
    "DriverUnavailable",
    "InputAction",
    "InputConfig",
    "InputController",
    "InputControllerError",
    "LoggingConfig",
    "NotStartedError",
    "OutOfCaptureError",
    "QueueFull",
    "SyncInputController",
    "UnsupportedOperation",
    "load_config",
    "save_config",
]
