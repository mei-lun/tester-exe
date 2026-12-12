"""测试用的假 bridge：实现与 HIDDriverBridge 相同的 JSON Lines 协议，但不碰任何设备。

用来在没有驱动的机器上验证 Python 控制组件：握手、状态机、队列、超时、崩溃、迟到响应。
要模拟的行为由命令行参数指定；启动参数和收到的每条请求都追加写入 --log 文件，供测试断言。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

# 与真实 bridge 一致：确认没有执行任何输入的错误码，不改变 arm 状态。
_REJECTED_CODES = {
    "INVALID_ARGUMENT", "INVALID_STATE", "UNSUPPORTED_CHARACTER", "UNSUPPORTED_OPERATION",
    "ROLLOVER_FULL", "NOT_ARMED", "SHUTTING_DOWN",
}
# 与真实 bridge 一致：执行阶段失败后 bridge 已自行解除 arm 并释放全部输入。
_FAILED_CODES = {"DRIVER_ERROR", "DRIVER_UNAVAILABLE", "ACTION_TIMEOUT", "ABORTED"}
_INPUT_OPS = {
    "move_relative", "move_to", "click", "button_down", "button_up",
    "scroll", "key_tap", "key_down", "key_up", "type_text",
}


def parse_fail(values: list[str]) -> dict[str, tuple[str, bool]]:
    result: dict[str, tuple[str, bool]] = {}
    for value in values:
        parts = value.split(":")
        if len(parts) not in (2, 3) or parts[1] not in _REJECTED_CODES | _FAILED_CODES:
            raise SystemExit(f"--fail expects OP:CODE[:released] with a bridge error code, got {value!r}")
        result[parts[0]] = (parts[1], parts[2] != "false" if len(parts) == 3 else True)
    return result


class FakeBridge:
    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        self.write_lock = threading.Lock()
        self.armed = False
        self.held_keys: list[str] = []
        self.held_buttons: list[str] = []
        self.driver_connected = not options.driver_missing
        self.hang_pending: dict | None = None
        self.log_path = options.log

    # ---- 输出 ----
    def write_raw(self, data: bytes) -> None:
        with self.write_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def emit(self, message: dict) -> None:
        self.write_raw(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")

    def log(self, record: dict) -> None:
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def error(self, request_id, code: str, message: str, data: dict | None = None) -> dict:
        error: dict = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"id": request_id, "ok": False, "error": error}

    # ---- 生命周期 ----
    def ready(self) -> None:
        options = self.options
        if options.ready_delay_ms:
            time.sleep(options.ready_delay_ms / 1000)
        if options.stderr_text:
            sys.stderr.write(options.stderr_text + "\n")
            sys.stderr.flush()
        if options.never_ready:
            return
        self.emit({
            "event": "ready",
            "protocol": options.protocol,
            "bridge_version": "fake-0.1.0",
            "key_table_version": options.key_table,
            "driver_connected": self.driver_connected,
            "move_to_enabled": True,
            "capabilities": {
                "relative_move": True, "absolute_move": True, "scroll": False,
                "key_hold": True, "modifiers": True,
            },
            "limits": {
                "max_text_length": options.max_text_length,
                "max_hold_ms": options.max_hold_ms,
                "max_mouse_delta": 127,
                "press_delay_ms": options.press_delay_ms,
                "type_char_delay_ms": options.type_char_delay_ms,
                "move_timeout_ms": options.move_timeout_ms,
            },
        })
        if options.garbage:
            self.write_raw(b"this is not json\n")

    def run(self) -> None:
        self.log({"startup": True, "argv": sys.argv[1:]})
        self.ready()
        responded = False
        for raw in sys.stdin.buffer:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            try:
                request = json.loads(line)
                request_id, op, args = request["id"], request["op"], request.get("args", {})
            except (ValueError, KeyError, TypeError):
                self.log({"raw": line})
                self.emit({"id": None, "ok": False,
                           "error": {"code": "MALFORMED_REQUEST", "message": "fake: unreadable request"}})
                continue
            self.log({"id": request_id, "op": op, "args": args})
            if self.options.slow_ms:
                time.sleep(self.options.slow_ms / 1000)
            # 被挂起的那条响应在下一条请求到达时才补发，模拟迟到的 ACK。
            if self.hang_pending is not None and op != self.options.hang_on:
                self.emit(self.hang_pending)
                self.hang_pending = None
            if op == self.options.exit_on:
                sys.stdout.buffer.flush()
                os._exit(self.options.exit_code)
            response = self.respond(request_id, op, args)
            if response is None:
                continue
            if self.options.id_shift:
                response["id"] = response["id"] + self.options.id_shift
            self.emit(response)
            if not responded:
                responded = True
                if self.options.extra_line:
                    self.write_raw(self.options.extra_line.encode("utf-8") + b"\n")
            if op == "shutdown" and response.get("ok"):
                return

    # ---- 请求处理 ----
    def respond(self, request_id, op: str, args) -> dict | None:
        if op == self.options.hang_on:
            self.hang_pending = {"id": request_id, "ok": True, "result": {"completed": True}}
            return None
        if op in self.options.fail:
            return self.forced_failure(request_id, op)
        if op == "ping":
            result = {"pong": True}
        elif op == "status":
            armed = self.armed if self.options.status_armed is None else self.options.status_armed
            result = {
                "connected": self.driver_connected,
                "armed": armed,
                "held_keys": list(self.held_keys),
                "held_buttons": list(self.held_buttons),
            }
        elif op == "arm":
            if not self.driver_connected:
                return self.error(request_id, "DRIVER_UNAVAILABLE", "fake: device missing")
            self.armed = True
            result = {"armed": True}
        elif op == "disarm":
            self.armed = False
            self.clear_holds()
            result = {"armed": False, "released": True}
        elif op == "release_all":
            self.clear_holds()
            result = {"released": True}
        elif op == "shutdown":
            self.armed = False
            self.clear_holds()
            result = {"completed": True, "released": True}
        elif op in _INPUT_OPS:
            if not self.armed:
                return self.error(request_id, "NOT_ARMED", "fake: input rejected until armed")
            result = self.apply_input(op, args)
        else:
            return self.error(request_id, "UNKNOWN_OP", "fake: op is not in the command whitelist")
        return {"id": request_id, "ok": True, "result": result}

    def forced_failure(self, request_id, op: str) -> dict:
        code, released = self.options.fail[op]
        if code in _FAILED_CODES:
            # 与真实 bridge 一样：执行失败后解除 arm 并释放全部输入。
            self.armed = False
            self.clear_holds()
            if code == "DRIVER_UNAVAILABLE":
                self.driver_connected = False
        return self.error(request_id, code, f"fake: {op} forced to fail", {"released": released})

    def apply_input(self, op: str, args: dict) -> dict:
        if op == "key_down":
            self.held_keys.append(args["key"])
        elif op == "key_up":
            if args["key"] in self.held_keys:
                self.held_keys.remove(args["key"])
        elif op == "button_down":
            self.held_buttons.append(args["button"])
        elif op == "button_up":
            if args["button"] in self.held_buttons:
                self.held_buttons.remove(args["button"])
        elif op == "type_text":
            return {"completed": True, "typed": len(args["text"])}
        elif op == "move_to":
            return {"completed": True, "x": args["x"], "y": args["y"]}
        if op in ("key_down", "button_down") and self.options.expire_holds_after_ms:
            self.schedule_expiry()
        return {"completed": True}

    def schedule_expiry(self) -> None:
        delay = self.options.expire_holds_after_ms / 1000

        def expire() -> None:
            time.sleep(delay)
            keys, buttons = list(self.held_keys), list(self.held_buttons)
            self.clear_holds()
            self.emit({"event": "hold_expired", "keys": keys, "buttons": buttons})

        threading.Thread(target=expire, daemon=True).start()

    def clear_holds(self) -> None:
        self.held_keys.clear()
        self.held_buttons.clear()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--log", required=True)
    parser.add_argument("--protocol", type=int, default=1)
    parser.add_argument("--key-table", type=int, default=1)
    parser.add_argument("--driver-missing", action="store_true")
    parser.add_argument("--never-ready", action="store_true")
    parser.add_argument("--ready-delay-ms", type=int, default=0)
    parser.add_argument("--garbage", action="store_true")
    parser.add_argument("--extra-line", default="")
    parser.add_argument("--id-shift", type=int, default=0)
    parser.add_argument("--exit-on", default="")
    parser.add_argument("--exit-code", type=int, default=3)
    parser.add_argument("--hang-on", default="")
    parser.add_argument("--fail", action="append", default=[])
    parser.add_argument("--slow-ms", type=int, default=0)
    parser.add_argument("--stderr-text", default="")
    parser.add_argument("--status-armed", type=lambda value: value.lower() == "true", default=None)
    parser.add_argument("--expire-holds-after-ms", type=int, default=0)
    # 控制器会把运行配置传给真实 bridge；这里接收并原样报告，便于测试断言。
    parser.add_argument("--stdio", action="store_true")
    parser.add_argument("--enable-move-to", action="store_true")
    parser.add_argument("--max-text-length", type=int, default=128)
    parser.add_argument("--max-hold-ms", type=int, default=3000)
    parser.add_argument("--press-delay-ms", type=int, default=30)
    parser.add_argument("--type-char-delay-ms", type=int, default=30)
    parser.add_argument("--move-timeout-ms", type=int, default=2000)
    return parser.parse_args(argv)


def main() -> None:
    options = parse_args(sys.argv[1:])
    options.fail = parse_fail(options.fail)
    FakeBridge(options).run()


if __name__ == "__main__":
    main()
