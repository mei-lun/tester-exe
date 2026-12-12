"""进程与顶层窗口枚举：按 PID 找到目标窗口。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from dataclasses import dataclass
import logging

import win32gui
import win32process

logger = logging.getLogger(__name__)

# 输入法（如 MSCTFIME Composition）、工具提示、窗口阴影这类辅助窗口也属于目标进程，
# 但不是用户想采集的窗口，枚举时直接排除。
UTILITY_CLASS_PREFIXES = ("MSCTFIME", "IME", "tooltips_class32", "SysShadow")
GWL_EXSTYLE = -20
WS_EX_APPWINDOW = 0x00040000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetWindowLongPtrW.argtypes = (wt.HWND, ctypes.c_int)
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t


def _extended_style(hwnd: int) -> int:
    """窗口的扩展样式；查询失败时按 0 处理（不做过滤）。"""
    try:
        return int(_user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
    except Exception:  # noqa: BLE001 - 查询失败不应让枚举中断
        return 0


def is_auxiliary_window(hwnd: int, class_name: str) -> bool:
    """是否为输入法、提示等辅助窗口。显式出现在任务栏的窗口一律算应用窗口。"""
    if class_name.startswith(UTILITY_CLASS_PREFIXES):
        return True
    style = _extended_style(hwnd)
    if style & WS_EX_APPWINDOW:
        return False
    return bool(style & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE))


class WindowLostError(RuntimeError):
    """窗口句柄已失效（窗口已销毁或进程已退出）。"""


class WindowPidMismatchError(WindowLostError):
    """句柄仍然存在，但已属于其他进程：句柄编号被系统复用。"""


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    title: str
    class_name: str
    rect: tuple[int, int, int, int]

    @property
    def width(self) -> int:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> int:
        return self.rect[3] - self.rect[1]

    @property
    def display_title(self) -> str:
        """窗口标题；标题为空时用窗口类名和句柄代替。"""
        return self.title or f"{self.class_name} (hwnd={self.hwnd})"


def list_windows_for_pid(target_pid: int) -> list[WindowInfo]:
    """枚举属于 target_pid 的可见、非零尺寸的应用窗口，保持枚举（Z 序）顺序。

    输入法、提示等辅助窗口被排除。一个进程可能有多个顶层窗口，
    调用方必须让用户明确选择，不能默默取第一个。
    """
    windows: list[WindowInfo] = []

    def visit(hwnd: int, _data: object) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _thread_id, owner_pid = win32process.GetWindowThreadProcessId(hwnd)
            if owner_pid != target_pid:
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if right <= left or bottom <= top:
                return True
            class_name = win32gui.GetClassName(hwnd)
            if is_auxiliary_window(hwnd, class_name):
                return True
            windows.append(
                WindowInfo(
                    hwnd=hwnd,
                    pid=owner_pid,
                    title=win32gui.GetWindowText(hwnd).strip(),
                    class_name=class_name,
                    rect=(left, top, right, bottom),
                )
            )
        except win32gui.error:  # 枚举过程中窗口被销毁，跳过即可
            return True
        return True

    win32gui.EnumWindows(visit, None)
    return windows


find_windows = list_windows_for_pid


def filter_windows_by_title(
    windows: list[WindowInfo], contains: str
) -> list[WindowInfo]:
    """按标题子串缩小候选范围；空串表示不过滤。匹配时不区分大小写。"""
    if not contains:
        return list(windows)
    wanted = contains.casefold()
    return [window for window in windows if wanted in window.title.casefold()]


def validate_window_handle(hwnd: int, expected_pid: int | None = None) -> int:
    """采集前确认句柄仍然有效且仍属于 expected_pid，返回句柄当前所属的 PID。

    HWND 只是编号，窗口销毁后可能被系统复用给别的进程；把旧句柄用于新进程
    会截到完全无关的窗口，所以 PID 不匹配时同样视为句柄失效。
    """
    if not win32gui.IsWindow(hwnd):
        raise WindowLostError(f"窗口句柄已失效: hwnd={hwnd}")
    try:
        _thread_id, owner_pid = win32process.GetWindowThreadProcessId(hwnd)
    except win32gui.error as exc:
        raise WindowLostError(f"窗口句柄已失效: hwnd={hwnd} ({exc})") from exc
    if expected_pid is not None and owner_pid != expected_pid:
        raise WindowPidMismatchError(
            f"窗口句柄 hwnd={hwnd} 当前属于 PID {owner_pid}，"
            f"不是目标进程 PID {expected_pid}；句柄可能已被系统复用"
        )
    return owner_pid


def get_process_create_time(pid: int) -> float | None:
    """返回进程创建时间（psutil 的秒级时间戳）；进程不存在或无权限时返回 None。"""
    import psutil

    try:
        return psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


@dataclass(frozen=True)
class WindowTarget:
    """用户明确选定的目标窗口：句柄、所属 PID 和进程创建时间。

    HWND 和 PID 都只是编号，进程重启后可能被系统复用；连同进程创建时间一起核对，
    才能确定仍然是当初选定的那个进程实例的窗口。
    """

    hwnd: int
    pid: int
    create_time: float | None = None  # 目标进程以更高权限运行时可能读不到

    def validate(self) -> None:
        """采集前调用：句柄失效、归属变化或进程已被替换时抛 WindowLostError。"""
        validate_window_handle(self.hwnd, self.pid)
        if self.create_time is None:
            return
        current = get_process_create_time(self.pid)
        if current is None or abs(current - self.create_time) > 0.01:
            raise WindowLostError(
                f"PID {self.pid} 已不是当初选定的进程实例（进程已重启或 PID 被复用）"
            )


def window_target(hwnd: int, pid: int) -> WindowTarget:
    """为用户选定的窗口记录进程身份，供之后每次采集前核对。"""
    return WindowTarget(hwnd=hwnd, pid=pid, create_time=get_process_create_time(pid))


def process_exists(pid: int) -> bool:
    """进程是否仍然存在。"""
    import psutil

    return psutil.pid_exists(pid)


def get_process_name(pid: int) -> str | None:
    """返回进程的可执行文件名；进程不存在或无权限时返回 None。"""
    import psutil

    try:
        return psutil.Process(pid).name()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def find_pids_by_name(executable_name: str) -> list[int]:
    """按可执行文件名查找 PID，名称比较不区分大小写，可省略 .exe 后缀。

    同名进程可能有多个实例，返回全部 PID 供用户选择，不做自动挑选。
    """
    import psutil

    wanted = executable_name.strip().casefold()
    if not wanted:
        return []
    pids = []
    for process in psutil.process_iter(["pid", "name"]):
        try:
            name = process.info["name"] or ""
            folded = name.casefold()
            if folded == wanted or folded.removesuffix(".exe") == wanted:
                pids.append(process.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return pids


def list_processes_with_windows() -> list[tuple[int, str, int]]:
    """列出所有拥有可见顶层窗口的进程：(pid, 进程名, 窗口数)，按进程名排序。"""
    counts: dict[int, int] = {}

    def visit(hwnd: int, _data: object) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if not win32gui.GetWindowText(hwnd).strip():
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if right - left < 50 or bottom - top < 50:
                return True
            _thread_id, owner_pid = win32process.GetWindowThreadProcessId(hwnd)
            counts[owner_pid] = counts.get(owner_pid, 0) + 1
        except win32gui.error:
            return True
        return True

    win32gui.EnumWindows(visit, None)
    result = []
    for pid, count in counts.items():
        name = get_process_name(pid)
        if name is None:
            continue
        result.append((pid, name, count))
    result.sort(key=lambda item: (item[1].casefold(), item[0]))
    return result
