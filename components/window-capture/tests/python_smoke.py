"""TestBox.WindowCapture 的 Python 冒烟测试（pywin32）。

用 ctypes 建几个测试窗口：不抢焦点（WS_EX_NOACTIVATE，用 SW_SHOWNOACTIVATE 显示）、不置顶，用完立即销毁。
客户区画成四个纯色方块，截回来的像素可以逐个核对。检查的是真实宿主会走的路径：按 ProgID 激活、晚绑定、
对象数组、三种后端取像素、失败时 com_error 里带着的信息、进程能正常退出。不发送任何输入。

用法（在装了 pywin32 的环境里）：
    python tests\\python_smoke.py                 # 免注册：按 bin\\x64\\TestBox.WindowCapture.manifest 激活
    python tests\\python_smoke.py --registered    # 走注册表：需要先 regsvr32 /s /n /i:user bin\\x64\\TestBox.WindowCapture.dll
    python tests\\python_smoke.py --dll-dir DIR   # 指定 DLL 和清单所在目录
"""

import ctypes
import os
import struct
import sys
import tempfile
import time
from ctypes import wintypes

import pythoncom
import win32com.client

CAPTURE_E_UNSUPPORTED_BACKEND = 0x80040300
CAPTURE_E_UNSUPPORTED_AREA = 0x80040301
CAPTURE_E_WINDOW_LOST = 0x80040302
CAPTURE_E_NOT_CAPTURABLE = 0x80040303
DISP_E_EXCEPTION = 0x80020009
DISP_E_TYPEMISMATCH = 0x80020005

WS_POPUP = 0x80000000
WS_EX_APPWINDOW = 0x00040000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SW_SHOWNOACTIVATE = 4
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 1
GA_ROOT = 2
PER_MONITOR_AWARE_V2 = -4  # DPI_AWARENESS_CONTEXT 是指针宽度的句柄，不是普通的负整数
# GetSystemMetrics：虚拟桌面的位置和大小（所有显示器合起来）。
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79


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


# ---- 测试窗口 ----

_user32 = ctypes.WinDLL("user32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_ubyte * 32),
    ]


_user32.DefWindowProcW.restype = LRESULT
_user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_user32.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.CreateWindowExW.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HANDLE,
                                    wintypes.HINSTANCE, wintypes.LPVOID)
_user32.BeginPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
_user32.EndPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
_user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
_user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
_user32.UpdateWindow.argtypes = (wintypes.HWND,)
_user32.DestroyWindow.argtypes = (wintypes.HWND,)
_user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
_user32.WindowFromPoint.restype = wintypes.HWND
_user32.WindowFromPoint.argtypes = (wintypes.POINT,)
_user32.GetAncestor.restype = wintypes.HWND
_user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
_user32.GetThreadDpiAwarenessContext.restype = wintypes.HANDLE
_user32.AreDpiAwarenessContextsEqual.restype = wintypes.BOOL
_user32.AreDpiAwarenessContextsEqual.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
_user32.FillRect.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HANDLE)

_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_gdi32.CreateSolidBrush.restype = wintypes.HANDLE
_gdi32.CreateSolidBrush.argtypes = (wintypes.DWORD,)
_gdi32.DeleteObject.argtypes = (wintypes.HANDLE,)

# 四个方块的 RGB 颜色：左上、右上、左下、右下。
QUADRANT_COLORS = ((200, 40, 40), (40, 200, 40), (40, 40, 200), (200, 200, 200))
# 同一组颜色的 BGR 顺序：帧里的像素就是按 B、G、R 存的。
QUADRANT_BGR = tuple((blue, green, red) for red, green, blue in QUADRANT_COLORS)


def _paint(handle, dc):
    """把客户区画成四个纯色方块。"""
    client = wintypes.RECT()
    _user32.GetClientRect(handle, ctypes.byref(client))
    middle_x = (client.right - client.left) // 2
    middle_y = (client.bottom - client.top) // 2
    quadrants = (
        (0, 0, middle_x, middle_y),
        (middle_x, 0, client.right, middle_y),
        (0, middle_y, middle_x, client.bottom),
        (middle_x, middle_y, client.right, client.bottom),
    )
    for (red, green, blue), (left, top, right, bottom) in zip(QUADRANT_COLORS, quadrants):
        brush = _gdi32.CreateSolidBrush(red | (green << 8) | (blue << 16))
        _user32.FillRect(dc, ctypes.byref(wintypes.RECT(left, top, right, bottom)), brush)
        _gdi32.DeleteObject(brush)


@WNDPROC
def _procedure(handle, message, wparam, lparam):
    if message == WM_ERASEBKGND:
        return 1
    if message == WM_PAINT:
        paint = PAINTSTRUCT()
        _user32.BeginPaint(handle, ctypes.byref(paint))
        _paint(handle, paint.hdc)
        _user32.EndPaint(handle, ctypes.byref(paint))
        return 0
    if message == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    return _user32.DefWindowProcW(handle, message, wparam, lparam)


def _sample_points(width, height):
    return ((width // 4, height // 4), (width * 3 // 4, height // 4), (width // 4, height * 3 // 4),
            (width * 3 // 4, height * 3 // 4))


class TestWindow:
    """画成四个纯色方块的弹出窗口。尺寸 202×150：202*3 = 606，每行要补 2 个字节，顺便核对 Stride。"""

    WIDTH, HEIGHT = 202, 150
    STRIDE = (WIDTH * 3 + 3) // 4 * 4
    CLASS_NAME = "TestBoxCaptureSmokeWindow"
    _registered = False

    def __init__(self, x, y, title, show=True, in_taskbar=False, style=WS_POPUP):
        """in_taskbar 为 true 时算应用窗口（会出现在 ListWindowsForPid 里）；否则是工具窗口，被当作辅助窗口排除。"""
        TestWindow._register()
        extended = WS_EX_NOACTIVATE | (WS_EX_APPWINDOW if in_taskbar else WS_EX_TOOLWINDOW)
        self.handle = _user32.CreateWindowExW(extended, TestWindow.CLASS_NAME, title, style, x, y, TestWindow.WIDTH,
                                              TestWindow.HEIGHT, None, None, _kernel32.GetModuleHandleW(None), None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if show:
            _user32.ShowWindow(self.handle, SW_SHOWNOACTIVATE)
            _user32.UpdateWindow(self.handle)

    @classmethod
    def _register(cls):
        if cls._registered:
            return
        window_class = WNDCLASSW(lpfnWndProc=_procedure, hInstance=_kernel32.GetModuleHandleW(None),
                                 lpszClassName=cls.CLASS_NAME)
        if not _user32.RegisterClassW(ctypes.byref(window_class)):
            raise ctypes.WinError(ctypes.get_last_error())
        cls._registered = True

    def close(self):
        if self.handle:
            _user32.DestroyWindow(self.handle)
            self.handle = None


def has_pattern(frame):
    """四个采样点是不是画上去的颜色。截到的区域必须正好是客户区（或者客户区等于窗口）。"""
    pixels = frame.Pixels
    for (x, y), wanted in zip(_sample_points(frame.Width, frame.Height), QUADRANT_BGR):
        offset = y * frame.Stride + x * 3
        if tuple(pixels[offset:offset + 3]) != wanted:
            return False
    return True


def wait_for_composition(capture, handle):
    """PrintWindow 取的是桌面的合成结果，窗口刚显示时还没有：等到截到画面为止，最多等 2 秒。"""
    for _ in range(80):
        client = capture.Capture(handle, "print_window", "client")
        if has_pattern(client):
            whole = capture.Capture(handle, "print_window")
            # 没有边框的窗口两种区域一样大，整窗口也得截得到画面；带边框的窗口只看客户区。
            if (whole.Width, whole.Height) != (client.Width, client.Height) or has_pattern(whole):
                return True
        time.sleep(0.025)
    return False


def is_unobstructed(handle):
    """四个采样点上最前面的窗口是不是测试窗口自己。不是的话 screen_region 会截到遮挡它的内容。"""
    for x, y in _sample_points(TestWindow.WIDTH, TestWindow.HEIGHT):
        point = wintypes.POINT(x, y)
        _user32.ClientToScreen(handle, ctypes.byref(point))
        front = _user32.WindowFromPoint(point)
        if front != handle and _user32.GetAncestor(front, GA_ROOT) != handle:
            return False
    return True


def own_create_time():
    """本进程的创建时间（1970-01-01 起的秒数），用 GetProcessTimes 另算一遍，好和组件给的比对。"""
    creation, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    # 伪句柄 -1 要按指针宽度传递：声明好类型，ctypes 才不会把它截成 32 位。
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    if not _kernel32.GetProcessTimes(_kernel32.GetCurrentProcess(), ctypes.byref(creation), ctypes.byref(exited),
                                     ctypes.byref(kernel), ctypes.byref(user)):
        raise ctypes.WinError(ctypes.get_last_error())
    ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    return (ticks - 116444736000000000) / 1e7  # FILETIME 从 1601 年起算，100 纳秒为单位


# ---- 检查 ----

_checks = 0


def passed(message):
    global _checks
    _checks += 1
    print("ok   " + message)


def expect(condition, message):
    if not condition:
        raise AssertionError(message)
    passed(message)


def objects(array):
    """对象数组（SAFEARRAY(VARIANT)，每个元素带一个引用）转成晚绑定对象的列表。"""
    return [win32com.client.Dispatch(item) for item in array]


def failed_call(action, code, message):
    """执行一个应当以 code 失败的调用，返回 EXCEPINFO；成功或者错误码不对都算测试失败。"""
    try:
        action()
    except pythoncom.com_error as error:
        hresult, _, excepinfo, _ = error.args
        if signed(hresult) != signed(DISP_E_EXCEPTION) or signed(excepinfo[5]) != signed(code):
            raise AssertionError("%s: expected 0x%08X through DISP_E_EXCEPTION, got %r" % (message, signed(code) & 0xFFFFFFFF, error.args))
        passed(message)
        return excepinfo
    raise AssertionError("the call unexpectedly succeeded: " + message)


def exercise(capture):
    """全部检查。局部的 COM 对象在函数返回时全部放掉，早于 CoUninitialize。"""
    pid = os.getpid()
    expect(capture.Version == "0.1.0", "Version is 0.1.0")

    # 这个 Python 进程自己没有声明 DPI 感知：组件替它声明成 Per-Monitor V2，下面的坐标都是物理像素。
    expect(_user32.AreDpiAwarenessContextsEqual(_user32.GetThreadDpiAwarenessContext(), wintypes.HANDLE(PER_MONITOR_AWARE_V2)),
           "the component declares Per-Monitor V2 DPI awareness for the host")

    desktop = tuple(capture.DesktopRect)
    left, top, width, height = (_user32.GetSystemMetrics(index) for index in (SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN))
    expect(desktop == (left, top, left + width, top + height), "DesktopRect is the whole virtual desktop: %r" % (desktop,))

    # ---- 找进程 ----
    name = os.path.splitext(os.path.basename(sys.executable))[0]
    expect(pid in capture.FindPidsByProcessName(name), "FindPidsByProcessName finds this process by name, without .exe")
    expect(pid in capture.FindPidsByProcessName(name.upper() + ".EXE"), "FindPidsByProcessName ignores case and the .exe suffix")
    expect(capture.FindPidsByProcessName("no-such-process-testbox") == (), "an unknown process name gives an empty array")
    expect(capture.GetProcessName(pid).lower() == (name + ".exe").lower(), "GetProcessName gives the executable file name")
    expect(abs(capture.GetProcessCreateTime(pid) - own_create_time()) < 0.01, "GetProcessCreateTime agrees with GetProcessTimes")

    # ---- 找窗口 ----
    windows = []
    try:
        app = TestWindow(40, 40, "  TestBox smoke A  ", in_taskbar=True)
        untitled = TestWindow(40, 300, "", in_taskbar=True)
        tool = TestWindow(300, 40, "TestBox smoke tool")  # 工具窗口：不算应用窗口
        hidden = TestWindow(40, 500, "TestBox smoke hidden", show=False)
        windows += [app, untitled, tool, hidden]
        handle = app.handle

        by_handle = {info.Handle: info for info in objects(capture.ListWindowsForPid(pid))}
        expect(set(by_handle) == {app.handle, untitled.handle}, "ListWindowsForPid lists the application windows only (tool and hidden windows are left out)")
        info = by_handle[handle]
        expect(info.Pid == pid and info.Title == "TestBox smoke A" and info.ClassName == TestWindow.CLASS_NAME, "a window record carries pid, trimmed title and class name")
        expect((info.Left, info.Top, info.Right, info.Bottom) == (40, 40, 40 + TestWindow.WIDTH, 40 + TestWindow.HEIGHT), "a window record's rectangle is in physical pixels")
        expect([item.Handle for item in objects(capture.FindWindowsByTitle(pid, "SMOKE a"))] == [handle], "FindWindowsByTitle narrows by title, case-insensitively")
        expect(objects(capture.FindWindowsByTitle(pid, "nothing")) == [], "FindWindowsByTitle with no match gives an empty array")
        expect(len(objects(capture.FindWindowsByTitle(pid, ""))) == 2, "FindWindowsByTitle with an empty title keeps every window")
        single = capture.GetWindowInfo(handle)
        expect(single.Title == "TestBox smoke A" and single.DisplayTitle == "TestBox smoke A", "GetWindowInfo describes one window")
        expect((single.Width, single.Height) == (TestWindow.WIDTH, TestWindow.HEIGHT), "GetWindowInfo gives width and height")
        fallback = capture.GetWindowInfo(untitled.handle)
        expect(fallback.Title == "" and fallback.DisplayTitle == "%s (hwnd=%d)" % (TestWindow.CLASS_NAME, untitled.handle), "DisplayTitle falls back to the class name and handle")

        mine = [process for process in objects(capture.ListProcessesWithWindows()) if process.Pid == pid]
        expect(len(mine) == 1 and mine[0].WindowCount == 2 and mine[0].Name.lower() == (name + ".exe").lower(), "ListProcessesWithWindows counts the two titled windows of this process")
        expect(capture.GetProcessName(0) == "" and capture.GetProcessCreateTime(0) == 0, "a process that cannot be opened gives an empty name and time 0")

        # 失败的调用：pywin32 把 IDispatch 的 EXCEPINFO 放进 com_error 的第三个参数：
        # (wCode, source, description, helpFile, helpContext, scode)，scode 才是组件的错误码。
        excepinfo = failed_call(lambda: capture.GetWindowInfo(-5), CAPTURE_E_WINDOW_LOST, "GetWindowInfo on a dead handle surfaces CAPTURE_E_WINDOW_LOST")
        expect("窗口句柄已失效" in (excepinfo[2] or ""), "the failure carries its description: " + repr(excepinfo[2]))
        expect(excepinfo[1] == "TestBox.WindowCapture", "the failure carries the source name")
        try:
            capture.Capture("not a handle", "print_window")
            raise AssertionError("the call unexpectedly succeeded")
        except pythoncom.com_error as error:
            expect(signed(error.args[0]) == signed(DISP_E_TYPEMISMATCH) and error.args[3] == 1, "a bad argument type is rejected by the type library (DISP_E_TYPEMISMATCH, argument 1)")

        # ---- 核对句柄 ----
        target = capture.CreateTarget(handle, pid)
        expect(target.Handle == handle and target.Pid == pid and abs(target.CreateTime - own_create_time()) < 0.01, "CreateTarget records handle, pid and the process creation time")
        expect(target.Validate() is None, "Validate passes while the window is alive")
        expect(capture.ValidateWindow(handle, pid) == pid and capture.ValidateWindow(handle) == pid, "ValidateWindow returns the owning pid (expectedPid defaults to 0: no check)")
        failed_call(lambda: capture.ValidateWindow(handle, pid + 1), CAPTURE_E_WINDOW_LOST, "ValidateWindow rejects a handle that belongs to another pid")
        failed_call(lambda: capture.CreateTarget(handle, pid + 1), CAPTURE_E_WINDOW_LOST, "CreateTarget refuses a mismatching pid")

        # ---- 截图 ----
        expect(wait_for_composition(capture, handle), "the test window shows up in the composed desktop")
        rectangle = (40, 40, 40 + TestWindow.WIDTH, 40 + TestWindow.HEIGHT)
        for backend, areas in (("window_dc", ("client",)), ("print_window", ("window", "client")), ("screen_region", ("window", "client"))):
            for area in areas:
                frame = capture.Capture(handle, backend, area)
                label = "%s / %s" % (backend, area)
                expect((frame.Width, frame.Height, frame.Stride) == (TestWindow.WIDTH, TestWindow.HEIGHT, TestWindow.STRIDE) and
                       (frame.Left, frame.Top, frame.Right, frame.Bottom) == rectangle, label + ": size, stride and screen rectangle")
                expect(frame.Backend == backend and frame.Area == area and len(frame.Pixels) == TestWindow.STRIDE * TestWindow.HEIGHT, label + ": backend, area and pixel count")
                if backend != "screen_region" or is_unobstructed(handle):
                    expect(has_pattern(frame), label + ": the four painted quadrants come back as BGR pixels")
                else:
                    print("skip %s: the test window is covered by another window" % label)
        frame = capture.Capture(handle, "print_window", "client", pid, False)
        expect(frame.Area == "client" and has_pattern(frame), "Capture accepts expectedPid and fullContent=False")
        frame = capture.Capture(handle, "print_window")
        expect(frame.Area == "window" and has_pattern(frame), "Capture defaults to area window with fullContent on")

        excepinfo = failed_call(lambda: capture.Capture(handle, "nope"), CAPTURE_E_UNSUPPORTED_BACKEND, "an unknown backend surfaces CAPTURE_E_UNSUPPORTED_BACKEND")
        expect("window_dc, print_window, screen_region" in (excepinfo[2] or ""), "the failure lists the supported backends")
        failed_call(lambda: capture.Capture(handle, "window_dc"), CAPTURE_E_UNSUPPORTED_AREA, "window_dc cannot capture the whole window (CAPTURE_E_UNSUPPORTED_AREA)")
        failed_call(lambda: capture.Capture(handle, "print_window", "screen"), CAPTURE_E_UNSUPPORTED_AREA, "an unknown area surfaces CAPTURE_E_UNSUPPORTED_AREA")
        failed_call(lambda: capture.Capture(handle, "print_window", "window", pid + 1), CAPTURE_E_WINDOW_LOST, "Capture rejects a handle that belongs to another pid")
        failed_call(lambda: capture.Capture(-5, "print_window"), CAPTURE_E_WINDOW_LOST, "Capture on a dead handle surfaces CAPTURE_E_WINDOW_LOST")

        path = os.path.join(tempfile.gettempdir(), "testbox-capture-smoke.bmp")
        capture.Capture(handle, "print_window").SaveAsBmp(path)
        with open(path, "rb") as file:
            bitmap = file.read()
        os.remove(path)
        expect(bitmap[:2] == b"BM" and struct.unpack_from("<iiHH", bitmap, 18) == (TestWindow.WIDTH, TestWindow.HEIGHT, 1, 24) and
               len(bitmap) == 54 + TestWindow.STRIDE * TestWindow.HEIGHT, "SaveAsBmp writes a 24-bit BMP of the frame")

        # 没显示的窗口：读屏幕表面的两个后端拒绝。print_window 不拒绝，但在这台机器上得到的是整帧空白。
        failed_call(lambda: capture.Capture(hidden.handle, "window_dc", "client"), CAPTURE_E_NOT_CAPTURABLE, "a hidden window cannot be read from the screen surface (window_dc)")
        failed_call(lambda: capture.Capture(hidden.handle, "screen_region"), CAPTURE_E_NOT_CAPTURABLE, "a hidden window is not on the screen (screen_region)")
        blank = capture.Capture(hidden.handle, "print_window")
        expect((blank.Width, blank.Height) == (TestWindow.WIDTH, TestWindow.HEIGHT), "print_window on a hidden window succeeds: success does not mean usable pixels")

        # 在桌面范围之外的窗口：只有 print_window 能取到画面。
        off_screen = TestWindow(desktop[2] + 300, desktop[3] + 300, "TestBox smoke off-screen")
        windows.append(off_screen)
        failed_call(lambda: capture.Capture(off_screen.handle, "window_dc", "client"), CAPTURE_E_NOT_CAPTURABLE, "window_dc refuses a window outside the desktop (CAPTURE_E_NOT_CAPTURABLE)")
        failed_call(lambda: capture.Capture(off_screen.handle, "screen_region"), CAPTURE_E_NOT_CAPTURABLE, "screen_region refuses a window outside the desktop")
        expect(wait_for_composition(capture, off_screen.handle), "an off-screen window shows up in the composed desktop")
        frame = capture.Capture(off_screen.handle, "print_window")
        expect(has_pattern(frame) and (frame.Left, frame.Top) == (desktop[2] + 300, desktop[3] + 300), "print_window captures a window that is entirely outside the desktop")

        # 窗口关掉之后，记下的目标随之失效。
        app.close()
        failed_call(target.Validate, CAPTURE_E_WINDOW_LOST, "the target stops validating once its window is gone")
        failed_call(lambda: capture.GetWindowInfo(handle), CAPTURE_E_WINDOW_LOST, "GetWindowInfo on the closed window surfaces CAPTURE_E_WINDOW_LOST")
    finally:
        for window in windows:
            window.close()


def main(argv):
    registered = "--registered" in argv
    dll_directory = None
    if "--dll-dir" in argv:
        dll_directory = argv[argv.index("--dll-dir") + 1]
    if dll_directory is None:
        dll_directory = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "x64")

    context = None
    if not registered:
        manifest = os.path.abspath(os.path.join(dll_directory, "TestBox.WindowCapture.manifest"))
        expect(os.path.isfile(manifest), "manifest exists: " + manifest)
        context = ActivationContext(manifest)

    pythoncom.CoInitialize()
    capture = None
    try:
        # 按 ProgID 激活。Dispatch 返回的是晚绑定对象：每个属性、方法都经 IDispatch 走。
        capture = win32com.client.Dispatch("TestBox.WindowCapture")
        exercise(capture)
    finally:
        capture = None
        pythoncom.CoUninitialize()
        if context is not None:
            context.close()
    print("python smoke (%s): %d checks passed" % ("registered" if registered else "registration-free", _checks))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
