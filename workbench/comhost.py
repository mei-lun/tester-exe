"""连接两个 TestBox 组件（免注册激活），把调用失败翻译成给用户看的文字。"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

import pythoncom
import win32com.client

# 本目录的上一级是仓库根目录，组件在它的 components 下。
REPOSITORY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPONENTS = os.path.join(REPOSITORY, "components")

CAPTURE_PROGID = "TestBox.WindowCapture"
INPUT_PROGID = "TestBox.InputController"
CAPTURE_DLL = os.path.join(COMPONENTS, "window-capture", "bin", "x64", "TestBox.WindowCapture.dll")
INPUT_DLL = os.path.join(COMPONENTS, "input-controller", "bin", "x64", "TestBox.InputController.dll")

# 组件自己的错误码，见两个组件的 errors.h。
WINDOW_LOST = 0x80040302
NOT_CAPTURABLE = 0x80040303
NOT_ARMED = 0x80040200
UNSUPPORTED_OPERATION = 0x80040204
INVALID_STATE = 0x80040206
SHUTTING_DOWN = 0x80040208

# 输入组件给的说明是英文的，这几个按错误码换成中文。
INPUT_CODE_TEXT = {
    NOT_ARMED: "还没有启用模拟输入",
    UNSUPPORTED_OPERATION: "绝对移动还没有启用",
    INVALID_STATE: "当前状态不允许这个操作",
    SHUTTING_DOWN: "输入组件已经关闭",
}

# 组件没有给说明时用的解释。
HRESULTS = {
    0x80004002: "接口不支持",
    0x80004005: "未指定的错误",
    0x80040154: "找不到组件：DLL 还没有构建，或者清单不在 DLL 旁边",
    0x80020005: "参数类型不对",
    0x80070057: "参数不合法",
    WINDOW_LOST: "窗口句柄已失效，或者已经属于别的进程",
    NOT_CAPTURABLE: "窗口当前截不了（隐藏、最小化，或者没有完整落在桌面范围内）",
    NOT_ARMED: "还没有启用模拟输入",
    INVALID_STATE: "当前状态不允许这个操作",
}


class ComponentError(Exception):
    """组件调用失败。text 是给用户看的说明，hresult 是组件的错误码（没有时为 None）。"""

    def __init__(self, action: str, hresult: int | None, description: str | None, system_message: str | None = None) -> None:
        self.action = action
        self.hresult = hresult
        self.description = description
        self.system_message = system_message
        super().__init__(self.text)

    @property
    def code(self) -> int | None:
        return self.hresult & 0xFFFFFFFF if self.hresult is not None else None

    @property
    def text(self) -> str:
        code = self.code
        reason = INPUT_CODE_TEXT.get(code, "") if code is not None else ""
        if not reason:
            reason = self.description or ""
        if not reason and code is not None:
            reason = HRESULTS.get(code, "")
        if not reason:
            reason = self.system_message or ""
        if not reason:
            return "%s失败" % self.action
        return "%s失败：%s" % (self.action, reason)


def _signed(hresult: int) -> int:
    """把 HRESULT 统一成有符号整数再比较（pywin32 给的是有符号的，EXCEPINFO.scode 可能是任一种）。"""
    if hresult < 0:
        return hresult
    return hresult - (1 << 32) if hresult & 0x80000000 else hresult


class ACTCTXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("dwFlags", wintypes.DWORD),
        ("lpSource", wintypes.LPCWSTR),
        ("wProcessorArchitecture", wintypes.WORD),
        ("wLangId", wintypes.WORD),
        ("lpAssemblyDirectory", wintypes.LPCWSTR),
        ("lpResourceName", wintypes.LPCWSTR),
        ("lpApplicationName", wintypes.LPCWSTR),
        ("hModule", wintypes.HMODULE),
    ]

    def __init__(self, source: str) -> None:
        super().__init__(cbSize=ctypes.sizeof(ACTCTXW), lpSource=source)


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateActCtxW.restype = wintypes.HANDLE
_kernel32.CreateActCtxW.argtypes = [ctypes.POINTER(ACTCTXW)]
_kernel32.ActivateActCtx.restype = wintypes.BOOL
_kernel32.ActivateActCtx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t)]
_kernel32.DeactivateActCtx.restype = wintypes.BOOL
_kernel32.DeactivateActCtx.argtypes = [wintypes.DWORD, ctypes.c_size_t]
_kernel32.ReleaseActCtx.argtypes = [wintypes.HANDLE]


class ActivationContext:
    """把免注册清单激活在当前线程上。激活上下文是按线程算的，哪个线程要建对象，哪个线程自己激活。

    写法和两个组件的 tests\\python_smoke.py 里的相同。
    """

    def __init__(self, manifest: str) -> None:
        self._manifest = manifest
        self._handle = None
        self._cookie = ctypes.c_size_t()

    def __enter__(self) -> "ActivationContext":
        activation = ACTCTXW(self._manifest)
        self._handle = _kernel32.CreateActCtxW(ctypes.byref(activation))
        if self._handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        if not _kernel32.ActivateActCtx(self._handle, ctypes.byref(self._cookie)):
            raise ctypes.WinError(ctypes.get_last_error())
        return self

    def __exit__(self, *_exc) -> None:
        _kernel32.DeactivateActCtx(0, self._cookie)
        _kernel32.ReleaseActCtx(self._handle)
        self._handle = None


def invoke(action: str, call, *args, **kwargs):
    """执行一次组件调用；失败时抛 ComponentError，带着给用户看的说明。action 写“做什么”，例如“截图”。"""
    try:
        return call(*args, **kwargs)
    except pythoncom.com_error as error:
        hresult, strerror, excepinfo, _argerror = error.args
        if excepinfo and excepinfo[5] is not None:  # 组件给了错误说明：真正的错误码在 scode 里
            raise ComponentError(action, _signed(excepinfo[5]), excepinfo[2] or None) from None
        raise ComponentError(action, _signed(hresult), None, strerror) from None


def _create(action: str, dll: str, progid: str):
    manifest = dll[:-4] + ".manifest"
    if not (os.path.isfile(dll) and os.path.isfile(manifest)):
        raise ComponentError(action, None, "找不到 %s。双击仓库根目录的 start.cmd 会自动构建组件。" % dll)
    try:
        with ActivationContext(manifest):
            return win32com.client.Dispatch(progid)
    except pythoncom.com_error as error:
        raise ComponentError(action, _signed(error.args[0]), None, error.args[1]) from None
    except OSError as error:  # 清单本身有问题
        raise ComponentError(action, None, "激活清单 %s 失败：%s" % (manifest, error)) from None


def capture_object():
    """TestBox.WindowCapture 的晚绑定对象，建在调用线程上。"""
    return _create("加载窗口获取组件", CAPTURE_DLL, CAPTURE_PROGID)


def controller_object():
    """TestBox.InputController 的晚绑定对象，建在调用线程上。创建后不会发出任何输入。"""
    return _create("加载输入模拟组件", INPUT_DLL, INPUT_PROGID)
