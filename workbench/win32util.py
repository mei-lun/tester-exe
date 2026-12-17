"""少量 Win32 调用（ctypes）：DPI 声明、窗口矩形、光标位置，以及自检用的“不激活”钩子。"""

from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.GetWindowLongPtrW.argtypes = (wintypes.HWND, ctypes.c_int)
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
_user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
_user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
_user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
_user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.IsWindow.argtypes = (wintypes.HWND,)
_user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
_user32.IsIconic.argtypes = (wintypes.HWND,)

# DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 是指针宽度的句柄，不是整数 -4：
# 64 位进程里按整数传会被截断。
_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_AWARENESS_NAMES = {0: "unaware", 1: "system", 2: "per-monitor"}

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
SPI_GETWORKAREA = 0x0030

GWL_EXSTYLE = -20
GW_HWNDNEXT = 2  # Z 序里紧挨着下面的那个窗口
HWND_BOTTOM = 1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
GA_ROOT = 2
WS_EX_TRANSPARENT = 0x00000020  # 分层窗口带上它：鼠标点击穿过去，落到后面的窗口上
WS_EX_TOOLWINDOW = 0x00000080  # 工具窗口：不出现在任务栏上
WS_EX_LAYERED = 0x00080000
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000  # 带着它的窗口显示时不抢焦点；要在窗口创建的时候带上才靠得住，见 no_activation
LWA_ALPHA = 2


def current_dpi_awareness() -> str:
    """当前线程的 DPI 感知状态：unaware / system / per-monitor / unknown。"""
    try:
        _user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        _user32.GetAwarenessFromDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        _user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        context = _user32.GetThreadDpiAwarenessContext()
        return _AWARENESS_NAMES.get(_user32.GetAwarenessFromDpiAwarenessContext(context), "unknown")
    except AttributeError:  # Windows 10 1607 之前没有这些接口
        return "unknown"


def enable_dpi_awareness() -> str:
    """尽早声明进程 DPI 感知，返回生效的状态。

    没有声明时 Windows 会对坐标做虚拟化：窗口矩形和截图都是逻辑坐标，还会被系统缩放。
    DPI 感知在进程生命周期内只能设置一次，已经设置过时直接返回当前状态。
    """
    try:
        _user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        _user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if _user32.SetProcessDpiAwarenessContext(_PER_MONITOR_AWARE_V2):
            return "per-monitor"
    except AttributeError:
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:  # S_OK
            return "per-monitor"
    except (AttributeError, OSError):
        pass
    try:
        _user32.SetProcessDPIAware.restype = ctypes.c_bool
        if _user32.SetProcessDPIAware():
            return "system"
    except AttributeError:
        pass
    return current_dpi_awareness()


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """整个窗口在屏幕上的矩形 (left, top, right, bottom)，物理像素。窗口已经不在了时全是 0。"""
    rect = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def client_rect(hwnd: int) -> tuple[int, int, int, int]:
    """客户区在屏幕上的矩形 (left, top, right, bottom)，物理像素。"""
    rect = wintypes.RECT()
    origin = wintypes.POINT(0, 0)
    _user32.GetClientRect(hwnd, ctypes.byref(rect))
    _user32.ClientToScreen(hwnd, ctypes.byref(origin))
    return origin.x, origin.y, origin.x + rect.right, origin.y + rect.bottom


def cursor_pos() -> tuple[int, int]:
    point = wintypes.POINT()
    _user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def desktop_rect() -> tuple[int, int, int, int]:
    """所有显示器合起来的桌面范围 (left, top, right, bottom)。"""
    left = _user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    top = _user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    return (left, top, left + _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN), top + _user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))


def work_area() -> tuple[int, int, int, int]:
    """主屏幕去掉任务栏以后的矩形 (left, top, right, bottom)。"""
    rect = wintypes.RECT()
    _user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
    return rect.left, rect.top, rect.right, rect.bottom


def root_window(hwnd: int) -> int:
    """所在的最外层窗口。Tk 的顶层窗口外面还套着一层带标题栏的窗口，样式和截图都要认那一层。"""
    _user32.GetAncestor.restype = wintypes.HWND
    _user32.GetAncestor.argtypes = (wintypes.HWND, ctypes.c_uint)
    return _user32.GetAncestor(hwnd, GA_ROOT) or hwnd


def extended_style(hwnd: int) -> int:
    return _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF


def layered_alpha(hwnd: int) -> int:
    """分层窗口的不透明度 0..255（不是分层窗口、或者没设过整窗透明度时返回 255）。"""
    colour, alpha, flags = wintypes.COLORREF(), wintypes.BYTE(), wintypes.DWORD()
    _user32.GetLayeredWindowAttributes.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.COLORREF), ctypes.POINTER(wintypes.BYTE), ctypes.POINTER(wintypes.DWORD))
    if not _user32.GetLayeredWindowAttributes(hwnd, ctypes.byref(colour), ctypes.byref(alpha), ctypes.byref(flags)) or not flags.value & LWA_ALPHA:
        return 255
    return alpha.value


def make_click_through(hwnd: int) -> None:
    """给分层窗口加上“点击穿透”，并把它压到最底层。配合整窗透明度 0，这个窗口在桌面上既看不见也点不到。"""
    style = _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style | WS_EX_TRANSPARENT)
    _user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)


def is_behind(hwnd: int, reference: int) -> bool:
    """hwnd 是不是排在 reference 的后面（Z 序更低）。reference 不存在时返回 False。"""
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindow.argtypes = (wintypes.HWND, ctypes.c_uint)
    current = _user32.GetWindow(reference, GW_HWNDNEXT)
    while current:
        if current == hwnd:
            return True
        current = _user32.GetWindow(current, GW_HWNDNEXT)
    return False


RDW_INVALIDATE, RDW_ERASE, RDW_UPDATENOW, RDW_ALLCHILDREN, RDW_FRAME = 0x0001, 0x0004, 0x0100, 0x0080, 0x0400


def redraw_now(hwnd: int) -> None:
    """让窗口和它里面的所有子窗口全部作废并立刻重画。被别的窗口完全盖住、或者完全透明时，局部重画不一定都画出来。"""
    _user32.RedrawWindow(hwnd, None, None, RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW | RDW_FRAME)


def foreground_window() -> int:
    return _user32.GetForegroundWindow() or 0


def is_window(hwnd: int) -> bool:
    """这个句柄现在是不是一个窗口。"""
    _user32.IsWindow.argtypes = (wintypes.HWND,)
    _user32.IsWindow.restype = wintypes.BOOL
    return bool(_user32.IsWindow(hwnd))


PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ACCESS_DENIED = 5
STILL_ACTIVE = 259


def process_exists(pid: int) -> bool:
    """进程是否还在运行。系统不让打开它（权限更高）时也算还在。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def active_window() -> int:
    """本线程的活动窗口；本线程没有窗口是活动窗口时为 0。"""
    _user32.GetActiveWindow.restype = wintypes.HWND
    return _user32.GetActiveWindow() or 0


def focus_window() -> int:
    """本线程里有键盘焦点的窗口；没有时为 0。"""
    _user32.GetFocus.restype = wintypes.HWND
    return _user32.GetFocus() or 0


def restore_foreground(hwnd: int) -> bool:
    """前台窗口被清空时（no_activation 拒绝了一次激活以后可能这样），把它还给 hwnd。

    用户已经换了别的窗口（前台不是空的）时不动：那是用户自己的选择。hwnd 已经不存在时也做不了。
    """
    if not hwnd or not _user32.IsWindow(hwnd):
        return False
    current = foreground_window()
    if current != 0:
        return current == hwnd
    return bool(_user32.SetForegroundWindow(hwnd))


def activate_window(hwnd: int) -> bool:
    """Restore and activate a target window before sending foreground keyboard input."""
    if not hwnd or not _user32.IsWindow(hwnd):
        return False
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    return foreground_window() == hwnd or bool(_user32.SetForegroundWindow(hwnd))


WH_CBT = 5
HCBT_CREATEWND, HCBT_ACTIVATE, HCBT_SETFOCUS = 3, 5, 9
_HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t)


@contextlib.contextmanager
def no_activation():
    """这段代码里，本线程新建的最外层窗口一出生就带 WS_EX_NOACTIVATE，而且本线程的窗口成不了活动窗口、拿不到键盘焦点。

    做法是文档 CBTProc 写明的两条：在本线程装一个 WH_CBT 钩子；系统要激活窗口或者设置键盘焦点之前会先问它，
    返回 1 就拒绝。窗口刚建出来、还没显示的时候钩子也会被问到（HCBT_CREATEWND，这时窗口已经存在），趁机加上样式。
    只管本线程，别人的窗口不受影响。

    为什么需要它：Tk 第一次显示顶层窗口时会自己去动前台，那是程序化的，事后加的 WS_EX_NOACTIVATE 拦不住
    （文档写明那种窗口仍然可以被 SetActiveWindow / SetForegroundWindow 激活）。自检靠它不抢用户正在用的窗口。
    """
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    user32.SetWindowsHookExW.restype = wintypes.HANDLE
    user32.SetWindowsHookExW.argtypes = (ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD)
    user32.CallNextHookEx.restype = ctypes.c_ssize_t
    user32.CallNextHookEx.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t)
    user32.UnhookWindowsHookEx.argtypes = (wintypes.HANDLE,)
    user32.GetParent.restype = wintypes.HWND
    user32.GetParent.argtypes = (wintypes.HWND,)
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    def procedure(code, wparam, lparam):
        try:
            if code in (HCBT_ACTIVATE, HCBT_SETFOCUS):
                return 1  # 拒绝：不成为活动窗口，不拿键盘焦点
            if code == HCBT_CREATEWND and not user32.GetParent(wparam):
                # 最外层的窗口：带着“不激活”出生，显示它的时候系统就不会去动前台。
                user32.SetWindowLongPtrW(wparam, GWL_EXSTYLE, user32.GetWindowLongPtrW(wparam, GWL_EXSTYLE) | WS_EX_NOACTIVATE)
        except Exception:  # noqa: BLE001 - 钩子里不能让异常漏出去
            pass
        return user32.CallNextHookEx(None, code, wparam, lparam)

    callback = _HOOKPROC(procedure)
    handle = user32.SetWindowsHookExW(WH_CBT, callback, None, kernel32.GetCurrentThreadId())
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        user32.UnhookWindowsHookEx(handle)
        del callback  # 钩子卸下以后才能放掉回调
