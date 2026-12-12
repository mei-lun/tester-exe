"""键名表：Python 端校验用的副本。

内容与 bridge/src/key_table.cpp 的键表逐行对应（普通键是 HID usage ID，修饰键是位掩码，
数值取自上游 keys.h 的 KEY_* 常量）。tests/test_keys_and_protocol.py 会解析 C++ 源码逐项核对，
任何一端改动键表都必须同步另一端并递增 KEY_TABLE_VERSION。
"""
from __future__ import annotations

# 普通键：名称 → HID usage ID
KEY_USAGE: dict[str, int] = {
    "A": 0x04, "B": 0x05, "C": 0x06,
    "D": 0x07, "E": 0x08, "F": 0x09,
    "G": 0x0a, "H": 0x0b, "I": 0x0c,
    "J": 0x0d, "K": 0x0e, "L": 0x0f,
    "M": 0x10, "N": 0x11, "O": 0x12,
    "P": 0x13, "Q": 0x14, "R": 0x15,
    "S": 0x16, "T": 0x17, "U": 0x18,
    "V": 0x19, "W": 0x1a, "X": 0x1b,
    "Y": 0x1c, "Z": 0x1d, "1": 0x1e,
    "2": 0x1f, "3": 0x20, "4": 0x21,
    "5": 0x22, "6": 0x23, "7": 0x24,
    "8": 0x25, "9": 0x26, "0": 0x27,
    "ENTER": 0x28, "ESC": 0x29, "BACKSPACE": 0x2a,
    "TAB": 0x2b, "SPACE": 0x2c, "MINUS": 0x2d,
    "EQUAL": 0x2e, "LEFTBRACE": 0x2f, "RIGHTBRACE": 0x30,
    "BACKSLASH": 0x31, "HASHTILDE": 0x32, "SEMICOLON": 0x33,
    "APOSTROPHE": 0x34, "GRAVE": 0x35, "COMMA": 0x36,
    "DOT": 0x37, "SLASH": 0x38, "CAPSLOCK": 0x39,
    "F1": 0x3a, "F2": 0x3b, "F3": 0x3c,
    "F4": 0x3d, "F5": 0x3e, "F6": 0x3f,
    "F7": 0x40, "F8": 0x41, "F9": 0x42,
    "F10": 0x43, "F11": 0x44, "F12": 0x45,
    "SYSRQ": 0x46, "SCROLLLOCK": 0x47, "PAUSE": 0x48,
    "INSERT": 0x49, "HOME": 0x4a, "PAGEUP": 0x4b,
    "DELETE": 0x4c, "END": 0x4d, "PAGEDOWN": 0x4e,
    "RIGHT": 0x4f, "LEFT": 0x50, "DOWN": 0x51,
    "UP": 0x52, "NUMLOCK": 0x53, "KPSLASH": 0x54,
    "KPASTERISK": 0x55, "KPMINUS": 0x56, "KPPLUS": 0x57,
    "KPENTER": 0x58, "KP1": 0x59, "KP2": 0x5a,
    "KP3": 0x5b, "KP4": 0x5c, "KP5": 0x5d,
    "KP6": 0x5e, "KP7": 0x5f, "KP8": 0x60,
    "KP9": 0x61, "KP0": 0x62, "KPDOT": 0x63,
    "102ND": 0x64, "COMPOSE": 0x65,
}

# 修饰键：名称 → 键盘报告修饰键字节里的位
KEY_MODIFIER: dict[str, int] = {
    "LEFTCTRL": 0x01, "LEFTSHIFT": 0x02, "LEFTALT": 0x04,
    "LEFTMETA": 0x08, "RIGHTCTRL": 0x10, "RIGHTSHIFT": 0x20,
    "RIGHTALT": 0x40, "RIGHTMETA": 0x80,
}

# 方案文档里的写法：不带左右的修饰键名一律指左侧键。
KEY_ALIASES: dict[str, str] = {
    "CTRL": "LEFTCTRL",
    "SHIFT": "LEFTSHIFT",
    "ALT": "LEFTALT",
    "META": "LEFTMETA",
}

# 鼠标键名区分小写，与协议一致。
MOUSE_BUTTONS: tuple[str, ...] = ("left", "right", "middle")

# type_text 可键入的字符：全部可打印 ASCII 加换行和制表符，按 US 键盘布局映射。
TYPABLE_CHARS: frozenset[int] = frozenset(range(0x20, 0x7F)) | {0x0A, 0x09}


def canonical_key(name: str) -> str:
    """返回键的规范名（不区分大小写，别名归一）；不是白名单里的键名时抛 ValueError。"""
    if not isinstance(name, str):
        raise ValueError(f"键名必须是字符串，实际是 {type(name).__name__}")
    upper = name.upper()
    upper = KEY_ALIASES.get(upper, upper)
    if upper not in KEY_USAGE and upper not in KEY_MODIFIER:
        raise ValueError(f"不支持的键名：{name!r}")
    return upper


def validate_button(button: str) -> str:
    """校验鼠标键名并原样返回。"""
    if not isinstance(button, str) or button not in MOUSE_BUTTONS:
        raise ValueError(f"不支持的鼠标键：{button!r}，只能是 {', '.join(MOUSE_BUTTONS)}")
    return button


def validate_text(text: str, *, max_length: int) -> str:
    """校验 type_text 的文本：长度受限，只接受可键入字符；不做任何隐式转换。"""
    if not isinstance(text, str):
        raise ValueError(f"text 必须是字符串，实际是 {type(text).__name__}")
    if len(text) > max_length:
        raise ValueError(f"text 长度 {len(text)} 超过上限 {max_length}")
    for char in text:
        if ord(char) not in TYPABLE_CHARS:
            raise ValueError(
                f"text 含有无法键入的字符 {char!r}：只支持可打印 ASCII、\n 和 \t"
            )
    return text
