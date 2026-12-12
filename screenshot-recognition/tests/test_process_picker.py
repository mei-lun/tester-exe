from __future__ import annotations

import os

import pytest

from screenshot_recognition import process_picker as pp

PID = 4242
OTHER_PID = 99


class FakeWin32:
    """用内存表模拟 win32gui / win32process 中本模块用到的函数。"""

    error = type("error", (Exception,), {})

    def __init__(self):
        self.windows: dict[int, dict] = {}
        self.enum_calls = 0
        self.fail_rect_for: set[int] = set()

    def add(self, hwnd, pid=PID, visible=True, title="t", class_name="c", rect=(0, 0, 100, 50), ex_style=0):
        self.windows[hwnd] = {
            "pid": pid, "visible": visible, "title": title,
            "class_name": class_name, "rect": rect, "ex_style": ex_style,
        }
        return hwnd

    def GetWindowLongPtrW(self, hwnd, _index):
        return self.windows[hwnd]["ex_style"]

    def IsWindow(self, hwnd):
        return hwnd in self.windows

    def IsWindowVisible(self, hwnd):
        return self.windows[hwnd]["visible"]

    def GetWindowThreadProcessId(self, hwnd):
        return 1, self.windows[hwnd]["pid"]

    def GetWindowRect(self, hwnd):
        if hwnd in self.fail_rect_for:
            raise self.error("(0, 'GetWindowRect', 'No error message is available')")
        return self.windows[hwnd]["rect"]

    def GetWindowText(self, hwnd):
        return self.windows[hwnd]["title"]

    def GetClassName(self, hwnd):
        return self.windows[hwnd]["class_name"]

    def EnumWindows(self, callback, extra):
        self.enum_calls += 1
        for hwnd in list(self.windows):
            callback(hwnd, extra)


@pytest.fixture
def fake(monkeypatch):
    fake = FakeWin32()
    monkeypatch.setattr(pp, "win32gui", fake)
    monkeypatch.setattr(pp, "win32process", fake)
    monkeypatch.setattr(pp, "_user32", fake)
    return fake


class TestListWindowsForPid:
    def test_ime_and_tooltips_of_the_target_process_are_not_candidates(self, fake):
        fake.add(1, title="合成目标窗口 - Synthetic Target", class_name="TkTopLevel")
        fake.add(2, title="MSCTFIME Composition (hwnd=2)", class_name="MSCTFIME Composition", rect=(0, 0, 38, 18))
        fake.add(3, title="", class_name="tooltips_class32")
        assert [window.hwnd for window in pp.list_windows_for_pid(PID)] == [1]

    @pytest.mark.parametrize("style", [pp.WS_EX_TOOLWINDOW, pp.WS_EX_NOACTIVATE])
    def test_tool_and_non_activatable_windows_are_not_candidates(self, fake, style):
        fake.add(1, class_name="UnityWndClass", ex_style=0x100 | 0x8)  # WS_EX_WINDOWEDGE | WS_EX_TOPMOST
        fake.add(2, class_name="SomeFloatingPalette", ex_style=style)
        assert [window.hwnd for window in pp.list_windows_for_pid(PID)] == [1]

    def test_window_that_explicitly_shows_in_the_taskbar_is_kept(self, fake):
        fake.add(1, class_name="UnityWndClass", ex_style=pp.WS_EX_APPWINDOW | pp.WS_EX_TOOLWINDOW)
        assert [window.hwnd for window in pp.list_windows_for_pid(PID)] == [1]

    def test_style_lookup_failure_does_not_hide_a_window(self, fake, monkeypatch):
        class Broken:
            def GetWindowLongPtrW(self, hwnd, _index):
                raise OSError("查询失败")

        monkeypatch.setattr(pp, "_user32", Broken())
        fake.add(1, class_name="UnityWndClass")
        assert [window.hwnd for window in pp.list_windows_for_pid(PID)] == [1]

    def test_filters_by_pid(self, fake):
        fake.add(1, pid=PID)
        fake.add(2, pid=OTHER_PID)
        fake.add(3, pid=PID)
        windows = pp.list_windows_for_pid(PID)
        assert [window.hwnd for window in windows] == [1, 3]

    def test_keeps_enumeration_order_with_multiple_hwnds(self, fake):
        for hwnd in (30, 10, 20):
            fake.add(hwnd)
        assert [window.hwnd for window in pp.list_windows_for_pid(PID)] == [30, 10, 20]

    def test_skips_invisible_and_zero_size(self, fake):
        fake.add(1, visible=False)
        fake.add(2, rect=(5, 5, 5, 50))
        fake.add(3, rect=(5, 5, 100, 5))
        fake.add(4)
        assert [window.hwnd for window in pp.list_windows_for_pid(PID)] == [4]

    def test_window_fields(self, fake):
        fake.add(77, title="  Game  ", class_name="UnityWndClass", rect=(10, 20, 330, 260))
        window = pp.list_windows_for_pid(PID)[0]
        assert window == pp.WindowInfo(77, PID, "Game", "UnityWndClass", (10, 20, 330, 260))
        assert (window.width, window.height) == (320, 240)
        assert window.display_title == "Game"

    def test_empty_title_falls_back_to_class_and_hwnd(self, fake):
        fake.add(5, title="", class_name="SomeClass")
        assert pp.list_windows_for_pid(PID)[0].display_title == "SomeClass (hwnd=5)"

    def test_window_destroyed_during_enumeration_is_skipped(self, fake):
        fake.add(1)
        fake.add(2)
        fake.fail_rect_for.add(2)
        fake.add(3)
        assert [window.hwnd for window in pp.list_windows_for_pid(PID)] == [1, 3]

    def test_no_windows(self, fake):
        assert pp.list_windows_for_pid(12345) == []

    def test_find_windows_alias(self):
        assert pp.find_windows is pp.list_windows_for_pid


class TestFilterWindowsByTitle:
    def test_case_insensitive_substring(self, fake):
        fake.add(1, title="My Game - Server 1")
        fake.add(2, title="Launcher")
        fake.add(3, title="my game - server 2")
        windows = pp.list_windows_for_pid(PID)
        assert [w.hwnd for w in pp.filter_windows_by_title(windows, "GAME")] == [1, 3]

    def test_empty_filter_returns_all(self, fake):
        fake.add(1)
        windows = pp.list_windows_for_pid(PID)
        assert pp.filter_windows_by_title(windows, "") == windows


class TestValidateWindowHandle:
    def test_invalid_handle(self, fake):
        with pytest.raises(pp.WindowLostError) as info:
            pp.validate_window_handle(404, PID)
        assert not isinstance(info.value, pp.WindowPidMismatchError)

    def test_pid_mismatch_is_a_lost_handle(self, fake):
        fake.add(8, pid=OTHER_PID)
        with pytest.raises(pp.WindowPidMismatchError):
            pp.validate_window_handle(8, PID)

    def test_valid_handle_returns_pid(self, fake):
        fake.add(8)
        assert pp.validate_window_handle(8, PID) == PID
        assert pp.validate_window_handle(8) == PID


class FakePsutilProcess:
    def __init__(self, pid, name, error=None):
        self._info = {"pid": pid, "name": name}
        self._error = error

    @property
    def info(self):
        if self._error:
            raise self._error
        return self._info


class TestFindPidsByName:
    def test_matches_case_insensitively_and_ignores_exe_suffix(self, fake, monkeypatch):
        import psutil

        processes = [
            FakePsutilProcess(1, "Game.exe"),
            FakePsutilProcess(2, "game.EXE"),
            FakePsutilProcess(3, "Other.exe"),
            FakePsutilProcess(4, "gamehelper.exe"),
        ]
        monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: processes)
        assert pp.find_pids_by_name("game") == [1, 2]
        assert pp.find_pids_by_name("GAME.exe") == [1, 2]
        assert pp.find_pids_by_name("Game") == [1, 2]

    def test_returns_every_instance_for_user_to_choose(self, fake, monkeypatch):
        import psutil

        processes = [FakePsutilProcess(5, "Game.exe"), FakePsutilProcess(9, "Game.exe")]
        monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: processes)
        assert pp.find_pids_by_name("game.exe") == [5, 9]

    def test_vanished_processes_are_skipped(self, fake, monkeypatch):
        import psutil

        processes = [
            FakePsutilProcess(1, "Game.exe", psutil.NoSuchProcess(1)),
            FakePsutilProcess(2, "Game.exe", psutil.AccessDenied(2)),
            FakePsutilProcess(4, None),  # 迭代期间退出：psutil 把名字置为 None
            FakePsutilProcess(3, "Game.exe"),
        ]
        monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: processes)
        assert pp.find_pids_by_name("game.exe") == [3]

    def test_empty_name(self, fake):
        assert pp.find_pids_by_name("   ") == []


class TestWindowTarget:
    def test_records_process_create_time(self, fake, monkeypatch):
        fake.add(8)
        monkeypatch.setattr(pp, "get_process_create_time", lambda pid: 1000.5)
        target = pp.window_target(8, PID)
        assert target == pp.WindowTarget(hwnd=8, pid=PID, create_time=1000.5)
        target.validate()  # 不抛异常

    def test_pid_reused_by_a_new_process_is_detected(self, fake, monkeypatch):
        fake.add(8)
        created = {"time": 1000.5}
        monkeypatch.setattr(pp, "get_process_create_time", lambda pid: created["time"])
        target = pp.window_target(8, PID)
        created["time"] = 2000.25  # 同一个 PID，但已经是另一个进程实例
        with pytest.raises(pp.WindowLostError) as info:
            target.validate()
        assert "PID 被复用" in str(info.value)

    def test_exited_process_is_detected_even_while_window_object_lingers(self, fake, monkeypatch):
        # 进程已退出但窗口对象尚未被系统清理的几十毫秒里，IsWindow 仍然为真。
        fake.add(8)
        created = {"time": 1000.5}
        monkeypatch.setattr(pp, "get_process_create_time", lambda pid: created["time"])
        target = pp.window_target(8, PID)
        created["time"] = None
        with pytest.raises(pp.WindowLostError):
            target.validate()

    def test_unknown_create_time_only_checks_handle_and_pid(self, fake, monkeypatch):
        fake.add(8)
        monkeypatch.setattr(pp, "get_process_create_time", lambda pid: None)
        target = pp.window_target(8, PID)
        assert target.create_time is None
        target.validate()
        fake.windows[8]["pid"] = OTHER_PID
        with pytest.raises(pp.WindowPidMismatchError):
            target.validate()


class TestRealWindows:
    def test_current_process_has_no_visible_window_until_shown(self):
        # pytest 进程自身没有可见顶层窗口（除非其他 GUI 测试先创建过）。
        for window in pp.list_windows_for_pid(os.getpid()):
            assert window.pid == os.getpid()
