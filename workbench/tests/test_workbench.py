"""主窗口（workbench.AppWindow）：两页共用的横幅、日志和状态栏，第一页和第二页之间的衔接，窗口尺寸，入口函数。

窗口在测试中不显示；输入组件和窗口枚举都用替身，不去建真正的对象。
"""
from __future__ import annotations

import json
import logging
import os
import time
import tkinter as tk
from types import SimpleNamespace

import numpy as np
import pytest

import capture_page as page_module
import workbench as wb
from screenshot_recognition.config import parse_config, save_config
from screenshot_recognition.logging_setup import PACKAGE_LOGGER
from screenshot_recognition.process_picker import WindowInfo, WindowLostError

pytestmark = pytest.mark.gui

GAME = WindowInfo(hwnd=111, pid=4242, title="Game - Server 1", class_name="UnityWndClass", rect=(100, 200, 1396, 959))
STATUS_STOPPED = (
    "已停止   |   模板 0   |   帧 -   |   间隔 250ms（实测 -）   |   识别 -   |   帧龄 -   |   丢弃 0   |   拒绝 0   |   命中 0"
)


@pytest.fixture
def make_app(tmp_path, monkeypatch, tk_root):
    created = []
    monkeypatch.setattr(page_module, "list_processes_with_windows", lambda: [(4242, "Game.exe", 1)])
    monkeypatch.setattr(page_module, "list_windows_for_pid", lambda pid: [GAME])
    monkeypatch.setattr(page_module, "get_process_name", lambda pid: "Game.exe")
    monkeypatch.setattr(wb.comhost, "controller_object", lambda: None)  # 不去建真正的输入组件
    monkeypatch.setattr(page_module.messagebox, "showwarning", lambda *args, **kwargs: None)

    def describe(hwnd):
        if hwnd == GAME.hwnd:
            return GAME
        raise WindowLostError(f"窗口句柄已失效: hwnd={hwnd}")

    monkeypatch.setattr(page_module, "describe_window", describe)
    # 目标窗口（替身）在屏幕上的矩形；量矩形本来要问系统，这里直接给。
    monkeypatch.setattr(page_module, "capture_rect", lambda hwnd, area: GAME.rect)

    def make(**overrides) -> wb.AppWindow:
        log_level = overrides.pop("log_level", "INFO")
        data = {"storage": {"root": str(tmp_path / "data")}, "target": {"process_id": None, "process_name": None}}
        data.update(overrides)
        config = parse_config(data)
        config_path = tmp_path / "config.json"
        save_config(config, config_path)
        # 主窗口挂在隐藏的 Toplevel 上：AppWindow 用到的 title、geometry、after 这些 Toplevel 和 Tk 都有。
        window = tk.Toplevel(tk_root)
        window.withdraw()
        application = wb.AppWindow(window, config, config_path, log_level=log_level)
        created.append(application)
        return application

    yield make
    for application in created:
        try:
            if application.root.winfo_exists():
                application.on_close()
        except tk.TclError:  # 用例自己已经关闭了窗口
            pass


def banners(app: wb.AppWindow) -> str:
    return str(app.banner.cget("text"))


def status(app: wb.AppWindow) -> str:
    return str(app.status_bar.cget("text"))


def pane(app: wb.AppWindow) -> str:
    return app.log_text.get("1.0", "end")


def pump(app: wb.AppWindow) -> None:
    """相当于 mainloop 里的一次轮询。"""
    app.capture_page.poll()
    app._drain_log()


def pump_until(app: wb.AppWindow, predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pump(app)
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("界面在超时内没有到达预期状态")


class TestPages:
    def test_four_pages_share_one_banner_log_pane_and_status_bar(self, make_app):
        app = make_app()
        assert [app.tabs.tab(index, "text").strip() for index in app.tabs.tabs()] == ["窗口获取", "鼠标控制", "状态机", "技能配置"]
        assert app.tabs.index(app.tabs.select()) == 0
        assert app.capture_page.master is app.tabs and app.mouse_page.master is app.tabs
        assert app.banner.master is app.root and app.status_bar.master is app.root
        assert "请在“进程”下拉框里选择目标进程" in banners(app), "启动时横幅里是一句怎么选的提示"
        pump(app)
        assert status(app) == STATUS_STOPPED

    def test_the_second_page_follows_the_target_chosen_on_the_first_page(self, make_app):
        app = make_app()
        assert "还没有选择" in str(app.mouse_page.target_label.cget("text"))
        assert app.capture_page.select_window(GAME.hwnd) is True
        assert str(app.mouse_page.target_label.cget("text")) == "Game - Server 1（句柄 111）"
        app.capture_page._clear_selection()
        assert "还没有选择" in str(app.mouse_page.target_label.cget("text"))


class TestTargetBridge:
    def test_without_a_target_the_second_page_is_told_where_to_choose(self, make_app):
        app = make_app()
        for action in (app.validate_target, app.current_mapping):
            with pytest.raises(ValueError, match="先在“窗口获取”页选择目标窗口"):
                action()
        app.pick_point(10, 20)
        assert "先在“窗口获取”页选择目标窗口" in banners(app)
        assert (app.mouse_page.x_entry.get(), app.mouse_page.y_entry.get()) == ("", ""), "取不了点就不填"

    def test_mapping_uses_the_area_the_first_page_captures(self, make_app, monkeypatch):
        app = make_app()
        assert app.capture_page.select_window(GAME.hwnd) is True
        areas = {"client": (108, 239, 1388, 951), "window": (100, 200, 1396, 959)}
        monkeypatch.setattr(page_module, "capture_rect", lambda hwnd, area: areas[area])
        labels = [page_module.BACKEND_LABELS[backend] for backend in page_module.BACKENDS]
        app.capture_page.backend_box.current(labels.index("Win32 PrintWindow"))
        app.capture_page._sync_areas(select="window")
        assert app.capture_page.area == "window"
        assert app.current_mapping().to_screen(10, 20) == (110, 220), "整个窗口：原点是窗口左上角，一个像素对一个像素"
        app.capture_page.area_box.current(list(app.capture_page.area_box.cget("values")).index("客户区"))
        assert app.current_mapping().to_screen(10, 20) == (118, 259), "客户区：原点是窗口客户区的左上角"

    def test_mapping_follows_the_captured_image_size(self, make_app):
        app = make_app()
        app.capture_page.select_window(GAME.hwnd)
        app.capture_page.canvas.set_image(np.zeros((379, 648, 3), np.uint8))  # 画面是窗口区域的一半大
        assert app.current_mapping().to_screen(10, 20) == (120, 240), "一个画面像素对应两个屏幕像素"
        assert app.current_mapping().to_image(120, 240) == (10, 20)

    def test_picking_a_point_on_the_picture_fills_the_second_page(self, make_app):
        app = make_app()
        app.capture_page.select_window(GAME.hwnd)
        app.mouse_page._fill(1, 2)
        app.pick_point(10, 20)
        assert (app.mouse_page.x_entry.get(), app.mouse_page.y_entry.get()) == ("10", "20")
        assert "→ 屏幕坐标 (110, 220)" in str(app.mouse_page.screen_label.cget("text"))
        assert banners(app) == "已取点 (10, 20)，填进了“鼠标控制”页的 X、Y"
        pump(app)
        assert "取点: 画面坐标 (10, 20)，屏幕坐标 (110, 220)" in pane(app)

    def test_a_target_that_disappeared_is_explained(self, make_app, monkeypatch):
        app = make_app()
        app.capture_page.select_window(GAME.hwnd)

        def gone(hwnd, expected_pid=None):
            raise WindowLostError("窗口句柄已失效: hwnd=111")

        monkeypatch.setattr(wb, "validate_window_handle", gone)
        with pytest.raises(ValueError) as info:
            app.validate_target()
        assert "目标窗口已经不在了" in str(info.value) and "窗口获取" in str(info.value), "说清楚去哪一页重新选"

    def test_a_target_with_an_empty_area_is_explained(self, make_app, monkeypatch):
        app = make_app()
        app.capture_page.select_window(GAME.hwnd)
        monkeypatch.setattr(page_module, "capture_rect", lambda hwnd, area: (0, 0, 0, 0))
        with pytest.raises(ValueError, match="目标窗口已经不在了"):
            app.current_mapping()


class TestStatusBar:
    def test_armed_input_is_flagged_in_red_at_the_end_of_the_status_bar(self, make_app):
        app = make_app()
        pump(app)
        mouse = app.mouse_page
        mouse._armed = True
        mouse._update_controls()
        assert status(app) == STATUS_STOPPED + "   |   模拟输入 已启用"
        assert str(app.status_bar.cget("foreground")) == wb.BANNER_COLORS["error"]
        mouse._armed = False
        mouse._update_controls()
        assert status(app) == STATUS_STOPPED and str(app.status_bar.cget("foreground")) != wb.BANNER_COLORS["error"]


class TestAutomationPages:
    def test_edits_connects_and_saves_graph(self, make_app, monkeypatch):
        from state_machine import StateMachine

        app = make_app()
        page = app.state_page
        monkeypatch.setattr("state_machine_page.simpledialog.askstring", lambda *_args, **_kwargs: "forest")
        page.new()
        page.library.selection_set(page.kinds.index("wait"))
        page.add_node((240, 140))
        assert page.selected == "wait_1"
        page.params.delete("1.0", "end")
        page.params.insert("1.0", '{"duration_ms": 700}')
        page.apply()
        page.connection = ("start", "next")
        page._connect("wait_1")
        page.connection = ("wait_1", "completed")
        page._connect("end")
        page.save()
        saved = StateMachine.from_json(page.path.read_text(encoding="utf-8"))
        assert saved == page.machine and not page.dirty
        assert ("wait_1", "completed", "end") in [(edge.source, edge.port, edge.target) for edge in saved.edges]

    def test_skill_page_saves_and_refreshes_fourth_tab(self, make_app):
        from state_machine.skills import SkillBook

        app = make_app()
        raw = app.skill_page.book.to_dict()
        raw["skills"]["attack"] = {"name": "普通攻击", "keys": "J"}
        raw["groups"]["loop"] = {"name": "常规", "skills": ["attack"]}
        app.skill_page._save(raw)
        saved = SkillBook.load(app.skill_page.path)
        assert saved.groups["loop"].skills == ("attack",)
        assert app.skill_page.trees["skills"].exists("attack")


class TestLogging:
    def test_own_log_lines_reach_the_pane_without_entry_point_setup(self, make_app, monkeypatch):
        # 界面单独使用时没有调用 setup_logging；面板默认显示 INFO，本程序的 INFO 日志也要能看到。
        monkeypatch.setattr(logging.getLogger(PACKAGE_LOGGER), "level", logging.NOTSET)
        app = make_app()
        page_module.logger.info("测试日志 %d", 1)
        wb.logger.warning("工作台日志")
        pump_until(app, lambda: "工作台日志" in pane(app))
        text = pane(app)
        assert "INFO" in text and "WARNING" in text and "测试日志 1" in text
        assert "screenshot_recognition" not in text, "本程序的日志在面板里省略日志器名"
        assert "[capture_page]" not in text and "[workbench]" not in text

    def test_pane_level_follows_the_requested_startup_level(self, make_app, monkeypatch):
        monkeypatch.setattr(logging.getLogger(PACKAGE_LOGGER), "level", logging.NOTSET)
        app = make_app(log_level="DEBUG")
        assert app.log_level_box.get() == "DEBUG"
        wb.logger.debug("调试日志")
        pump_until(app, lambda: "调试日志" in pane(app))

    def test_unknown_log_level_is_rejected(self, make_app, tk_root, tmp_path):
        config = parse_config({"storage": {"root": str(tmp_path / "data")}})
        window = tk.Toplevel(tk_root)
        window.withdraw()
        with pytest.raises(ValueError) as info:
            wb.AppWindow(window, config, tmp_path / "config.json", log_level="VERBOSE")
        assert "VERBOSE" in str(info.value)
        window.destroy()

    def test_changing_the_level_updates_package_logger_not_the_root_logger(self, make_app, monkeypatch):
        package = logging.getLogger(PACKAGE_LOGGER)
        monkeypatch.setattr(package, "level", package.level)
        root_level = logging.getLogger().level
        app = make_app()
        app.log_level_box.current(list(wb.LOG_LEVELS).index("WARNING"))
        app.change_log_level()
        assert package.level == logging.WARNING
        assert logging.getLogger().level == root_level, "不应改动根日志器的级别"
        pump_until(app, lambda: "日志级别已切换为 WARNING" in pane(app))

    def test_the_pane_keeps_a_bounded_number_of_lines(self, make_app):
        app = make_app()
        pump(app)
        before = int(app.log_text.index("end-1c").split(".")[0])
        for index in range(wb.MAX_LOG_LINES + 100):
            wb.logger.info("第 %d 行", index)
        pump_until(app, lambda: "第 %d 行" % (wb.MAX_LOG_LINES + 99) in pane(app))
        lines = int(app.log_text.index("end-1c").split(".")[0])
        assert lines == before + wb.MAX_LOG_LINES + 100 - wb.LOG_TRIM_LINES, "超过上限时去掉最旧的一段"

    def test_the_clear_button_empties_the_pane(self, make_app):
        app = make_app()
        wb.logger.info("一行")
        pump_until(app, lambda: "一行" in pane(app))
        app.clear_log()
        assert pane(app).strip() == ""

    def test_errors_and_warnings_are_coloured(self, make_app):
        app = make_app()
        wb.logger.error("出错了")
        wb.logger.warning("小心")
        pump_until(app, lambda: "小心" in pane(app))
        line = int(app.log_text.index("end-2c").split(".")[0])
        assert "WARNING" in app.log_text.tag_names(f"{line}.0") and "ERROR" not in app.log_text.tag_names(f"{line}.0")
        assert "ERROR" in app.log_text.tag_names(f"{line - 1}.0")


class _FakeRoot:
    """只提供窗口尺寸计算需要的东西：tk scaling。屏幕大小由 work_area 给。"""

    def __init__(self, scaling) -> None:
        self.tk = SimpleNamespace(call=lambda *_args: scaling)


FULL_HD = (0, 0, 1920, 1040)


class TestWindowSizing:
    def test_default_size_at_100_percent_on_full_hd(self, monkeypatch):
        monkeypatch.setattr(wb.win32util, "work_area", lambda: FULL_HD)
        assert wb.window_metrics(_FakeRoot(96 / 72)) == (1380, 954, 1100, 774, 270, 43), "原来的 1380x920 加上分页栏"

    def test_default_size_grows_with_display_scaling(self, monkeypatch):
        monkeypatch.setattr(wb.win32util, "work_area", lambda: (0, 0, 3840, 2120))
        # 150% 缩放的 4K 屏：控件大 1.5 倍，窗口也要大 1.5 倍
        assert wb.window_metrics(_FakeRoot(144 / 72)) == (2070, 1431, 1650, 1161, 885, 344)

    def test_default_size_never_exceeds_the_work_area(self, monkeypatch):
        monkeypatch.setattr(wb.win32util, "work_area", lambda: FULL_HD)
        # 125% 缩放的 1080p 屏：按比例要 1725x1193，屏幕放不下，高度压到工作区以内
        width, height, minimum_width, minimum_height, x, y = wb.window_metrics(_FakeRoot(120 / 72))
        assert (width, height, x, y) == (1725, 1016, 97, 12)
        assert minimum_width == 1375 and minimum_height in (967, 968), "缩放倍数是浮点数，四舍五入差一个像素不要紧"

    def test_unknown_scaling_falls_back_to_100_percent(self, monkeypatch):
        monkeypatch.setattr(wb.win32util, "work_area", lambda: FULL_HD)

        def failing_call(*_args):
            raise tk.TclError("查询不到缩放比例")

        root = SimpleNamespace(tk=SimpleNamespace(call=failing_call))
        assert wb.window_metrics(root) == (1380, 954, 1100, 774, 270, 43)


class TestEntryPoint:
    """python workbench\\workbench.py 的入口：先校验配置，再初始化日志和主窗口。"""

    @pytest.fixture(autouse=True)
    def keep_process_wide_state_untouched(self, tmp_path, monkeypatch):
        # 入口会声明 DPI 感知、切到工作台目录、写 build\\workbench.log：这三件事会影响同一进程里的其他测试。
        self.written = []
        original = os.getcwd()
        monkeypatch.setattr(wb.win32util, "enable_dpi_awareness", lambda: "per-monitor")
        monkeypatch.setattr(wb, "WORKBENCH_DIR", tmp_path)  # 入口切到“工作台目录”，这里给它临时目录
        monkeypatch.setattr(wb, "write_log", self.written.append)
        yield
        os.chdir(original)

    def test_invalid_config_refuses_to_start_with_exit_code_2(self, tmp_path, monkeypatch):
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps({"capture": {"interval_ms": 0}}), encoding="utf-8")
        shown, logging_calls = [], []
        monkeypatch.setattr(wb, "_show_startup_error", lambda title, message: shown.append((title, message)))
        monkeypatch.setattr(wb, "setup_logging", lambda *args, **kwargs: logging_calls.append(args))

        assert wb.main(["--config", str(config_path)]) == 2

        title, message = shown[0]
        assert title == "配置无效" and str(config_path) in message and "不会退回默认值" in message
        assert "配置无效，程序未启动" in self.written[0]
        assert logging_calls == [], "配置无效时不应走到初始化日志这一步"

    def test_first_start_writes_the_default_config_and_opens_the_main_window(self, tmp_path, monkeypatch, tk_root):
        config_path = tmp_path / "data" / "config.json"
        windows, levels, created, loops = [], [], [], []
        build = wb.AppWindow
        monkeypatch.setattr(page_module, "list_processes_with_windows", lambda: [])
        monkeypatch.setattr(wb.comhost, "controller_object", lambda: None)

        def hidden_window():
            # 主窗口挂在隐藏的 Toplevel 上：入口只用到了 Toplevel 和 Tk 都有的方法。
            window = tk.Toplevel(tk_root)
            window.withdraw()
            windows.append(window)
            return window

        monkeypatch.setattr(wb.tk, "Tk", hidden_window)
        monkeypatch.setattr(tk.Misc, "mainloop", lambda self, n=0: loops.append(n))
        monkeypatch.setattr(wb, "AppWindow", lambda *args, **kwargs: created.append(build(*args, **kwargs)) or created[0])
        monkeypatch.setattr(wb, "setup_logging", lambda *args, **kwargs: levels.append(kwargs.get("level")) or tmp_path / "app.log")
        try:
            assert wb.main(["--config", str(config_path), "--log-level", "DEBUG"]) == 0
        finally:
            for application in created:
                if application.root.winfo_exists():
                    application.on_close()

        assert json.loads(config_path.read_text(encoding="utf-8")) == parse_config({}).to_dict(), "第一次启动应写入默认配置"
        assert levels == [logging.DEBUG], "--log-level 应传给日志初始化"
        assert loops == [0] and len(created) == 1 and created[0].root is windows[0]
        assert os.getcwd() == str(tmp_path), "入口先切到工作台目录：数据放在哪里和从哪里启动无关"
        logging.getLogger().removeHandler(created[0]._log_handler)  # 窗口已经销毁了，替它收尾
