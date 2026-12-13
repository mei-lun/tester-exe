"""进程与顶层窗口枚举：按 PID 找到目标窗口。

查找由 TestBox.WindowCapture 组件做（components/window-capture）。输入法、提示这类辅助窗口的排除规则
在组件里，和原来一样；这里只负责调用组件，并把结果换成原来的数据类型和异常。
"""
from __future__ import annotations

from dataclasses import dataclass

import comhost
import win32util

from .component import window_capture

# 输入法（如 MSCTFIME Composition）、工具提示、窗口阴影这类辅助窗口也属于目标进程，
# 但不是用户想采集的窗口，枚举时直接排除（组件里已经做了）。这条规则留给需要自己判断的调用方。
UTILITY_CLASS_PREFIXES = ("MSCTFIME", "IME", "tooltips_class32", "SysShadow")


def is_auxiliary_window(hwnd: int, class_name: str) -> bool:
    """是否为输入法、提示等辅助窗口。显式出现在任务栏的窗口一律算应用窗口。"""
    if class_name.startswith(UTILITY_CLASS_PREFIXES):
        return True
    style = win32util.extended_style(hwnd)
    if style & win32util.WS_EX_APPWINDOW:
        return False
    return bool(style & (win32util.WS_EX_TOOLWINDOW | win32util.WS_EX_NOACTIVATE))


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


def _window_info(info) -> WindowInfo:
    """组件的 IWindowInfo → WindowInfo。"""
    return WindowInfo(
        hwnd=int(info.Handle),
        pid=int(info.Pid),
        title=str(info.Title),
        class_name=str(info.ClassName),
        rect=(int(info.Left), int(info.Top), int(info.Right), int(info.Bottom)),
    )


def list_windows_for_pid(target_pid: int) -> list[WindowInfo]:
    """枚举属于 target_pid 的可见、非零尺寸的应用窗口，保持枚举（Z 序）顺序。

    输入法、提示等辅助窗口被排除。一个进程可能有多个顶层窗口，
    调用方必须让用户明确选择，不能默默取第一个。
    """
    windows = comhost.invoke("列出窗口", window_capture().ListWindowsForPid, int(target_pid))
    return [_window_info(info) for info in windows]


find_windows = list_windows_for_pid


def find_windows_by_title(target_pid: int, contains: str) -> list[WindowInfo]:
    """list_windows_for_pid 缩小到标题包含 contains 的窗口（不区分大小写）；空串表示不过滤。"""
    windows = comhost.invoke("按标题查找窗口", window_capture().FindWindowsByTitle, int(target_pid), contains or "")
    return [_window_info(info) for info in windows]


def filter_windows_by_title(
    windows: list[WindowInfo], contains: str
) -> list[WindowInfo]:
    """按标题子串缩小候选范围；空串表示不过滤。匹配时不区分大小写。"""
    if not contains:
        return list(windows)
    wanted = contains.casefold()
    return [window for window in windows if wanted in window.title.casefold()]


def describe_window(hwnd: int) -> WindowInfo:
    """描述一个顶层窗口；句柄已经不是一个窗口时抛 WindowLostError。"""
    try:
        return _window_info(comhost.invoke("查询窗口", window_capture().GetWindowInfo, int(hwnd)))
    except comhost.ComponentError as error:
        raise WindowLostError(f"窗口句柄已失效: hwnd={hwnd}") from None


def validate_window_handle(hwnd: int, expected_pid: int | None = None) -> int:
    """采集前确认句柄仍然有效且仍属于 expected_pid，返回句柄当前所属的 PID。

    HWND 只是编号，窗口销毁后可能被系统复用给别的进程；把旧句柄用于新进程
    会截到完全无关的窗口，所以 PID 不匹配时同样视为句柄失效。
    """
    try:
        return int(comhost.invoke("核对窗口句柄", window_capture().ValidateWindow, int(hwnd), int(expected_pid or 0)))
    except comhost.ComponentError as error:
        if error.code != comhost.WINDOW_LOST:
            raise WindowLostError(f"窗口句柄已失效: hwnd={hwnd}（{error.text}）") from None
        if win32util.is_window(hwnd):
            # 句柄还在，只是已经属于别的进程。
            try:
                owner = describe_window(hwnd).pid
            except WindowLostError:
                owner = 0
            raise WindowPidMismatchError(
                f"窗口句柄 hwnd={hwnd} 当前属于 PID {owner}，"
                f"不是目标进程 PID {expected_pid}；句柄可能已被系统复用"
            ) from None
        raise WindowLostError(f"窗口句柄已失效: hwnd={hwnd}") from None


def get_process_create_time(pid: int) -> float | None:
    """返回进程创建时间（1970 年起的秒数）；进程不存在或无权限时返回 None。"""
    seconds = comhost.invoke("查询进程创建时间", window_capture().GetProcessCreateTime, int(pid))
    return float(seconds) or None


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
    return win32util.process_exists(pid)


def get_process_name(pid: int) -> str | None:
    """返回进程的可执行文件名；进程不存在或无权限时返回 None。"""
    name = comhost.invoke("查询进程名", window_capture().GetProcessName, int(pid))
    return str(name) or None


def find_pids_by_name(executable_name: str) -> list[int]:
    """按可执行文件名查找 PID，名称比较不区分大小写，可省略 .exe 后缀。

    同名进程可能有多个实例，返回全部 PID 供用户选择，不做自动挑选。
    """
    wanted = executable_name.strip()
    if not wanted:
        return []
    pids = comhost.invoke("按名称查找进程", window_capture().FindPidsByProcessName, wanted)
    return [int(pid) for pid in pids]


def list_processes_with_windows() -> list[tuple[int, str, int]]:
    """列出所有拥有可见顶层窗口的进程：(pid, 进程名, 窗口数)，按进程名排序。"""
    processes = comhost.invoke("列出进程", window_capture().ListProcessesWithWindows)
    result = [(int(item.Pid), str(item.Name), int(item.WindowCount)) for item in processes]
    result.sort(key=lambda item: (item[1].casefold(), item[0]))
    return result
