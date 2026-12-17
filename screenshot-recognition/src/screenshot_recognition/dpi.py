"""进程 DPI 感知：让窗口矩形和截图都使用物理像素。

Windows 会对未声明 DPI 感知的进程做坐标虚拟化：GetWindowRect 返回逻辑坐标，
屏幕截图也被系统缩放。两者虽然彼此一致，但截图会变糊并损失分辨率。
所以在创建任何窗口之前尽早声明 DPI 感知。
"""
from __future__ import annotations

import ctypes
import logging

logger = logging.getLogger(__name__)

_AWARENESS_NAMES = {0: "unaware", 1: "system", 2: "per-monitor"}

# DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 的句柄值是句柄，不是整数 -4，
# 必须按指针宽度传入，否则在 64 位进程里会被截断。
_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)


def current_dpi_awareness() -> str:
    """返回当前线程的 DPI 感知状态：unaware / system / per-monitor。"""
    user32 = ctypes.windll.user32
    try:
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        context = user32.GetThreadDpiAwarenessContext()
        return _AWARENESS_NAMES.get(
            user32.GetAwarenessFromDpiAwarenessContext(context), "unknown"
        )
    except AttributeError:  # Windows 10 1607 之前没有这两个 API
        return "unknown"


def enable_dpi_awareness() -> str:
    """尽早声明进程 DPI 感知，返回生效的状态。

    DPI 感知在进程生命周期内只能设置一次；已经设置过时直接返回当前状态。
    """
    user32 = ctypes.windll.user32
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if user32.SetProcessDpiAwarenessContext(_PER_MONITOR_AWARE_V2):
            return "per-monitor"
    except AttributeError:
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:  # S_OK
            return "per-monitor"
    except (AttributeError, OSError):
        pass
    try:
        user32.SetProcessDPIAware.restype = ctypes.c_bool
        if user32.SetProcessDPIAware():
            return "system"
    except AttributeError:
        pass
    return current_dpi_awareness()


def system_dpi() -> int:
    """返回系统 DPI（96 表示 100% 缩放）；查询失败时返回 96。"""
    user32 = ctypes.windll.user32
    try:
        return int(user32.GetDpiForSystem())
    except AttributeError:
        return 96


def warn_if_dpi_unaware() -> bool:
    """进程未声明 DPI 感知且系统缩放不是 100% 时给出警告，返回是否存在该问题。"""
    if current_dpi_awareness() != "unaware":
        return False
    dpi = system_dpi()
    if dpi == 96:
        return False
    logger.warning(
        "进程未启用 DPI 感知，系统缩放为 %d%%：窗口坐标和截图会被系统缩放，"
        "截图分辨率低于实际像素。请在创建窗口前调用 enable_dpi_awareness()。",
        round(dpi / 96 * 100),
    )
    return True
