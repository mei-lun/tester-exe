"""InputController：对外的高层输入 API、唯一的动作队列、状态机和安全停止。

本组件只负责校验和执行，不做视觉决策，也没有界面。所有动作进入同一个有界队列串行执行；
组件启动后默认 DISARMED，调用方必须显式 arm() 才会发出输入。
"""
from __future__ import annotations

import concurrent.futures
import dataclasses
import itertools
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import protocol
from .actions import ActionStatus, ActionResult, ControllerState, ControllerStatus, InputAction
from .bridge_client import HidBridgeClient
from .config import ControllerConfig, resolve_executable, validate_config
from .exceptions import (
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
from .keys import KEY_USAGE, KEY_MODIFIER, MOUSE_BUTTONS, canonical_key, validate_button, validate_text

_log = logging.getLogger("input_controller")

ActionResultFuture = concurrent.futures.Future[ActionResult]
Guard = Callable[[InputAction], bool]
StatusCallback = Callable[[ControllerStatus], None]

# 队列线程的轮询周期，决定 close()/stop_and_release() 多快注意到状态变化。
_WORKER_POLL_SECONDS = 0.05
_WORKER_JOIN_SECONDS = 5.0
# guard 是只读检查，正常应在毫秒级返回；超过这个时长说明它在做不该做的事。
_SLOW_GUARD_SECONDS = 0.5
# bridge 侧取消一次移动之后留给设备调用返回的时间（见 bridge_core.cpp 的 kMoveCancelGrace）。
_MOVE_CANCEL_GRACE_SECONDS = 0.6
_BRIDGE_FAILURES = (BridgeResponseTimeout, BridgeProcessError, BridgeProtocolError)
# 长按和释放动作：op → 记录在哪个集合里。
_KEY_HOLD_OPS = frozenset({"key_down", "key_up"})
_BUTTON_HOLD_OPS = frozenset({"button_down", "button_up"})


@dataclasses.dataclass
class _Request:
    """一条已通过参数校验、等待入队的动作。"""

    action_id: str
    op: str
    kind: str  # InputAction.kind
    args: dict[str, Any]
    label: str  # 写日志用，不含文本内容
    extra_timeout: float = 0.0  # 在 command_timeout 之上追加的等待时间
    deadline: float | None = None
    target_category: str | None = None
    x: int | None = None
    y: int | None = None
    key: str | None = None
    text: str | None = None
    hold_name: str | None = None  # 长按/释放动作涉及的键或按钮


@dataclasses.dataclass
class _Queued:
    future: ActionResultFuture
    action: InputAction
    request: _Request
    timeout: float  # 等待 bridge 响应的秒数


def _int32(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数，实际是 {type(value).__name__}")
    if not -(2**31) <= value < 2**31:
        raise ValueError(f"{name} 超出 32 位整数范围：{value}")
    return value


def _expired(deadline: float | None, now: float) -> bool:
    return deadline is not None and now >= deadline


def _rejected(request: _Request, code: str, message: str, started_at: float | None = None) -> ActionResult:
    finished = time.monotonic() if started_at is not None else None
    return ActionResult(
        action_id=request.action_id,
        op=request.op,
        status=ActionStatus.REJECTED,
        error_code=code,
        error_message=message,
        started_at=started_at,
        finished_at=finished,
    )


def _reject_code_for(error: Exception) -> str:
    if isinstance(error, UnsupportedOperation):
        return "UNSUPPORTED_OPERATION"
    if isinstance(error, CoordinatesUnverified):
        return "COORDINATES_UNVERIFIED"
    return "INVALID_ARGUMENT"


class InputController:
    """HID 输入控制器。一个实例对应一个 HIDDriverBridge 进程。

    动作方法返回 Future[ActionResult]；需要阻塞到结果时用 SyncInputController。
    本类的所有公开方法都可以从任意线程调用。
    """

    def __init__(
        self,
        config: ControllerConfig | None = None,
        *,
        executable: str | Path | Sequence[str] | None = None,
        base_dir: Path | None = None,
        guard: Guard | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        """config 为 None 时使用默认配置。

        executable 可以覆盖 bridge 的启动命令：字符串或 Path 表示可执行文件路径，
        序列表示完整命令行（测试时用来启动假 bridge）。相对路径相对于 base_dir，
        默认是组件目录下的 bin/。guard 是可选的执行前检查：收到动作描述，返回 False 就拒绝
        该动作。它只做只读检查，必须很快返回，不能执行动作，也不能等待人工交互。
        """
        self._config: ControllerConfig = config if config is not None else ControllerConfig()
        validate_config(self._config)
        if executable is None:
            self._command = [str(resolve_executable(self._config.bridge.executable, base_dir))]
        elif isinstance(executable, (str, Path)):
            self._command = [str(resolve_executable(str(executable), base_dir))]
        else:
            self._command = [str(part) for part in executable]
        self._guard = guard
        self._log = logger or _log
        self._lock = threading.RLock()
        self._state = ControllerState.STOPPED
        self._closed = True
        self._client: HidBridgeClient | None = None
        self._driver_connected: bool | None = None
        self._last_error: str | None = None
        self._release_confirmed = True
        self._held_keys: set[str] = set()
        self._held_buttons: set[str] = set()
        self._queue: queue.Queue[_Queued] | None = None
        self._worker: threading.Thread | None = None
        self._in_flight = False
        self._bridge_version: str | None = None
        self._capabilities: dict[str, bool] = {}
        self._limits: dict[str, int] = {}
        self._subscribers: list[StatusCallback] = []
        self._counter = itertools.count(1)
        self._last_started = 0.0

    def __enter__(self) -> "InputController":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        # with 块里已经有异常在传播时，释放失败只记日志，不覆盖原始异常。
        if exc_type is None:
            self.close()
        else:
            self._close_quietly()

    def __del__(self) -> None:
        self._close_quietly()

    # ---- 生命周期 ----
    def start(self) -> ControllerStatus:
        """启动 bridge 并完成握手。成功后处于 DISARMED；失败时进入 FAULTED 并抛出异常。"""
        bridge = self._config.bridge
        with self._lock:
            if self._client is not None or self._state is not ControllerState.STOPPED:
                raise InputControllerError(
                    f"控制器当前是 {self._state.value}，不能再次 start()；需要先 close()"
                )
            self._reset_session_locked()
            self._state = ControllerState.CONNECTING
            self._closed = False
        self._notify()

        client = HidBridgeClient(
            self._bridge_command(),
            startup_timeout=bridge.startup_timeout_ms / 1000,
            command_timeout=bridge.command_timeout_ms / 1000,
            on_event=self._on_bridge_event,
        )
        try:
            ready = client.start()
        except Exception as e:
            client.close()
            with self._lock:
                self._state = ControllerState.FAULTED
                self._last_error = f"bridge 启动失败：{e}"
                self._closed = True
            self._notify()
            raise
        with self._lock:
            self._client = client
            self._bridge_version = ready.bridge_version
            self._capabilities = dict(ready.capabilities)
            self._limits = dict(ready.limits)
            self._driver_connected = ready.driver_connected
            # 连接成功不等于启用输入：状态是 DISARMED，驱动连接成功也不会自动开始发输入。
            self._state = ControllerState.DISARMED
            self._last_error = (
                None if ready.driver_connected else "DRIVER_UNAVAILABLE: HIDDriver 设备不可用，arm() 会被拒绝"
            )
            self._queue = queue.Queue(maxsize=self._config.input.queue_capacity)
            worker = threading.Thread(
                target=self._worker_loop, args=(self._queue,), name="hidinput-worker", daemon=True
            )
            self._worker = worker
        worker.start()
        self._log.info(
            "bridge 已启动：version=%s driver_connected=%s", ready.bridge_version, ready.driver_connected
        )
        return self.status()

    def arm(self) -> None:
        """显式启用输入。驱动不可用时抛 DriverUnavailable，控制器保持 DISARMED。"""
        with self._lock:
            self._require_usable_locked()
            client = self._client
            if self._state is ControllerState.ARMED:
                return
        try:
            client.call("arm", timeout=self._control_timeout())
        except BridgeCallError as e:
            if e.code == "DRIVER_UNAVAILABLE":
                with self._lock:
                    self._driver_connected = False
                    self._last_error = f"DRIVER_UNAVAILABLE: {e.message}"
                self._notify()
                raise DriverUnavailable(f"输入后端的设备不可用，无法 arm：{e.message}") from None
            self._fault(f"arm 被拒绝：{e}")
            raise
        except _BRIDGE_FAILURES as e:
            # arm 是否生效无法确认：进入 FAULTED，由调用方 stop_and_release() 或 close()。
            self._fault(f"arm 结果未知：{e}")
            raise
        with self._lock:
            if self._closed or self._client is not client:
                raise NotStartedError("arm() 期间控制器已被关闭")
            self._state = ControllerState.ARMED
            self._driver_connected = True
            self._last_error = None
            self._release_confirmed = True
        self._notify()

    def disarm(self) -> None:
        """立即拒绝后续动作，并让 bridge 释放全部按键和按钮。

        已经是 DISARMED 时什么都不做。释放无法确认时抛 DriverStateUnknown。
        正在执行的动作会先跑完（最长为该动作的超时时间）。
        """
        with self._lock:
            self._require_usable_locked()
            client = self._client
            if self._state is not ControllerState.ARMED:
                return
            self._state = ControllerState.DISARMED
            self._drop_queued_locked()
        self._notify()
        try:
            result = client.call("disarm", timeout=self._control_timeout())
        except BridgeCallError as e:
            self._fault(f"disarm 被拒绝：{e}")
            raise
        except _BRIDGE_FAILURES as e:
            self._fault(f"disarm 结果未知：{e}")
            raise
        released = self._release_result(result)
        self._apply_release(released)
        if not released:
            raise DriverStateUnknown("disarm 之后无法确认按键和鼠标键已经全部释放")

    def stop_and_release(self) -> None:
        """程序化急停：暂停队列、取消尚未开始的动作、发送 disarm 和 release_all。

        正在执行的动作无法安全打断，会等它结束或超时。释放无法确认时抛 DriverStateUnknown，
        调用方必须把设备状态当作未知处理。不弹出任何界面。
        """
        with self._lock:
            if self._state is ControllerState.STOPPED:
                return
            client = self._client
            was_armed = self._state is ControllerState.ARMED
            if was_armed:
                self._state = ControllerState.DISARMED
            self._drop_queued_locked()
        self._notify()
        released, problem = self._release_via_bridge(client, disarm_first=was_armed)
        self._apply_release(released)
        if not released:
            raise DriverStateUnknown(
                "无法确认按键和鼠标键已经全部释放" + (f"：{problem}" if problem else "")
            ) from problem

    def close(self) -> None:
        """释放全部输入并退出 bridge。

        顺序：停止接收新动作 → 取消尚未执行的动作 → release_all → shutdown → 等待子进程退出。
        清理总是会被完成；释放无法确认时在最后抛 DriverStateUnknown。不弹出任何界面。
        """
        with self._lock:
            if self._state is ControllerState.STOPPED and self._client is None:
                return
            self._closed = True
            client, worker = self._client, self._worker
            self._drop_queued_locked()
        self._notify()
        released, problem = True, None
        if client is not None:
            released, problem = self._shutdown_bridge(client)
        if worker is not None:
            worker.join(timeout=_WORKER_JOIN_SECONDS)
            if worker.is_alive():
                self._log.warning("动作队列线程没有在 %.0f 秒内退出", _WORKER_JOIN_SECONDS)
        with self._lock:
            self._client = None
            self._worker = None
            self._queue = None
            self._bridge_version = None
            self._capabilities = {}
            self._limits = {}
            self._state = ControllerState.STOPPED
            self._driver_connected = None
            self._held_keys.clear()
            self._held_buttons.clear()
            self._in_flight = False
            self._release_confirmed = released
            if problem is not None and not released:
                self._last_error = str(problem)
        self._notify()
        if not released:
            raise DriverStateUnknown(
                "关闭时无法确认按键和鼠标键已经全部释放" + (f"：{problem}" if problem else "")
            ) from problem

    def _close_quietly(self) -> None:
        try:
            self.close()
        except DriverStateUnknown as e:
            self._log.warning("%s", e)
        except Exception:
            self._log.exception("关闭输入控制器失败")

    # ---- 状态 ----
    @property
    def limits(self) -> dict[str, int]:
        """bridge 实际生效的限制（完成握手之后才有内容）。"""
        with self._lock:
            return dict(self._limits)

    def status(self) -> ControllerStatus:
        """返回状态快照。这是本地缓存，不访问 bridge。"""
        with self._lock:
            return self._snapshot_locked()

    def refresh_status(self) -> ControllerStatus:
        """向 bridge 查询状态并以它为准更新本地快照（按住的键、驱动连接、arm 状态）。"""
        with self._lock:
            self._require_usable_locked()
            client = self._client
        try:
            result = client.call("status", timeout=self._control_timeout())
        except BridgeCallError as e:
            self._fault(f"status 被拒绝：{e}")
            raise BridgeProtocolError(str(e)) from None
        except _BRIDGE_FAILURES as e:
            self._fault(str(e))
            raise
        with self._lock:
            if not self._closed:
                self._driver_connected = bool(result.get("connected"))
                self._held_keys = self._canonical_keys(result.get("held_keys"))
                self._held_buttons = {
                    name for name in result.get("held_buttons", ()) if name in MOUSE_BUTTONS
                }
                # bridge 的看门狗或故障处理可能已经解除了 arm，以 bridge 为准。
                if self._state is ControllerState.ARMED and not result.get("armed"):
                    self._state = ControllerState.DISARMED
                    self._drop_queued_locked()
                    self._last_error = "NOT_ARMED: bridge 已不再接受输入"
        self._notify()
        return self.status()

    def subscribe(self, callback: StatusCallback) -> Callable[[], None]:
        """订阅状态变化，返回取消订阅的函数。回调在改变状态的线程里同步调用，必须很快返回。"""
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    # ---- 动作 API：全部返回 Future[ActionResult] ----
    def submit(self, action: InputAction) -> ActionResultFuture:
        """把识别/策略层构造的 InputAction 提交到动作队列。

        动作来自运行时数据，内容不合法时返回一个已经是 REJECTED 的 Future；
        控制器状态不对或队列已满时直接抛异常。
        """
        with self._lock:
            self._require_armed_locked()
        try:
            if not isinstance(action, InputAction):
                raise ValueError(f"action 必须是 InputAction，实际是 {type(action).__name__}")
            request = self._plan_action(action)
            request.action_id = action.action_id  # 运行时动作保留调用方的编号
        except (ValueError, UnsupportedOperation, CoordinatesUnverified) as e:
            future: ActionResultFuture = concurrent.futures.Future()
            future.set_result(
                ActionResult(
                    action_id=str(getattr(action, "action_id", "")),
                    op=str(getattr(action, "kind", "")),
                    status=ActionStatus.REJECTED,
                    error_code=_reject_code_for(e),
                    error_message=str(e),
                )
            )
            return future
        return self._enqueue(request)

    def move_relative(self, dx: int, dy: int) -> ActionResultFuture:
        """发送一次相对位移。dx、dy 各自限定在 [-max_mouse_delta, max_mouse_delta]。

        位移会经过 Windows 的指针速度和加速设置，实际移动多少像素取决于系统设置。
        默认的 SendInput 后端的单位是像素；HIDDriver 后端的单位是 HID 计数。
        """
        limit = self._config.input.max_mouse_delta
        for name, value in (("dx", dx), ("dy", dy)):
            _int32(value, name)
            if not -limit <= value <= limit:
                raise ValueError(f"{name} 必须在 [-{limit}, {limit}] 内，实际是 {value}")
        return self._enqueue(
            self._request("move_relative", {"dx": dx, "dy": dy}, f"move_relative dx={dx} dy={dy}")
        )

    def move_to(self, x: int, y: int, coordinate_space: str = "desktop") -> ActionResultFuture:
        """移动到虚拟桌面的绝对位置（物理像素）。只在 coordinate.mode 为 desktop 时可用。

        SendInput 后端一次到位并核对光标位置，到不了目标时报错；HIDDriver 后端是基于 GetCursorPos
        反馈的闭环移动，进入目标 3 像素范围内停止。
        """
        if coordinate_space != "desktop":
            raise ValueError(f"不支持 coordinate_space={coordinate_space!r}，只能是 'desktop'")
        self._require_absolute_move()
        _int32(x, "x")
        _int32(y, "y")
        return self._enqueue(
            self._request("move_to", {"x": x, "y": y}, f"move_to x={x} y={y}", x=x, y=y,
                          extra_timeout=self._move_budget())
        )

    def click(
        self, button: str = "left", x: int | None = None, y: int | None = None
    ) -> ActionResultFuture:
        """单击。给 x、y 时先做绝对移动再点击，两者必须同时给出。"""
        name = validate_button(button)
        args: dict[str, Any] = {"button": name}
        extra = self._config.bridge.press_delay_ms / 1000
        if (x is None) != (y is None):
            raise ValueError("x 和 y 必须同时给出")
        if x is None or y is None:
            label = f"click button={name}"
        else:
            self._require_absolute_move()
            _int32(x, "x")
            _int32(y, "y")
            args["x"], args["y"] = x, y
            extra += self._move_budget()
            label = f"click button={name} x={x} y={y}"
        return self._enqueue(self._request("click", args, label, x=x, y=y, extra_timeout=extra))

    def button_down(self, button: str) -> ActionResultFuture:
        """按住鼠标键。到达 max_key_hold_ms 后 bridge 的看门狗会自动释放。"""
        name = validate_button(button)
        return self._enqueue(
            self._request("button_down", {"button": name}, f"button_down button={name}", hold_name=name)
        )

    def button_up(self, button: str) -> ActionResultFuture:
        """释放鼠标键。没按下的键也会向设备发一份释放报告。"""
        name = validate_button(button)
        return self._enqueue(
            self._request("button_up", {"button": name}, f"button_up button={name}", hold_name=name)
        )

    def scroll(self, delta_x: int = 0, delta_y: int = 0) -> ActionResultFuture:
        """滚轮不可用：两个输入后端都还没有提供滚轮。"""
        raise UnsupportedOperation("滚轮不可用：输入后端没有提供滚轮")

    def key_tap(self, key: str, modifiers: Sequence[str] = ()) -> ActionResultFuture:
        """按一次键或组合键。修饰键先按下、后释放，键名不区分大小写。"""
        main = canonical_key(key)
        names: list[str] = []
        for modifier in modifiers:
            name = canonical_key(modifier)
            if name not in KEY_MODIFIER:
                raise ValueError(f"修饰键只能是 CTRL、SHIFT、ALT、META 及其左右变体，实际是 {modifier!r}")
            if name not in names:
                names.append(name)
        args: dict[str, Any] = {"key": main}
        if names:
            args["modifiers"] = names
        label = f"key_tap key={main}" + (f" modifiers={'+'.join(names)}" if names else "")
        extra = (len(names) + 1) * self._config.bridge.press_delay_ms / 1000
        return self._enqueue(self._request("key_tap", args, label, key=main, extra_timeout=extra))

    def key_down(self, key: str) -> ActionResultFuture:
        """按住一个键。到达 max_key_hold_ms 后 bridge 的看门狗会自动释放。"""
        name = canonical_key(key)
        return self._enqueue(self._request("key_down", {"key": name}, f"key_down key={name}", key=name, hold_name=name))

    def key_up(self, key: str) -> ActionResultFuture:
        """释放一个键。没按下的键也会向设备发一份释放报告。"""
        name = canonical_key(key)
        return self._enqueue(self._request("key_up", {"key": name}, f"key_up key={name}", key=name, hold_name=name))

    def type_text(self, text: str) -> ActionResultFuture:
        """逐字符键入文本：可打印 ASCII 加 \\n 和 \\t，按 US 键盘布局映射，最长 max_text_length。

        不做剪贴板注入，也不做任何隐式转换；含无法键入的字符时整段拒绝。
        """
        validate_text(text, max_length=self._config.input.max_text_length)
        bridge = self._config.bridge
        per_char = (bridge.press_delay_ms + bridge.type_char_delay_ms) / 1000
        return self._enqueue(
            self._request(
                "type_text",
                {"text": text},
                f"type_text length={len(text)}",
                text=text,
                extra_timeout=len(text) * per_char + bridge.press_delay_ms / 1000 + 0.25,
            )
        )

    # ---- 内部：请求的构造与入队 ----
    def _request(
        self, op: str, args: dict[str, Any], label: str, *, kind: str | None = None, **fields: Any
    ) -> _Request:
        return _Request(action_id="", op=op, kind=kind or op, args=args, label=label, **fields)

    def _plan_action(self, action: InputAction) -> _Request:
        """把 InputAction 翻译成 bridge 请求。内容不合法时抛 ValueError。"""
        if not isinstance(action.action_id, str) or not action.action_id:
            raise ValueError("action_id 必须是非空字符串")
        if action.kind not in _ACTION_KINDS:
            raise ValueError(f"不支持的动作类型 {action.kind!r}，只能是 {sorted(_ACTION_KINDS)}")
        if action.deadline_monotonic is not None and not isinstance(action.deadline_monotonic, (int, float)):
            raise ValueError("deadline_monotonic 必须是 time.monotonic() 秒数")
        common: dict[str, Any] = {
            "kind": action.kind,
            "target_category": action.target_category,
            "deadline": action.deadline_monotonic,
        }
        bridge = self._config.bridge
        if action.kind in ("click", "move_to"):
            if action.screen_x is None or action.screen_y is None:
                raise ValueError(f"{action.kind} 需要 screen_x 和 screen_y")
            self._require_absolute_move()
            _int32(action.screen_x, "screen_x")
            _int32(action.screen_y, "screen_y")
            position = {"x": action.screen_x, "y": action.screen_y}
            if action.kind == "move_to":
                return self._request("move_to", position, f"move_to x={action.screen_x} y={action.screen_y}",
                                     x=action.screen_x, y=action.screen_y,
                                     extra_timeout=self._move_budget(), **common)
            return self._request(
                "click",
                {"button": "left", **position},
                f"click x={action.screen_x} y={action.screen_y}",
                x=action.screen_x,
                y=action.screen_y,
                extra_timeout=self._move_budget() + bridge.press_delay_ms / 1000,
                **common,
            )
        if action.kind == "key_tap":
            if action.key is None:
                raise ValueError("key_tap 需要 key")
            return self._request("key_tap", {"key": canonical_key(action.key)},
                                 f"key_tap key={canonical_key(action.key)}", key=canonical_key(action.key), **common)
        if action.text is None:
            raise ValueError("type_text 需要 text")
        validate_text(action.text, max_length=self._config.input.max_text_length)
        per_char = (bridge.press_delay_ms + bridge.type_char_delay_ms) / 1000
        return self._request(
            "type_text",
            {"text": action.text},
            f"type_text length={len(action.text)}",
            text=action.text,
            extra_timeout=len(action.text) * per_char + bridge.press_delay_ms / 1000 + 0.25,
            **common,
        )

    def _action_of(self, request: _Request) -> InputAction:
        return InputAction(
            action_id=request.action_id,
            kind=request.kind,
            target_category=request.target_category,
            screen_x=request.x,
            screen_y=request.y,
            key=request.key,
            text=request.text,
            deadline_monotonic=request.deadline,
        )

    def _enqueue(self, request: _Request) -> ActionResultFuture:
        with self._lock:
            self._require_armed_locked()
            if not request.action_id:  # 具名方法生成的动作自动编号
                request.action_id = f"action-{next(self._counter):06d}"
            item = _Queued(
                future=concurrent.futures.Future(),
                action=self._action_of(request),
                request=request,
                timeout=self._config.bridge.command_timeout_ms / 1000 + request.extra_timeout,
            )
            if _expired(request.deadline, time.monotonic()):
                item.future.set_result(_rejected(request, protocol.CODE_EXPIRED, "动作在提交时已经过期，没有发出"))
            else:
                queue_ = self._queue
                assert queue_ is not None
                try:
                    queue_.put_nowait(item)
                except queue.Full as e:
                    # 队列策略是 reject_new：立即拒绝，不阻塞调用线程，也不静默丢弃旧动作。
                    raise QueueFull(
                        f"动作队列已满（容量 {self._config.input.queue_capacity}），拒绝新动作 {request.label}"
                    ) from e
        self._notify()
        return item.future

    # ---- 内部：执行 ----
    def _worker_loop(self, queue_: "queue.Queue[_Queued]") -> None:
        while True:
            with self._lock:
                if self._closed:
                    self._drop_queued_locked()
                    return
            try:
                item = queue_.get(timeout=_WORKER_POLL_SECONDS)
            except queue.Empty:
                continue
            try:
                self._execute(item)
            except Exception:
                self._log.exception("执行动作 %s 时出现未预期的错误", item.request.label)
                if not item.future.done():
                    item.future.set_result(
                        ActionResult(
                            action_id=item.request.action_id,
                            op=item.request.op,
                            status=ActionStatus.FAILED,
                            error_code="INTERNAL_ERROR",
                            error_message="控制器内部错误",
                        )
                    )

    def _execute(self, item: _Queued) -> None:
        request = item.request
        with self._lock:
            if item.future.cancelled():
                return
            if self._closed or self._state is not ControllerState.ARMED:
                item.future.set_result(
                    _rejected(request, protocol.CODE_NOT_ARMED, "控制器已不再 ARMED，动作没有发出")
                )
                return
            if _expired(request.deadline, time.monotonic()):
                item.future.set_result(_rejected(request, protocol.CODE_EXPIRED, "动作在执行前已过期，没有发出"))
                return
            self._in_flight = True
        try:
            self._wait_for_slot()
            started = time.monotonic()
            with self._lock:
                self._last_started = started
            decision = self._run_guard(item.action)
            if decision is None:
                result = self._send(item, started)
            else:
                result = _rejected(request, decision[0], decision[1], started)
        finally:
            with self._lock:
                self._in_flight = False
        self._log_action(request, result)
        with self._lock:
            self._after_action_locked(request, result)
        item.future.set_result(result)
        self._notify()

    def _run_guard(self, action: InputAction) -> tuple[str, str] | None:
        if self._guard is None:
            return None
        started = time.monotonic()
        try:
            allowed = self._guard(action)
        except Exception as e:
            return protocol.CODE_GUARD_ERROR, f"guard 抛出异常：{e!r}"
        elapsed = time.monotonic() - started
        if elapsed > _SLOW_GUARD_SECONDS:
            self._log.warning("guard 用了 %.0f ms，它应当很快返回", elapsed * 1000)
        if not allowed:
            return protocol.CODE_GUARD_REJECTED, "guard 拒绝了该动作"
        return None

    def _send(self, item: _Queued, started: float) -> ActionResult:
        request = item.request
        with self._lock:
            client = self._client if not self._closed else None
        if client is None:
            return _rejected(request, protocol.CODE_NOT_ARMED, "bridge 已断开，动作没有发出", started)
        request_id: list[int] = []

        def note_sent(value: int) -> None:
            if not request_id:
                request_id.append(value)

        status = ActionStatus.COMPLETED
        code: str | None = None
        message: str | None = None
        data: dict[str, Any] = {}
        try:
            data = client.call(request.op, request.args, timeout=item.timeout, on_sent=note_sent)
        except BridgeCallError as e:
            code, message, data = e.code, e.message, dict(e.data or {})
            status = ActionStatus.REJECTED if e.code in protocol.REJECTED_CODES else ActionStatus.FAILED
        except BridgeResponseTimeout as e:
            # 请求已发出但没有回应：动作可能已经执行，不重发。
            status, code, message = ActionStatus.UNKNOWN, protocol.CODE_TIMEOUT, str(e)
        except (BridgeProcessError, BridgeProtocolError) as e:
            status = ActionStatus.UNKNOWN if e.sent else ActionStatus.FAILED
            code, message = protocol.CODE_BRIDGE_EXITED, str(e)
        return ActionResult(
            action_id=request.action_id,
            op=request.op,
            status=status,
            request_id=request_id[0] if request_id else None,
            error_code=code,
            error_message=message,
            started_at=started,
            finished_at=time.monotonic(),
            data=data,
        )

    def _after_action_locked(self, request: _Request, result: ActionResult) -> None:
        if self._closed:
            return
        if result.completed:
            name = request.hold_name
            if name is not None:
                held = self._held_keys if request.op in _KEY_HOLD_OPS else self._held_buttons
                if request.op.endswith("_down"):
                    held.add(name)
                else:
                    held.discard(name)
            return
        if result.status is ActionStatus.REJECTED:
            if result.error_code == "NOT_ARMED":
                # bridge 已经不再接受输入（例如看门狗释放失败后它自行解除了 arm）：以它为准。
                self._state = ControllerState.DISARMED
                self._release_confirmed = False
                self._held_keys.clear()
                self._held_buttons.clear()
                self._drop_queued_locked()
                self._last_error = "NOT_ARMED: bridge 已不再接受输入，按键状态未知"
            elif result.error_code == "SHUTTING_DOWN":
                self._fault_locked("bridge 正在关闭")
            return
        if result.status is ActionStatus.FAILED:
            # 执行失败：bridge 已自行解除 arm，并在 data.released 里报告是否确认释放。
            self._drop_queued_locked()
            self._state = ControllerState.DISARMED
            self._release_confirmed = bool(result.data.get("released", False))
            self._held_keys.clear()
            self._held_buttons.clear()
            if result.error_code == "DRIVER_UNAVAILABLE":
                self._driver_connected = False
            self._last_error = f"{result.error_code}: {result.error_message}"
            return
        # 结果未知：之后收到的任何响应都不能相信，停止执行直到调用方 close()。
        self._fault_locked(f"{result.error_code}: {result.error_message}")

    # ---- 内部：释放、关闭、故障 ----
    @staticmethod
    def _release_result(result: Mapping[str, Any]) -> bool:
        return bool(result.get("released", False))

    def _release_via_bridge(
        self, client: HidBridgeClient | None, *, disarm_first: bool
    ) -> tuple[bool, Exception | None]:
        released = False
        problem: Exception | None = None
        if client is None:
            return True, None
        timeout = self._control_timeout()
        try:
            if disarm_first:
                client.call("disarm", timeout=timeout)
            released = self._release_result(client.call("release_all", timeout=timeout))
        except BridgeCallError as e:
            released = bool((e.data or {}).get("released", False))
            problem = e
        except _BRIDGE_FAILURES as e:
            problem = e
            self._fault(str(e))
        return released, problem

    def _shutdown_bridge(self, client: HidBridgeClient) -> tuple[bool, Exception | None]:
        released = False
        problem: Exception | None = None
        timeout = self._control_timeout()
        try:
            released = self._release_result(client.call("release_all", timeout=timeout))
            released = self._release_result(client.call("shutdown", timeout=timeout)) and released
        except BridgeCallError as e:
            released = bool((e.data or {}).get("released", False))
            problem = e
        except _BRIDGE_FAILURES as e:
            problem = e
        # bridge 没有自行退出（被强制结束）时，设备状态按未知处理。
        if not client.close():
            released = False
        return released, problem

    def _apply_release(self, released: bool) -> None:
        with self._lock:
            self._release_confirmed = released
            if released:
                self._held_keys.clear()
                self._held_buttons.clear()
        self._notify()

    def _fault(self, message: str) -> None:
        with self._lock:
            self._fault_locked(message)
        self._log.error("输入控制器进入 FAULTED：%s", message)
        self._notify()

    def _fault_locked(self, message: str) -> None:
        if self._closed:
            return
        self._state = ControllerState.FAULTED
        self._last_error = message
        self._release_confirmed = False
        self._held_keys.clear()
        self._held_buttons.clear()
        self._drop_queued_locked()

    # ---- 内部：日志、限速与杂项 ----
    def _log_action(self, request: _Request, result: ActionResult) -> None:
        duration = "n/a" if result.duration is None else f"{result.duration * 1000:.1f}"
        text = (
            f"action {result.action_id} op={result.op} status={result.status.value} "
            f"code={result.error_code} duration_ms={duration}"
        )
        if result.completed:
            self._log.debug(text)
        else:
            self._log.warning(text)
        # 默认不记录文本内容；只有显式打开 record_text_payload 才写入日志。
        if request.op == "type_text" and self._config.logging.record_text_payload:
            self._log.debug("action %s text=%r", result.action_id, request.args.get("text"))

    def _wait_for_slot(self) -> None:
        interval = self._config.input.min_action_interval_ms / 1000
        with self._lock:
            wait_until = self._last_started + interval
        remaining = wait_until - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

    def _move_budget(self) -> float:
        return self._config.bridge.move_timeout_ms / 1000 + _MOVE_CANCEL_GRACE_SECONDS

    def _bridge_command(self) -> list[str]:
        bridge, inputs = self._config.bridge, self._config.input
        command = [
            *self._command,
            "--stdio",
            "--max-text-length",
            str(inputs.max_text_length),
            "--max-hold-ms",
            str(inputs.max_key_hold_ms),
            "--press-delay-ms",
            str(bridge.press_delay_ms),
            "--type-char-delay-ms",
            str(bridge.type_char_delay_ms),
            "--move-timeout-ms",
            str(bridge.move_timeout_ms),
        ]
        if self._config.coordinate.mode == "desktop":
            command.append("--enable-move-to")
        return command

    def _control_timeout(self) -> float:
        return self._config.bridge.command_timeout_ms / 1000

    def _require_absolute_move(self) -> None:
        if self._config.coordinate.mode != "desktop":
            raise CoordinatesUnverified(
                "绝对坐标尚未启用：coordinate.mode 是 unverified。"
                "在坐标语义、DPI 和显示布局通过目标机测试之前，move_to 和带坐标的 click 都不可用"
            )

    def _require_usable_locked(self) -> None:
        if self._state is ControllerState.STOPPED:
            raise NotStartedError("控制器尚未 start()，或者已经 close()")
        if self._state is ControllerState.CONNECTING:
            raise NotStartedError("控制器正在连接 bridge")
        if self._state is ControllerState.FAULTED:
            raise ControllerFaulted(self._last_error or "控制器处于故障状态，需要 close() 后重新 start()")

    def _require_armed_locked(self) -> None:
        self._require_usable_locked()
        if self._state is ControllerState.DISARMED:
            raise ControllerDisarmed("控制器未 ARMED：先调用 arm()")

    def _drop_queued_locked(self) -> None:
        """取消所有尚未开始执行的动作。"""
        queue_ = self._queue
        if queue_ is None:
            return
        while True:
            try:
                queue_.get_nowait().future.cancel()
            except queue.Empty:
                return

    def _reset_session_locked(self) -> None:
        self._last_error = None
        self._release_confirmed = True
        self._held_keys.clear()
        self._held_buttons.clear()
        self._in_flight = False
        self._last_started = 0.0

    def _on_bridge_event(self, event: Mapping[str, Any]) -> None:
        if event.get("event") != "hold_expired":
            return
        keys = self._canonical_keys(event.get("keys"))
        buttons = {name for name in event.get("buttons", ()) if name in MOUSE_BUTTONS}
        with self._lock:
            self._held_keys.difference_update(keys)
            self._held_buttons.difference_update(buttons)
        self._log.warning("bridge 看门狗释放了到期的长按：keys=%s buttons=%s", sorted(keys), sorted(buttons))
        self._notify()

    @staticmethod
    def _canonical_keys(names: Any) -> set[str]:
        return {name for name in names if isinstance(name, str) and (name in KEY_USAGE or name in KEY_MODIFIER)}

    def _snapshot_locked(self) -> ControllerStatus:
        return ControllerStatus(
            state=self._state,
            driver_connected=self._driver_connected,
            armed=self._state is ControllerState.ARMED,
            queue_depth=self._queue.qsize() if self._queue is not None else 0,
            in_flight=self._in_flight,
            held_keys=tuple(sorted(self._held_keys)),
            held_buttons=tuple(sorted(self._held_buttons)),
            last_error=self._last_error,
            bridge_version=self._bridge_version,
            capabilities=dict(self._capabilities),
            release_confirmed=self._release_confirmed,
        )

    def _notify(self) -> None:
        with self._lock:
            snapshot = self._snapshot_locked()
            callbacks = list(self._subscribers)
        for callback in callbacks:
            try:
                callback(snapshot)
            except Exception:
                self._log.exception("状态订阅回调抛出异常")


# submit() 接受的动作种类；其余动作类型（长按、相对移动等）用各自的具名方法提交。
_ACTION_KINDS = frozenset({"click", "key_tap", "type_text", "move_to"})


class SyncInputController:
    """同步便利接口：每个动作阻塞到结果返回，非 COMPLETED 时抛出对应异常。

    它只是 Future 的封装，动作同样走 InputController 的唯一队列，不会绕过队列或状态检查。
    """

    def __init__(self, controller: InputController, *, timeout: float = 30.0) -> None:
        self._controller = controller
        self._timeout = timeout

    @property
    def controller(self) -> InputController:
        return self._controller

    def start(self) -> ControllerStatus:
        return self._controller.start()

    def arm(self) -> None:
        self._controller.arm()

    def disarm(self) -> None:
        self._controller.disarm()

    def stop_and_release(self) -> None:
        self._controller.stop_and_release()

    def close(self) -> None:
        self._controller.close()

    def status(self) -> ControllerStatus:
        return self._controller.status()

    def wait(self, future: ActionResultFuture, timeout: float | None = None) -> ActionResult:
        """等待 Future 并返回结果，不检查状态；被取消时抛 CancelledError。"""
        return future.result(self._timeout if timeout is None else timeout)

    def _done(self, future: ActionResultFuture) -> ActionResult:
        return self.wait(future).raise_for_status()

    def submit(self, action: InputAction) -> ActionResult:
        return self._done(self._controller.submit(action))

    def move_relative(self, dx: int, dy: int) -> ActionResult:
        return self._done(self._controller.move_relative(dx, dy))

    def move_to(self, x: int, y: int, coordinate_space: str = "desktop") -> ActionResult:
        return self._done(self._controller.move_to(x, y, coordinate_space))

    def click(self, button: str = "left", x: int | None = None, y: int | None = None) -> ActionResult:
        return self._done(self._controller.click(button, x, y))

    def button_down(self, button: str) -> ActionResult:
        return self._done(self._controller.button_down(button))

    def button_up(self, button: str) -> ActionResult:
        return self._done(self._controller.button_up(button))

    def key_tap(self, key: str, modifiers: Sequence[str] = ()) -> ActionResult:
        return self._done(self._controller.key_tap(key, modifiers))

    def key_down(self, key: str) -> ActionResult:
        return self._done(self._controller.key_down(key))

    def key_up(self, key: str) -> ActionResult:
        return self._done(self._controller.key_up(key))

    def type_text(self, text: str) -> ActionResult:
        return self._done(self._controller.type_text(text))
