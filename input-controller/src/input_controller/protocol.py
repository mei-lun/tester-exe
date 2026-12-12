"""与 C++ bridge 共用的协议常量。

这里的数值必须和 bridge/src 里的定义一致：tests/test_keys_and_protocol.py 会直接解析 C++ 源码逐项核对。
"""
from __future__ import annotations

PROTOCOL_VERSION = 1
KEY_TABLE_VERSION = 1

# 一行请求的字节上限（JSON 转义之后，不含换行符），对应 protocol.h 的 kMaxLineBytes。
MAX_LINE_BYTES = 4096
# 鼠标相对位移的单报告上限，对应 protocol.h 的 kMaxRelativeDelta（上游 Mouse::MAX_ABSOLUTE_SPEED）。
MAX_MOUSE_DELTA = 127

# bridge 的硬上限，对应 bridge_core.h 的 kHardMax* 常量；Python 端配置不能突破。
HARD_MAX_TEXT_LENGTH = 256
HARD_MAX_HOLD_MS = 60000
HARD_MAX_DELAY_MS = 1000
MIN_MOVE_TIMEOUT_MS = 10
HARD_MAX_MOVE_TIMEOUT_MS = 30000

# 命令白名单。协议不接收表外的任何命令或字段。
CONTROL_OPS = frozenset({"ping", "status", "arm", "disarm", "release_all", "shutdown"})
INPUT_OPS = frozenset({
    "move_relative", "move_to", "click", "button_down", "button_up",
    "scroll", "key_tap", "key_down", "key_up", "type_text",
})
OPS = CONTROL_OPS | INPUT_OPS

# 幂等、超时后可以安全重试的命令。其余命令响应丢失时结果未知，绝不自动重发。
SAFE_TO_RETRY = frozenset({"ping", "status"})

# bridge 明确拒绝、并确认没有执行任何输入：控制器保持 ARMED。
REJECTED_CODES = frozenset({
    "INVALID_ARGUMENT", "INVALID_STATE", "UNSUPPORTED_CHARACTER", "UNSUPPORTED_OPERATION",
    "ROLLOVER_FULL", "NOT_ARMED", "SHUTTING_DOWN",
})
# 执行阶段失败：bridge 已自行解除 arm，并在 data.released 里报告是否确认释放。
# INTERNAL_ERROR 是 bridge 的兜底错误（未预期异常）：同样按失败处理，停止后续动作。
FAILED_CODES = frozenset({"DRIVER_ERROR", "DRIVER_UNAVAILABLE", "ACTION_TIMEOUT", "ABORTED", "INTERNAL_ERROR"})
# 协议层错误：请求根本没被接受，响应里的 id 为 null。
MALFORMED_CODES = frozenset({"MALFORMED_REQUEST", "UNKNOWN_OP", "LINE_TOO_LONG"})

# Python 端自己生成的结果码，不会出现在 bridge 的响应里。
CODE_TIMEOUT = "TIMEOUT"              # 请求已发出，但没有在期限内收到响应
CODE_BRIDGE_EXITED = "BRIDGE_EXITED"  # bridge 在响应之前退出或崩溃
CODE_PROTOCOL_ERROR = "PROTOCOL_ERROR"
CODE_GUARD_REJECTED = "GUARD_REJECTED"
CODE_GUARD_ERROR = "GUARD_ERROR"
CODE_EXPIRED = "EXPIRED"
CODE_NOT_ARMED = "NOT_ARMED"
