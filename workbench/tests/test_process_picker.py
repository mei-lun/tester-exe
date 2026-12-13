"""进程与顶层窗口枚举（改走 TestBox.WindowCapture 组件）：候选窗口、句柄核对、进程身份、按名称查找。

大部分用例用假的组件对象（FakeCapture）；标了 win32 的用例用真正的组件和一个放在桌面范围之外的测试窗口。
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

import comhost
import pythoncom
import win32util
from screenshot_recognition import process_picker as pp
from screenshot_recognition.process_picker import WindowLostError, WindowPidMismatchError

GAME = pp.WindowInfo(hwnd=111, pid=4242, title="Game - Server 1", class_name="UnityWndClass", rect=(0, 0, 1296, 759))
LAUNCHER = pp.WindowInfo(hwnd=222, pid=4242, title="Launcher", class_name="UnityWndClass", rect=(0, 0, 400, 300))
UNTITLED = pp.WindowInfo(hwnd=444, pid=4242, title="", class_name="UnityWndClass", rect=(10, 20, 310, 220))
OTHER = pp.WindowInfo(hwnd=333, pid=555, title="Game", class_name="TkTopLevel", rect=(10, 10, 500, 400))


def com_error(hresult: int, description: str):
    """组件抛出来的那种 com_error：真正的错误码在 excepinfo 的 scode 里。"""
    signed = hresult - (1 << 32) if hresult & 0x80000000 else hresult
    return pythoncom.com_error(-2147352567, "发生意外。", (0, "TestBox.WindowCapture", description, None, 0, signed), None)


def record(window: pp.WindowInfo) -> SimpleNamespace:
    """组件的窗口记录（IWindowInfo 的晚绑定属性）。"""
    left, top, right, bottom = window.rect
    return SimpleNamespace(
        Handle=window.hwnd, Pid=window.pid, Title=window.title, ClassName=window.class_name,
        Left=left, Top=top, Right=right, Bottom=bottom,
    )


class FakeCapture:
    """假的 TestBox.WindowCapture：记下调用，按设定回答。fail 里放上“方法名 → 要抛的异常”。"""

    def __init__(self) -> None:
        self.windows = {4242: [GAME, LAUNCHER, UNTITLED], 555: [OTHER]}
        self.names = {4242: "Game.exe", 555: "Other.exe"}
        self.created = {4242: 1_700_000_000.5, 555: 1_700_000_001.0}
        self.by_name = {"game": [555, 4242]}
        self.fail: dict[str, Exception] = {}
        self.calls: list[tuple] = []

    def _called(self, name, *args):
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def _every(self):
        return [window for windows in self.windows.values() for window in windows]

    def _owner(self, hwnd):
        return next((window.pid for window in self._every() if window.hwnd == hwnd), None)

    def ListWindowsForPid(self, pid):
        self._called("ListWindowsForPid", pid)
        return [record(window) for window in self.windows.get(pid, [])]

    def FindWindowsByTitle(self, pid, contains):
        self._called("FindWindowsByTitle", pid, contains)
        wanted = contains.casefold()
        return [record(window) for window in self.windows.get(pid, []) if wanted in window.title.casefold()]

    def GetWindowInfo(self, hwnd):
        self._called("GetWindowInfo", hwnd)
        window = next((window for window in self._every() if window.hwnd == hwnd), None)
        if window is None:
            raise com_error(comhost.WINDOW_LOST, f"窗口句柄已失效： hwnd={hwnd}")
        return record(window)

    def ValidateWindow(self, hwnd, expected_pid):
        self._called("ValidateWindow", hwnd, expected_pid)
        owner = self._owner(hwnd)
        if owner is None:
            raise com_error(comhost.WINDOW_LOST, f"窗口句柄已失效： hwnd={hwnd}")
        if expected_pid and owner != expected_pid:
            raise com_error(comhost.WINDOW_LOST, f"窗口句柄已经属于别的进程： hwnd={hwnd}")
        return owner

    def GetProcessCreateTime(self, pid):
        self._called("GetProcessCreateTime", pid)
        return self.created.get(pid, 0.0)

    def GetProcessName(self, pid):
        self._called("GetProcessName", pid)
        return self.names.get(pid, "")

    def FindPidsByProcessName(self, name):
        self._called("FindPidsByProcessName", name)
        return self.by_name.get(name.casefold(), [])

    def ListProcessesWithWindows(self):
        self._called("ListProcessesWithWindows")
        return [
            SimpleNamespace(Pid=pid, Name=name, WindowCount=len(self.windows[pid]))
            for pid, name in self.names.items() if self.windows.get(pid)
        ]


@pytest.fixture
def fake(monkeypatch):
    component = FakeCapture()
    monkeypatch.setattr(pp, "window_capture", lambda: component)
    return component


class TestListing:
    def test_lists_windows_with_every_field_in_enumeration_order(self, fake):
        assert pp.list_windows_for_pid(4242) == [GAME, LAUNCHER, UNTITLED]
        assert fake.calls == [("ListWindowsForPid", 4242)]

    def test_the_component_is_asked_to_narrow_candidates_by_title(self, fake):
        assert pp.find_windows_by_title(4242, "SERVER") == [GAME], "不区分大小写"
        assert pp.find_windows_by_title(4242, "") == [GAME, LAUNCHER, UNTITLED], "空串表示不过滤"
        assert fake.calls == [("FindWindowsByTitle", 4242, "SERVER"), ("FindWindowsByTitle", 4242, "")]

    def test_filter_windows_by_title_is_case_insensitive_and_empty_means_all(self):
        windows = [GAME, LAUNCHER, UNTITLED]
        assert pp.filter_windows_by_title(windows, "aUnCH") == [LAUNCHER]
        assert pp.filter_windows_by_title(windows, "") == windows, "空串表示不过滤"
        assert pp.filter_windows_by_title(windows, "nothing") == []

    def test_find_windows_is_an_alias(self):
        assert pp.find_windows is pp.list_windows_for_pid

    def test_describe_window_gives_every_field(self, fake):
        assert pp.describe_window(444) == UNTITLED
        assert fake.calls == [("GetWindowInfo", 444)]

    @pytest.mark.parametrize("failure", [com_error(comhost.WINDOW_LOST, "窗口句柄已失效： hwnd=999"), com_error(0x80004005, "")])
    def test_describe_window_of_a_window_that_is_gone(self, fake, failure):
        fake.fail["GetWindowInfo"] = failure
        with pytest.raises(WindowLostError, match="hwnd=999"):
            pp.describe_window(999)

    def test_a_window_without_a_title_is_described_by_its_class_and_handle(self):
        assert UNTITLED.display_title == "UnityWndClass (hwnd=444)" and GAME.display_title == "Game - Server 1"
        assert (UNTITLED.width, UNTITLED.height) == (300, 200)

    def test_auxiliary_window_rule(self, monkeypatch):
        styles = {}
        monkeypatch.setattr(pp.win32util, "extended_style", lambda hwnd: styles.get(hwnd, 0))
        assert pp.is_auxiliary_window(0, "MSCTFIME Composition") and pp.is_auxiliary_window(0, "tooltips_class32")
        assert pp.is_auxiliary_window(0, "IME"), "输入法和提示按类名就算，不看样式"
        assert not pp.is_auxiliary_window(7, "UnityWndClass")
        styles[7] = win32util.WS_EX_TOOLWINDOW
        assert pp.is_auxiliary_window(7, "UnityWndClass"), "工具窗口和不能激活的窗口是辅助窗口"
        styles[7] = win32util.WS_EX_NOACTIVATE
        assert pp.is_auxiliary_window(7, "UnityWndClass")
        styles[7] = win32util.WS_EX_TOOLWINDOW | win32util.WS_EX_APPWINDOW
        assert not pp.is_auxiliary_window(7, "UnityWndClass"), "明确要出现在任务栏里的窗口一律算应用窗口"


class TestHandleValidation:
    def test_a_valid_handle_belongs_to_the_expected_process(self, fake):
        assert pp.validate_window_handle(111, 4242) == 4242
        assert fake.calls == [("ValidateWindow", 111, 4242)]

    def test_without_an_expected_process_only_the_handle_is_checked(self, fake):
        assert pp.validate_window_handle(111) == 4242
        assert fake.calls == [("ValidateWindow", 111, 0)]

    def test_unknown_handle_is_a_lost_handle(self, fake):
        with pytest.raises(WindowLostError, match="hwnd=999") as info:
            pp.validate_window_handle(999, 4242)
        assert not isinstance(info.value, WindowPidMismatchError)

    def test_a_handle_that_now_belongs_to_another_process_is_never_trusted(self, fake, monkeypatch):
        monkeypatch.setattr(pp.win32util, "is_window", lambda hwnd: True)  # 窗口还在，只是换了主人
        with pytest.raises(WindowPidMismatchError) as info:
            pp.validate_window_handle(111, 555)
        assert "当前属于 PID 4242" in str(info.value) and "PID 555" in str(info.value)
        assert isinstance(info.value, WindowLostError), "对调用方来说和窗口没了是一回事"

    def test_a_closed_window_is_lost_not_reassigned(self, fake, monkeypatch):
        monkeypatch.setattr(pp.win32util, "is_window", lambda hwnd: False)
        with pytest.raises(WindowLostError) as info:
            pp.validate_window_handle(111, 555)
        assert not isinstance(info.value, WindowPidMismatchError)

    def test_an_unexpected_component_failure_still_means_the_handle_cannot_be_used(self, fake):
        fake.fail["ValidateWindow"] = com_error(0x80004005, "内部错误")
        with pytest.raises(WindowLostError, match="内部错误"):
            pp.validate_window_handle(111, 4242)


class TestWindowTarget:
    def test_records_the_process_create_time(self, fake):
        target = pp.window_target(111, 4242)
        assert (target.hwnd, target.pid, target.create_time) == (111, 4242, 1_700_000_000.5)
        target.validate()
        assert ("ValidateWindow", 111, 4242) in fake.calls, "每次采集前都核对句柄"

    def test_a_restarted_process_is_detected_even_if_the_pid_is_reused(self, fake):
        target = pp.window_target(111, 4242)
        fake.windows = {4242: [GAME]}  # 窗口还在，PID 也一样……
        fake.created[4242] += 3600.0  # ……但进程已经是另一个实例
        with pytest.raises(WindowLostError, match="PID 4242 已不是当初选定的进程实例"):
            target.validate()

    def test_a_reused_pid_that_still_owns_the_old_window_is_not_a_restart(self, fake):
        target = pp.window_target(111, 4242)
        fake.created[4242] += 0.002  # 计时精度带来的微小差别
        target.validate()

    def test_an_unknown_create_time_only_checks_handle_and_process(self, fake):
        target = pp.WindowTarget(hwnd=333, pid=555, create_time=None)
        target.validate()
        assert fake.calls == [("ValidateWindow", 333, 555)]

    def test_a_process_whose_create_time_became_unreadable_is_treated_as_replaced(self, fake):
        target = pp.window_target(111, 4242)
        fake.created.pop(4242)  # 组件查不到了：返回 0
        with pytest.raises(WindowLostError, match="已不是当初选定的进程实例"):
            target.validate()


class TestProcesses:
    def test_create_time_and_name(self, fake):
        assert pp.get_process_create_time(4242) == 1_700_000_000.5
        assert pp.get_process_create_time(999) is None, "进程不在了：组件给 0"
        assert pp.get_process_name(4242) == "Game.exe" and pp.get_process_name(999) is None

    def test_find_pids_by_name_asks_the_component_and_returns_every_instance(self, fake):
        assert pp.find_pids_by_name("  Game ") == [555, 4242], "同名进程的全部实例都返回，不替用户挑"
        assert fake.calls == [("FindPidsByProcessName", "Game")]

    def test_find_pids_by_name_without_a_name_asks_nothing(self, fake):
        assert pp.find_pids_by_name("   ") == [] and fake.calls == []

    def test_processes_with_windows_are_sorted_by_name_then_pid(self, fake):
        fake.names = {9: "zeta.exe", 3: "Alpha.exe", 7: "alpha.exe"}
        fake.windows = {9: [OTHER], 3: [GAME], 7: [LAUNCHER]}
        assert pp.list_processes_with_windows() == [(3, "Alpha.exe", 1), (7, "alpha.exe", 1), (9, "zeta.exe", 1)]
        fake.windows = {}  # 进程还在，但一个窗口都没有：不列
        assert pp.list_processes_with_windows() == []

    def test_this_process_exists(self):
        assert pp.process_exists(os.getpid())


@pytest.mark.win32
class TestRealComponent:
    """真正的组件，桌面范围之外的测试窗口（见 conftest 的 listed_window 和 offscreen_window）。"""

    def test_the_test_window_is_listed_with_its_fields(self, listed_window):
        pid = os.getpid()
        mine = [window for window in pp.list_windows_for_pid(pid) if window.hwnd == listed_window.handle]
        (window,) = mine
        assert (window.pid, window.title, window.class_name, window.rect) == (pid, listed_window.title, "TestBoxCaptureSmokeWindow", listed_window.rect)
        assert pp.describe_window(listed_window.handle) == window

    def test_a_window_that_is_not_an_application_window_is_not_a_candidate(self, offscreen_window):
        listed = [window.hwnd for window in pp.list_windows_for_pid(os.getpid())]
        assert offscreen_window.handle not in listed, "工具窗口被组件排除，和原来一样"

    def test_the_target_stays_valid_until_the_window_is_closed(self, listed_window):
        pid = os.getpid()
        target = pp.window_target(listed_window.handle, pid)
        assert target.create_time == pp.get_process_create_time(pid)
        target.validate()
        assert pp.find_windows_by_title(pid, "LISTED")[0].hwnd == listed_window.handle
        listed_window.close()
        for action in (target.validate, lambda: pp.describe_window(listed_window.handle), lambda: pp.validate_window_handle(listed_window.handle, pid)):
            with pytest.raises(WindowLostError, match=f"hwnd={listed_window.handle}"):
                action()

    def test_a_window_of_another_process_is_a_pid_mismatch(self, listed_window):
        with pytest.raises(WindowPidMismatchError, match="不是目标进程 PID"):
            pp.WindowTarget(listed_window.handle, os.getpid() + 1).validate()

    def test_this_process_is_found_by_name_and_listed_with_its_windows(self, listed_window):
        pid = os.getpid()
        assert pid in pp.find_pids_by_name("PYTHON") and pid in pp.find_pids_by_name("python.exe"), "不分大小写，.exe 可省略"
        assert pp.get_process_name(pid) == "python.exe"
        mine = [item for item in pp.list_processes_with_windows() if item[0] == pid]
        assert len(mine) == 1 and mine[0][1] == "python.exe" and mine[0][2] >= 1
