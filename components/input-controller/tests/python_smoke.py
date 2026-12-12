"""TestBox.InputController 的 Python 冒烟测试（pywin32）。

不向系统发送任何输入：只读属性、改设置、Arm/ReleaseAll/Disarm，以及“未 Arm 时动作被拒绝”。
检查的是真实宿主会走的路径：按 ProgID 激活、晚绑定、失败时 com_error 里带着的信息、进程能正常退出。

用法（在装了 pywin32 的环境里）：
    python tests\\python_smoke.py                 # 免注册：按 bin\\x64\\TestBox.InputController.manifest 激活
    python tests\\python_smoke.py --registered    # 走注册表：需要先 regsvr32 /s /n /i:user bin\\x64\\TestBox.InputController.dll
    python tests\\python_smoke.py --dll-dir DIR   # 指定 DLL 和清单所在目录
"""

import ctypes
import os
import sys
from ctypes import wintypes

import pythoncom
import win32com.client

INPUT_E_NOT_ARMED = 0x80040200
INPUT_E_INVALID_STATE = 0x80040206
DISP_E_EXCEPTION = 0x80020009
E_INVALIDARG = 0x80070057
DISP_E_TYPEMISMATCH = 0x80020005


def signed(hresult):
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

    def __init__(self, source):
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
    """把免注册清单激活在当前线程上；用完必须按相反顺序关掉。

    这是 Python 这类不能自带清单的宿主使用免注册 COM 的办法：清单里的 <file name="..."> 相对清单所在目录解析。
    """

    def __init__(self, manifest):
        activation = ACTCTXW(str(manifest))
        self.handle = _kernel32.CreateActCtxW(ctypes.byref(activation))
        if self.handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self.cookie = ctypes.c_size_t()
        if not _kernel32.ActivateActCtx(self.handle, ctypes.byref(self.cookie)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        _kernel32.DeactivateActCtx(0, self.cookie)
        _kernel32.ReleaseActCtx(self.handle)
        self.handle = None


def expect(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok   " + message)


def failed_call(action):
    """执行一个应当失败的调用，返回 pywin32 抛出的 com_error。"""
    try:
        action()
    except pythoncom.com_error as error:
        return error
    raise AssertionError("the call unexpectedly succeeded")


def scode_of(error):
    """com_error 里组件真正的错误码。"""
    return signed(error.args[2][5])


def main(argv):
    registered = "--registered" in argv
    dll_directory = None
    if "--dll-dir" in argv:
        dll_directory = argv[argv.index("--dll-dir") + 1]
    if dll_directory is None:
        dll_directory = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "x64")

    context = None
    if not registered:
        manifest = os.path.abspath(os.path.join(dll_directory, "TestBox.InputController.manifest"))
        expect(os.path.isfile(manifest), "manifest exists: " + manifest)
        context = ActivationContext(manifest)

    pythoncom.CoInitialize()
    controller = None
    try:
        # 按 ProgID 激活。Dispatch 返回的是晚绑定对象：每个属性、方法都经 IDispatch 走。
        controller = win32com.client.Dispatch("TestBox.InputController")
        expect(controller.Version == "0.1.0", "Version is 0.1.0")
        expect(controller.KeyTableVersion == 1, "KeyTableVersion is 1")
        expect(controller.Armed is False, "not armed after creation")
        expect(controller.Connected is True, "SendInput backend needs no device")
        expect(controller.MoveToEnabled is False, "MoveTo is off by default")
        expect(list(controller.HeldKeys) == [], "HeldKeys is an empty array")
        expect(controller.SupportsScroll is False, "scrolling is reported as unsupported")

        # 未 Arm 时动作被拒绝。pywin32 把 IDispatch 的 EXCEPINFO 放进 com_error 的第三个参数：
        # (wCode, source, description, helpFile, helpContext, scode)，scode 才是组件的错误码。
        error = failed_call(lambda: controller.Click("left"))
        hresult, _, excepinfo, _ = error.args
        expect(signed(hresult) == signed(DISP_E_EXCEPTION), "late-bound failure raises com_error with DISP_E_EXCEPTION")
        expect(signed(excepinfo[5]) == signed(INPUT_E_NOT_ARMED), "excepinfo carries INPUT_E_NOT_ARMED")
        expect("arms the controller" in (excepinfo[2] or ""), "excepinfo carries the description: " + repr(excepinfo[2]))
        expect(excepinfo[1] == "TestBox.InputController", "excepinfo carries the source name")

        # 参数类型不对：类型库在调用组件之前就拒绝了（DISP_E_TYPEMISMATCH，指出是第几个参数）。
        error = failed_call(lambda: controller.KeyTapWith("s", "shift"))
        expect(signed(error.args[0]) == signed(DISP_E_TYPEMISMATCH) and error.args[3] == 2,
               "a bad argument type is rejected by the type library (DISP_E_TYPEMISMATCH, argument 2)")

        # 组件自己检查出来的参数错误：E_INVALIDARG。
        error = failed_call(lambda: controller.KeyTap("no-such-key"))
        expect(scode_of(error) == signed(E_INVALIDARG), "an unknown key name surfaces E_INVALIDARG")
        expect("unknown key name" in (error.args[2][2] or ""), "E_INVALIDARG carries a description")

        # Python 元组会转成 SAFEARRAY。这里还没有 Arm，所以结果是 NOT_ARMED，不会发出输入。
        error = failed_call(lambda: controller.KeyTapWith("s", ("ctrl", "shift")))
        expect(scode_of(error) == signed(INPUT_E_NOT_ARMED), "a Python tuple is accepted as the modifiers array")

        # 设置只能在未 Arm 时修改。
        controller.MaxTextLength = 64
        expect(controller.MaxTextLength == 64, "MaxTextLength was set to 64")
        controller.MaxTextLength = 128

        # Arm → 释放 → Disarm：没有按下过的键，不会发出任何输入。
        controller.Arm("python smoke")
        expect(controller.Armed is True, "armed")
        expect(controller.ArmContext == "python smoke", "ArmContext keeps the context string")
        error = failed_call(lambda: setattr(controller, "MaxTextLength", 64))
        expect(scode_of(error) == signed(INPUT_E_INVALID_STATE), "settings are rejected while armed (INPUT_E_INVALID_STATE)")
        expect(controller.ReleaseAll() is True, "ReleaseAll confirms")
        expect(controller.Disarm() is True, "Disarm confirms")
        expect(controller.Armed is False, "disarmed")
        expect(controller.ReleaseConfirmed is True, "release confirmed")
        expect(controller.Shutdown() is True, "Shutdown confirms")
        expect(controller.ShuttingDown is True, "object is shut down")
    finally:
        controller = None
        pythoncom.CoUninitialize()
        if context is not None:
            context.close()
    print("python smoke (%s): all checks passed" % ("registered" if registered else "registration-free"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
