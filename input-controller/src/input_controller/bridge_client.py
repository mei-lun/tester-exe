"""HIDDriverBridge 的进程与协议封装。

一个 HidBridgeClient 对应一个 bridge 子进程。请求串行发送：同一时刻只有一个未完成的请求，
响应按 id 配对，id 对不上的行一律不能当作当前命令的结果。stdout 与 stderr 各由一个线程持续读取，
避免管道缓冲区写满把子进程卡住。
"""
from __future__ import annotations

import collections
import json
import logging
import os
import subprocess
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from . import protocol
from .exceptions import BridgeCallError, BridgeProcessError, BridgeProtocolError, BridgeResponseTimeout

_log = logging.getLogger("input_controller.bridge")

_STDERR_TAIL_LINES = 30
EventCallback = Callable[[Mapping[str, Any]], None]


@dataclass(frozen=True)
class ReadyInfo:
    """bridge 启动握手（ready 事件）的内容。"""

    protocol: int
    bridge_version: str
    key_table_version: int
    driver_connected: bool
    move_to_enabled: bool
    capabilities: Mapping[str, bool]
    limits: Mapping[str, int]


class _Pending:
    __slots__ = ("request_id", "op", "event", "response", "error", "sent")

    def __init__(self, request_id: int, op: str) -> None:
        self.request_id = request_id
        self.op = op
        self.event = threading.Event()
        self.response: dict[str, Any] | None = None
        self.error: Exception | None = None
        self.sent = False


def _terminate(process: subprocess.Popen, timeout: float) -> None:
    """关掉 stdin 让 bridge 走 EOF 释放流程，超时则强制结束。供 weakref.finalize 在解释器退出时调用。"""
    if process.poll() is None:
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


class HidBridgeClient:
    """通过 stdin/stdout 的 JSON Lines 协议驱动一个 HIDDriverBridge 进程。"""

    def __init__(
        self,
        command: Sequence[str],
        *,
        startup_timeout: float,
        command_timeout: float,
        on_event: EventCallback | None = None,
    ) -> None:
        if not command:
            raise ValueError("bridge 命令不能为空")
        self._command = [str(part) for part in command]
        self._startup_timeout = startup_timeout
        self._command_timeout = command_timeout
        self._on_event = on_event
        self._process: subprocess.Popen | None = None
        self._call_lock = threading.Lock()  # 保证同一时刻只有一个请求在途
        self._state_lock = threading.Lock()
        self._tail_lock = threading.Lock()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=_STDERR_TAIL_LINES)
        self._pending: _Pending | None = None
        self._next_id = 1
        self._ready = threading.Event()
        self._ready_info: ReadyInfo | None = None
        self._broken: BridgeProtocolError | None = None
        self.stale_responses = 0  # 收到的迟到响应数量，供诊断

    # ---- 只读属性 ----
    @property
    def running(self) -> bool:
        process = self._process
        return process is not None and process.poll() is None

    @property
    def returncode(self) -> int | None:
        process = self._process
        return None if process is None else process.poll()

    @property
    def ready_info(self) -> ReadyInfo | None:
        return self._ready_info

    @property
    def broken(self) -> BridgeProtocolError | None:
        """第一次让客户端判定 bridge 不可再信的错误；None 表示仍然正常。"""
        return self._broken

    @property
    def stderr_tail(self) -> str:
        with self._tail_lock:
            return "\n".join(self._stderr_tail)

    # ---- 生命周期 ----
    def start(self) -> ReadyInfo:
        """启动 bridge 并等待 ready 握手。失败时抛 BridgeProcessError 或 BridgeProtocolError。"""
        if self._process is not None:
            raise RuntimeError("这个客户端已经启动过 bridge；每个实例只能启动一次")
        try:
            process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        except OSError as e:
            raise BridgeProcessError(f"无法启动 bridge {self._command[0]!r}：{e}", sent=False) from e
        self._process = process
        # 即使调用方忘了 close()，解释器退出或对象被回收时也要让 bridge 结束，而不是留下孤儿进程。
        weakref.finalize(self, _terminate, process, 2.0)
        threading.Thread(
            target=self._reader_loop, args=(process.stdout,), name="hidinput-bridge-stdout", daemon=True
        ).start()
        threading.Thread(
            target=self._stderr_loop, args=(process.stderr,), name="hidinput-bridge-stderr", daemon=True
        ).start()

        if not self._ready.wait(self._startup_timeout):
            process.kill()
            process.wait(timeout=5)
            raise BridgeProcessError(
                f"bridge 在 {self._startup_timeout:.1f} 秒内没有发出 ready 事件；"
                f"stderr：{self.stderr_tail or '<空>'}",
                sent=False,
            )
        broken = self._broken
        if broken is not None:
            self._shutdown_process(1.0)
            raise type(broken)(str(broken), sent=False)
        ready = self._ready_info
        assert ready is not None
        return ready

    def call(
        self,
        op: str,
        args: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        on_sent: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """发送一条请求并等待响应，返回 result 对象。

        bridge 返回 ok=false 时抛 BridgeCallError；响应超时抛 BridgeResponseTimeout；
        bridge 退出或输出不合协议抛 BridgeProcessError / BridgeProtocolError。
        本方法不做任何重试：非幂等命令的响应丢失后结果未知，由上层决定如何处理。
        on_sent 在请求写进管道之后以请求 id 调用一次。
        """
        if op not in protocol.OPS:
            raise ValueError(f"不在命令白名单里的 op：{op!r}")
        if timeout is None:
            timeout = self._command_timeout
        with self._call_lock:
            broken = self._broken
            if broken is not None:
                raise type(broken)(str(broken), sent=False)
            process = self._process
            if process is None or self._ready_info is None:
                raise BridgeProcessError("bridge 尚未启动", sent=False)

            request_id = self._next_id
            self._next_id += 1
            line = json.dumps({"id": request_id, "op": op, "args": dict(args or {})}, ensure_ascii=False)
            data = line.encode("utf-8")
            if len(data) + 1 > protocol.MAX_LINE_BYTES:
                raise BridgeProtocolError(f"{op} 请求超过单行 {protocol.MAX_LINE_BYTES} 字节上限", sent=False)

            pending = _Pending(request_id, op)
            with self._state_lock:
                self._pending = pending
            try:
                try:
                    process.stdin.write(data + b"\n")
                    process.stdin.flush()
                except (OSError, ValueError) as e:
                    raise BridgeProcessError(f"无法把 {op!r} 交给 bridge：{e}", sent=False) from e
                pending.sent = True
                if on_sent is not None:
                    on_sent(request_id)
                if not pending.event.wait(timeout):
                    raise BridgeResponseTimeout(f"bridge 在 {timeout:.3f} 秒内没有回应 {op!r}，结果未知")
            finally:
                with self._state_lock:
                    self._pending = None

            error = pending.error
            if error is not None:
                raise error
            response = pending.response
            assert response is not None
            if not response.get("ok", False):
                error_object = response.get("error")
                error_object = error_object if isinstance(error_object, dict) else {}
                raise BridgeCallError(
                    str(error_object.get("code", protocol.CODE_PROTOCOL_ERROR)),
                    str(error_object.get("message", "")),
                    error_object.get("data") if isinstance(error_object.get("data"), dict) else None,
                )
            result = response.get("result")
            return result if isinstance(result, dict) else {}

    def close(self, *, timeout: float = 2.0) -> bool:
        """关闭 stdin（bridge 会先释放输入再退出）并等待进程结束。返回 bridge 是否自行退出。"""
        with self._call_lock:
            return self._shutdown_process(timeout)

    # ---- 内部 ----
    def _shutdown_process(self, timeout: float) -> bool:
        process = self._process
        if process is None or process.poll() is not None:
            return True
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _log.warning("bridge 没有在 %.1f 秒内退出，强制结束", timeout)
            process.kill()
            process.wait(timeout=5)
            return False
        return True

    def _stderr_loop(self, stream: Any) -> None:
        try:
            for raw in stream:
                text = raw.decode("utf-8", "replace").rstrip("\r\n")
                if text:
                    with self._tail_lock:
                        self._stderr_tail.append(text)
                    _log.debug("HIDDriverBridge: %s", text)
        except OSError:
            pass

    def _reader_loop(self, stream: Any) -> None:
        # 出错之后继续把 stdout 读空，避免 bridge 因为写不出去而卡住。
        try:
            for raw in stream:
                if self._broken is None:
                    self._handle_line(raw)
        except Exception as e:  # 解析或分发里的意外错误一律按协议错误处理
            self._fail(BridgeProtocolError(f"处理 bridge 输出时出错：{e!r}"))
        finally:
            self._on_stream_end()

    def _handle_line(self, raw: bytes) -> None:
        try:
            message = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            self._fail(BridgeProtocolError(f"bridge 输出了无法解析的行：{e}"))
            return
        if not isinstance(message, dict):
            self._fail(BridgeProtocolError("bridge 输出的不是 JSON 对象"))
            return
        if "id" in message:
            self._dispatch_response(message)
        elif "event" in message:
            self._dispatch_event(message)
        else:
            self._fail(BridgeProtocolError("bridge 输出既没有 id 也没有 event"))

    def _dispatch_response(self, message: dict[str, Any]) -> None:
        response_id = message["id"]
        with self._state_lock:
            pending = self._pending
        if pending is None:
            # 没有在途请求时收到的响应，只能是之前超时那一条的迟到回应：丢弃。
            self._note_stale(response_id, None)
            return
        if isinstance(response_id, int) and response_id == pending.request_id:
            pending.response = message
            pending.event.set()
            return
        if isinstance(response_id, int) and response_id < pending.request_id:
            # 响应 id 与当前请求不一致时，不能把它当作当前命令的结果。
            self._note_stale(response_id, pending.request_id)
            return
        self._fail(
            BridgeProtocolError(f"bridge 响应的 id（{response_id!r}）与请求（{pending.request_id}）对不上")
        )

    def _note_stale(self, response_id: Any, current: int | None) -> None:
        self.stale_responses += 1
        _log.warning("丢弃迟到的 bridge 响应 id=%r（当前请求 %s）", response_id, current)

    def _dispatch_event(self, message: dict[str, Any]) -> None:
        event = message["event"]
        if event == "ready":
            self._handle_ready(message)
            return
        if self._on_event is not None:
            try:
                self._on_event(message)
            except Exception:
                _log.exception("处理 bridge 事件 %r 时出错", event)

    def _handle_ready(self, message: dict[str, Any]) -> None:
        problem = ""
        if message.get("protocol") != protocol.PROTOCOL_VERSION:
            problem = f"协议版本不一致：bridge 是 {message.get('protocol')!r}，本组件要求 {protocol.PROTOCOL_VERSION}"
        elif message.get("key_table_version") != protocol.KEY_TABLE_VERSION:
            problem = (
                f"键表版本不一致：bridge 是 {message.get('key_table_version')!r}，"
                f"本组件要求 {protocol.KEY_TABLE_VERSION}"
            )
        if problem:
            self._fail(BridgeProtocolError(problem, sent=False))
            self._ready.set()
            return
        capabilities = message.get("capabilities")
        limits = message.get("limits")
        self._ready_info = ReadyInfo(
            protocol=int(message["protocol"]),
            bridge_version=str(message.get("bridge_version", "")),
            key_table_version=int(message.get("key_table_version", 0)),
            driver_connected=bool(message.get("driver_connected", False)),
            move_to_enabled=bool(message.get("move_to_enabled", False)),
            capabilities=dict(capabilities) if isinstance(capabilities, dict) else {},
            limits=dict(limits) if isinstance(limits, dict) else {},
        )
        self._ready.set()

    def _fail(self, error: BridgeProtocolError) -> None:
        """协议错误或进程失联：记下原因，并让在途请求立即失败。"""
        with self._state_lock:
            if self._broken is None:
                self._broken = error
            pending = self._pending
            if pending is not None and pending.error is None:
                pending.error = BridgeProcessError(str(error), sent=pending.sent)
                pending.event.set()
        self._ready.set()

    def _on_stream_end(self) -> None:
        with self._state_lock:
            if self._broken is None:
                self._broken = BridgeProcessError("bridge 已经退出或关闭了 stdout")
            pending = self._pending
            code = self._process.poll() if self._process is not None else None
            if pending is not None and pending.error is None:
                pending.error = BridgeProcessError(
                    f"bridge 在回应 {pending.op!r} 之前退出（退出码 {code}）；stderr：{self.stderr_tail or '<空>'}",
                    sent=pending.sent,
                )
                pending.event.set()
        self._ready.set()
