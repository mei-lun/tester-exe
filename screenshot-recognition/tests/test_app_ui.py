"""主界面：目标选择、设置、预览、结果渲染和窗口失效处理。窗口在测试中不显示。"""
from __future__ import annotations

import json
import logging
import time
import tkinter as tk
from types import SimpleNamespace

import numpy as np
import pytest
from synthetic_scene import Placement, compose

from screenshot_recognition import app as app_module
from screenshot_recognition import service as service_module
from screenshot_recognition.app import AppWindow, SettingsDialog
from screenshot_recognition.config import parse_config, save_config
from screenshot_recognition.logging_setup import PACKAGE_LOGGER
from screenshot_recognition.models import Detection, RecognitionResult
from screenshot_recognition.process_picker import WindowInfo, WindowLostError
from screenshot_recognition.service import State

pytestmark = pytest.mark.gui

BACKEND_LABELS = app_module.BACKEND_LABELS
GAME = WindowInfo(hwnd=111, pid=4242, title="Game - Server 1", class_name="UnityWndClass", rect=(0, 0, 1296, 759))
LAUNCHER = WindowInfo(hwnd=222, pid=4242, title="Launcher", class_name="UnityWndClass", rect=(0, 0, 400, 300))
OTHER = WindowInfo(hwnd=333, pid=555, title="Game", class_name="TkTopLevel", rect=(10, 10, 500, 400))


def textured(width=320, height=200, seed=1):
    return compose(width, height, [Placement("hero", 60, 40), Placement("enemy", 200, 100)], seed=seed)[0]


@pytest.fixture(scope="module")
def tk_root():
    """整个模块共用一个 Tk 根解释器。

    在 pytest 里反复创建、销毁 Tk 根解释器会间歇性地初始化失败（读取 tk.tcl 报文件不存在），
    用裸的 tk.Tk()/destroy() 循环就能复现，与被测代码无关；共用一个解释器可以避开它。
    """
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def make_app(tmp_path, monkeypatch, tk_root):
    created = []
    monkeypatch.setattr(app_module.messagebox, "showwarning", lambda *a, **k: None)
    monkeypatch.setattr(app_module.messagebox, "showerror", lambda *a, **k: None)

    def make(**overrides) -> AppWindow:
        log_level = overrides.pop("log_level", "INFO")
        data = {"storage": {"root": str(tmp_path / "data")}, "target": {"process_id": None, "process_name": None}}
        data.update(overrides)
        config = parse_config(data)
        config_path = tmp_path / "config.json"
        save_config(config, config_path)
        # 主界面挂在隐藏的 Toplevel 上：AppWindow 只用到 Toplevel 和 Tk 都有的方法。
        window = tk.Toplevel(tk_root)
        window.withdraw()
        application = AppWindow(window, config, config_path, log_level=log_level)
        created.append(application)
        return application

    yield make
    for application in created:
        try:
            if application.root.winfo_exists():
                application.on_close()
        except tk.TclError:  # 用例自己已经关闭了窗口
            pass


def banners(app: AppWindow) -> str:
    return str(app.banner.cget("text"))


def pump_until(app: AppWindow, predicate, timeout: float = 5.0) -> None:
    """反复执行界面的轮询处理（相当于 mainloop 里的 after 回调），直到条件成立。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._poll_once()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("界面在超时内没有到达预期状态")


def add_hero_template(app: AppWindow) -> None:
    app.store.create_category("英雄", category_id="hero")
    frame = textured()
    crop = frame[40:84, 60:104]
    app.store.add_template(crop, "hero", source_size=(320, 200), bbox=(60, 40, 44, 44))


class TestSearch:
    def test_builds_and_uses_the_configured_storage(self, make_app):
        app = make_app()
        assert app.store.root.name == "templates" and app.store.root.parent.name == "data"
        assert app.interval_entry.get() == "250"
        assert str(app.start_button.cget("text")) == "开始识别"
        assert str(app.start_button.cget("state")) == "normal"
        assert str(app.freeze_button.cget("state")) == "disabled"

    def test_prefills_search_from_saved_target(self, make_app, monkeypatch):
        listed = []
        monkeypatch.setattr(app_module, "find_pids_by_name", lambda name: listed.append(name) or [4242])
        monkeypatch.setattr(app_module, "list_windows_for_pid", lambda pid: [GAME])
        app = make_app(target={"process_name": "Game.exe", "window_title_contains": "server"})
        assert app.search_entry.get() == "Game.exe" and app.title_filter_entry.get() == "server"
        assert listed == ["Game.exe"]
        assert app.selected is None, "只列出候选，不替用户选择"
        assert len(app.windows_tree.get_children()) == 1

    def test_lists_windows_of_every_instance_for_the_user_to_choose(self, make_app, monkeypatch):
        monkeypatch.setattr(app_module, "find_pids_by_name", lambda name: [4242, 555])
        monkeypatch.setattr(app_module, "list_windows_for_pid", lambda pid: {4242: [GAME, LAUNCHER], 555: [OTHER]}[pid])
        monkeypatch.setattr(app_module, "get_process_name", lambda pid: "Game.exe")
        app = make_app()
        app.search_entry.insert(0, "game")
        app.search_windows()
        assert len(app.windows_tree.get_children()) == 3
        assert "2 个实例" in banners(app) and "PID" in banners(app)
        rows = [app.windows_tree.item(item, "values") for item in app.windows_tree.get_children()]
        assert [row[0] for row in rows] == ["4242", "4242", "555"], "每个实例的窗口都列出，由用户按 PID 选择"

    def test_title_filter_narrows_candidates(self, make_app, monkeypatch):
        monkeypatch.setattr(app_module, "list_windows_for_pid", lambda pid: [GAME, LAUNCHER])
        app = make_app()
        app.search_entry.insert(0, "4242")
        app.title_filter_entry.insert(0, "SERVER")
        app.search_windows()
        assert len(app.windows_tree.get_children()) == 1

    def test_unknown_process_and_missing_windows_are_explained(self, make_app, monkeypatch):
        monkeypatch.setattr(app_module, "find_pids_by_name", lambda name: [])
        monkeypatch.setattr(app_module, "list_windows_for_pid", lambda pid: [])
        app = make_app()
        app.search_entry.insert(0, "nothere")
        app.search_windows()
        assert "没有名为" in banners(app)
        app.search_entry.delete(0, "end")
        app.search_entry.insert(0, "999999")
        app.search_windows()
        assert "没有可见的顶层窗口" in banners(app)
        app.search_entry.delete(0, "end")
        app.search_windows()
        assert "请输入进程" in banners(app)

    def test_selecting_a_row_sets_the_target(self, make_app, monkeypatch):
        monkeypatch.setattr(app_module, "list_windows_for_pid", lambda pid: [GAME])
        monkeypatch.setattr(app_module, "get_process_name", lambda pid: "Game.exe")
        app = make_app()
        app.search_entry.insert(0, "4242")
        app.search_windows()
        assert app.selected is None
        app.windows_tree.selection_set(str(GAME.hwnd))
        app._on_select_window()
        assert app.selected == GAME and banners(app) == ""


class TestCaptureSettings:
    def test_area_options_follow_backend_capabilities(self, make_app):
        app = make_app()
        labels = [BACKEND_LABELS[b] for b in app_module.BACKENDS]
        app.backend_box.current(labels.index("Pillow 窗口截图"))
        app._sync_areas()
        assert list(app.area_box.cget("values")) == ["客户区"]
        assert app.area == "client"
        app.backend_box.current(labels.index("Win32 PrintWindow"))
        app._sync_areas()
        assert list(app.area_box.cget("values")) == ["整个窗口", "客户区"]
        app._sync_areas(select="window")
        assert app.area == "window"

    def test_apply_interval_updates_service_and_config_file(self, make_app):
        app = make_app()
        app.interval_entry.delete(0, "end")
        app.interval_entry.insert(0, "500")
        app.apply_interval()
        assert app.service.config.capture.interval_ms == 500
        assert json.loads(app.config_path.read_text(encoding="utf-8"))["capture"]["interval_ms"] == 500
        assert "已设为 500" in banners(app)

    @pytest.mark.parametrize("text", ["abc", "0", "5", "12.5", ""])
    def test_invalid_interval_is_rejected_with_the_config_untouched(self, make_app, text):
        app = make_app()
        app.interval_entry.delete(0, "end")
        app.interval_entry.insert(0, text)
        app.apply_interval()
        assert app.service.config.capture.interval_ms == 250
        assert json.loads(app.config_path.read_text(encoding="utf-8"))["capture"]["interval_ms"] == 250
        assert "未修改" in banners(app)


class TestPreviewAndResults:
    def test_preview_renders_the_frame_and_warns_about_blank_images(self, make_app, monkeypatch):
        app = make_app()
        monkeypatch.setattr(app_module, "capture_rect", lambda hwnd, area: (0, 0, 320, 200))
        app._show_preview(np.zeros((200, 320, 3), np.uint8), GAME)
        assert app.canvas.image_size == (320, 200)
        assert "黑屏" in banners(app) and "捕获预览" in str(app.view_label.cget("text"))
        app._show_preview(textured(), GAME)
        assert "捕获成功" in banners(app)

    def test_preview_warns_when_capture_differs_from_the_window_rect(self, make_app, monkeypatch):
        app = make_app()
        monkeypatch.setattr(app_module, "capture_rect", lambda hwnd, area: (0, 0, 400, 300))
        app._show_preview(textured(), GAME)
        assert "与窗口矩形 400x300 不同" in banners(app)

    def test_render_update_lists_detections_and_draws_overlays(self, make_app):
        app = make_app()
        result = RecognitionResult(
            frame_sequence=7, captured_at_monotonic=1.0, processed_at_monotonic=1.02, image_size=(320, 200),
            processing_ms=20.0,
            detections=(
                Detection("hero", "英雄", 0.97, (60, 40, 44, 44), "tpl-a"),
                Detection("enemy", "敌人", 0.91, (200, 100, 44, 44), "tpl-b"),
            ),
        )
        app._render_update(result, textured())
        rows = [app.results_tree.item(item, "values") for item in app.results_tree.get_children()]
        assert [row[0] for row in rows] == ["英雄 [hero]", "敌人 [enemy]"]
        assert rows[0][2] == "60, 40, 44x44" and rows[0][3] == "82, 62"
        assert "帧 7" in str(app.view_label.cget("text")) and "2 个目标" in str(app.view_label.cget("text"))
        assert len(app.canvas._overlay_specs) == 2

    def test_latest_warning_is_shown_in_the_banner(self, make_app):
        app = make_app()
        app.service._publish("info", "已加载")
        app.service._publish("warning", "模板库问题: x")
        app._poll_once()
        assert "模板库问题" in banners(app)

    def test_recovery_message_replaces_an_earlier_error_in_the_banner(self, make_app):
        app = make_app()
        app.service._publish("error", "截图失败: 窗口已最小化")
        app._poll_once()
        assert "截图失败" in banners(app)
        app.service._publish("info", "已加载 7 张可用模板")
        app._poll_once()
        assert "截图失败" in banners(app), "普通信息不应冲掉用户还没看到的错误"
        app.service._publish("info", "采集已恢复", clears_error=True)
        app._poll_once()
        assert banners(app) == "采集已恢复"


class TestTemplateLabel:
    def test_library_summary_is_shown_right_after_startup(self, make_app):
        app = make_app()
        add_hero_template(app)
        restarted = make_app()  # 同一个模板库、重新构造主界面：相当于退出后再次启动
        assert "1 张可用模板 / 1 个类别" in str(restarted.template_label.cget("text"))

    def test_problem_files_are_counted_in_the_summary(self, make_app):
        app = make_app()
        add_hero_template(app)
        app.store.list_templates()[0].image_path.write_bytes(b"broken")
        restarted = make_app()
        assert "1 个问题文件" in str(restarted.template_label.cget("text"))


class TestStartStop:
    def test_start_requires_a_selected_window(self, make_app):
        app = make_app()
        app.start()
        assert "请先在列表中选择目标窗口" in banners(app)
        assert app.service.state is State.STOPPED

    def test_start_without_templates_explains_what_to_do(self, make_app):
        app = make_app()
        app.selected = GAME
        app.start()
        assert "没有可用的模板" in banners(app) and app.service.state is State.STOPPED

    def test_start_reports_an_invalid_window(self, make_app, monkeypatch):
        app = make_app()
        add_hero_template(app)
        app.selected = GAME

        def gone(hwnd, pid):
            raise WindowLostError("窗口句柄已失效: hwnd=111")

        monkeypatch.setattr(app_module, "window_target", gone)
        app.start()
        assert "失效" in banners(app) and app.service.state is State.STOPPED

    def test_run_with_an_injected_frame_source(self, make_app, monkeypatch):
        app = make_app()
        add_hero_template(app)
        app.selected = GAME

        class Target:
            hwnd, pid = 111, 4242

            def validate(self):
                return None

        frames = [textured(seed=3), textured(seed=4)]

        def fake_capture(hwnd, backend, area, **kwargs):
            return frames.pop(0) if frames else textured(seed=5)

        monkeypatch.setattr(app_module, "window_target", lambda hwnd, pid: Target())
        monkeypatch.setattr(app_module, "get_process_name", lambda pid: "Game.exe")
        app.service._capture_fn = fake_capture
        app.start()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                app._poll_once()
                if len(app.results_tree.get_children()) >= 1 and app.service.stats().processed >= 3:
                    break
                time.sleep(0.01)
            stats = app.service.stats()
            assert stats.state is State.RUNNING and stats.processed >= 3
            assert "英雄" in str(app.results_tree.item(app.results_tree.get_children()[0], "values")[0])
            assert str(app.start_button.cget("state")) == "disabled"
            assert str(app.stop_button.cget("state")) == "normal"
            assert str(app.freeze_button.cget("state")) == "normal"
            assert str(app.backend_box.cget("state")) == "disabled", "识别期间不能更换截图后端"
            assert "Game.exe" in json.loads(app.config_path.read_text(encoding="utf-8"))["target"]["process_name"]
        finally:
            app.stop()
        assert app.service.state is State.STOPPED
        assert str(app.start_button.cget("state")) == "normal"

    def test_annotate_latest_uses_the_newest_frame(self, make_app):
        app = make_app()
        add_hero_template(app)
        app.service._last_captured = textured(seed=8)
        app._poll_once()
        assert str(app.freeze_button.cget("state")) == "normal"
        app.annotate_latest()
        assert app._annotation.image.shape[:2] == (200, 320)

    def test_annotate_latest_without_any_frame_explains(self, make_app):
        app = make_app()
        app.annotate_latest()
        assert "还没有可用的画面" in banners(app)


class TestWindowLost:
    def test_lost_window_pauses_capture_and_user_can_resume(self, make_app, monkeypatch):
        """真实流程：采样线程发现句柄失效 → 界面列出重新枚举的候选 → 用户重选 → “继续识别”。"""
        app = make_app(capture={"interval_ms": 20})
        add_hero_template(app)
        app.selected = GAME
        state = {"first": True}

        class Target:
            hwnd, pid = 111, 4242

            def __init__(self) -> None:
                self.validations = 0
                self.fragile = state["first"]
                state["first"] = False

            def validate(self) -> None:
                self.validations += 1
                if self.fragile and self.validations > 3:
                    raise WindowLostError("窗口句柄已失效: hwnd=111")

        captures = []
        monkeypatch.setattr(app_module, "window_target", lambda hwnd, pid: Target())
        monkeypatch.setattr(service_module, "list_windows_for_pid", lambda pid: [GAME])

        def fake_capture(hwnd, backend, area, **kwargs):
            captures.append(1)
            return textured(seed=6)

        app.service._capture_fn = fake_capture
        app.start()
        try:
            pump_until(app, lambda: app.service.state is State.WINDOW_LOST and app.selected is None)
            assert len(app.windows_tree.get_children()) == 1, "列表换成重新枚举出的候选窗口"
            assert "重新选择" in banners(app)
            assert str(app.start_button.cget("text")) == "继续识别"
            paused_at = len(captures)
            time.sleep(0.1)
            assert len(captures) == paused_at, "失效后不再用旧句柄采集"
            app.windows_tree.selection_set(str(GAME.hwnd))
            app._on_select_window()
            app.start()  # 用户点击“继续识别”
            assert app.service.state is State.RUNNING
            pump_until(app, lambda: len(captures) >= paused_at + 3)
            assert str(app.start_button.cget("text")) == "开始识别"
        finally:
            app.stop()

    def test_close_stops_the_service(self, make_app):
        app = make_app()
        add_hero_template(app)
        app.root.update_idletasks()
        app.on_close()
        assert app.service.state is State.STOPPED
        assert not app.root.winfo_exists(), "关闭后主窗口被销毁"


class TestSettingsDialog:
    def make_dialog(self, make_app) -> tuple[SettingsDialog, list]:
        app = make_app()
        applied = []
        dialog = SettingsDialog(app.root, app.config, on_apply=applied.append)
        dialog.withdraw()
        return dialog, applied

    def test_valid_input_builds_a_new_config(self, make_app):
        dialog, applied = self.make_dialog(make_app)
        dialog.threshold.delete(0, "end")
        dialog.threshold.insert(0, "0.92")
        dialog.nms.delete(0, "end")
        dialog.nms.insert(0, "0.5")
        dialog.width.insert(0, "1280")
        dialog.height.insert(0, "720")
        dialog.preserve_color.set(False)
        assert dialog.apply() is True
        (config,) = applied
        assert config.recognition.default_threshold == 0.92 and config.recognition.nms_iou_threshold == 0.5
        assert config.capture.expected_size == (1280, 720) and config.recognition.preserve_color is False

    @pytest.mark.parametrize(
        "field, text, fragment",
        [("threshold", "x", "数字"), ("threshold", "2", "default_threshold"), ("nms", "0", "nms_iou_threshold"),
         ("width", "abc", "整数"), ("height", "-5", "正整数")],
    )
    def test_invalid_input_keeps_the_current_config(self, make_app, field, text, fragment):
        dialog, applied = self.make_dialog(make_app)
        if field == "height":
            dialog.width.insert(0, "640")  # 宽度合法，只让高度出错
        entry = getattr(dialog, field)
        entry.delete(0, "end")
        entry.insert(0, text)
        assert dialog.apply() is False and applied == []
        assert fragment in str(dialog.status.cget("text"))

    def test_empty_size_clears_the_expected_size(self, make_app):
        app = make_app(capture={"expected_size": [1280, 720]})
        applied = []
        dialog = SettingsDialog(app.root, app.config, on_apply=applied.append)
        dialog.withdraw()
        assert dialog.width.get() == "1280"
        dialog.width.delete(0, "end")
        dialog.height.delete(0, "end")
        assert dialog.apply() is True and applied[0].capture.expected_size is None


class TestLogging:
    def test_own_log_lines_reach_the_pane_without_entry_point_setup(self, make_app, monkeypatch):
        # 界面单独使用时没有调用 setup_logging；面板默认显示 INFO，本程序的 INFO 日志也要能看到。
        monkeypatch.setattr(logging.getLogger(PACKAGE_LOGGER), "level", logging.NOTSET)
        app = make_app()
        app_module.logger.info("测试日志 %d", 1)
        pump_until(app, lambda: "测试日志 1" in app.log_text.get("1.0", "end"))
        text = app.log_text.get("1.0", "end")
        assert "INFO" in text
        assert "screenshot_recognition" not in text, "本程序的日志在面板里省略日志器名"

    def test_pane_level_follows_the_requested_startup_level(self, make_app, monkeypatch):
        monkeypatch.setattr(logging.getLogger(PACKAGE_LOGGER), "level", logging.NOTSET)
        app = make_app(log_level="DEBUG")
        assert app.log_level_box.get() == "DEBUG"
        app_module.logger.debug("调试日志")
        pump_until(app, lambda: "调试日志" in app.log_text.get("1.0", "end"))

    def test_unknown_log_level_is_rejected(self, make_app, tk_root, tmp_path):
        config = parse_config({"storage": {"root": str(tmp_path / "data")}})
        window = tk.Toplevel(tk_root)
        window.withdraw()
        with pytest.raises(ValueError) as info:
            AppWindow(window, config, tmp_path / "config.json", log_level="VERBOSE")
        assert "VERBOSE" in str(info.value)
        window.destroy()

    def test_changing_the_level_updates_package_logger_not_the_root_logger(self, make_app, monkeypatch):
        package = logging.getLogger(PACKAGE_LOGGER)
        monkeypatch.setattr(package, "level", package.level)
        root_level = logging.getLogger().level
        app = make_app()
        app.log_level_box.current(list(app_module.LOG_LEVELS).index("WARNING"))
        app.change_log_level()
        assert package.level == logging.WARNING
        assert logging.getLogger().level == root_level, "不应改动根日志器的级别"
        pump_until(app, lambda: "日志级别已切换为 WARNING" in app.log_text.get("1.0", "end"))


class _FakeRoot:
    """只提供窗口尺寸计算需要的三样东西：tk scaling 和屏幕宽高。"""

    def __init__(self, scaling, width, height) -> None:
        self.tk = SimpleNamespace(call=lambda *_args: scaling)
        self._size = (width, height)

    def winfo_screenwidth(self) -> int:
        return self._size[0]

    def winfo_screenheight(self) -> int:
        return self._size[1]


class TestWindowSizing:
    def test_default_size_at_100_percent_on_full_hd(self):
        assert app_module._initial_window_size(_FakeRoot(96 / 72, 1920, 1080)) == (1380, 920)
        assert app_module._minimum_window_size(_FakeRoot(96 / 72, 1920, 1080)) == (1100, 740)

    def test_default_size_grows_with_display_scaling(self):
        # 150% 缩放的 4K 屏：控件大 1.5 倍，窗口也要大 1.5 倍
        assert app_module._initial_window_size(_FakeRoot(144 / 72, 3840, 2160)) == (2070, 1380)
        assert app_module._minimum_window_size(_FakeRoot(144 / 72, 3840, 2160)) == (1650, 1110)

    def test_default_size_never_exceeds_the_screen(self):
        # 125% 缩放的 1080p 屏：按比例要 1725x1150，高度超过屏幕，只能压缩到屏幕以内
        assert app_module._initial_window_size(_FakeRoot(120 / 72, 1920, 1080)) == (1725, 980)
        assert app_module._minimum_window_size(_FakeRoot(120 / 72, 1920, 1080)) == (1375, 925)

    def test_unknown_scaling_falls_back_to_100_percent(self):
        def failing_call(*_args):
            raise tk.TclError("查询不到缩放比例")

        root = SimpleNamespace(tk=SimpleNamespace(call=failing_call), winfo_screenwidth=lambda: 1920, winfo_screenheight=lambda: 1080)
        root.winfo_screenwidth = lambda: 1920
        root.winfo_screenheight = lambda: 1080
        assert app_module._initial_window_size(root) == (1380, 920)


class TestResultTable:
    def test_columns_fit_long_category_names_and_coordinates(self, make_app):
        import tkinter.font as tkfont

        app = make_app()
        font = tkfont.Font(root=app.root, name="TkDefaultFont", exists=True)
        longest = {
            "category": "取消按钮 [cancel_button]",
            "score": "1.000",
            "bbox": "1919, 1079, 1920x1080",
            "center": "1919, 1079",
            "template": "tpl-4b3b4a",
        }
        for column, text in longest.items():
            width = int(app.results_tree.column(column, "width"))
            assert width >= font.measure(text) + 16, f"{column} 列宽 {width} 放不下 {text!r}"


class TestEntryPoint:
    """python -m screenshot_recognition 的入口：先校验配置，再初始化日志和主窗口。"""

    @pytest.fixture(autouse=True)
    def keep_process_wide_state_untouched(self, monkeypatch):
        # 入口会声明 DPI 感知并初始化全局日志，这两件事会影响同一进程里的其他测试。
        monkeypatch.setattr(app_module, "enable_dpi_awareness", lambda: "per-monitor")

    def test_invalid_config_refuses_to_start_with_exit_code_2(self, tmp_path, monkeypatch, capsys):
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps({"capture": {"interval_ms": 0}}), encoding="utf-8")
        shown, logging_calls = [], []
        monkeypatch.setattr(app_module, "_show_startup_error", lambda title, message: shown.append((title, message)))
        monkeypatch.setattr(app_module, "setup_logging", lambda *args, **kwargs: logging_calls.append(args))

        assert app_module.main(["--config", str(config_path)]) == 2

        title, message = shown[0]
        assert title == "配置无效" and str(config_path) in message and "不会退回默认值" in message
        assert "配置无效，程序未启动" in capsys.readouterr().err
        assert logging_calls == [], "配置无效时不应走到初始化日志这一步"

    def test_first_start_writes_the_default_config_and_opens_the_main_window(self, tmp_path, monkeypatch, tk_root):
        config_path = tmp_path / "data" / "config.json"
        windows, levels, created, loops = [], [], [], []
        build = app_module.AppWindow

        def hidden_window():
            # 主界面挂在隐藏的 Toplevel 上：入口只用到了 Toplevel 和 Tk 都有的方法。
            window = tk.Toplevel(tk_root)
            window.withdraw()
            windows.append(window)
            return window

        monkeypatch.setattr(app_module.tk, "Tk", hidden_window)
        monkeypatch.setattr(tk.Misc, "mainloop", lambda self, n=0: loops.append(n))
        monkeypatch.setattr(app_module, "AppWindow", lambda *args, **kwargs: created.append(build(*args, **kwargs)) or created[0])
        monkeypatch.setattr(app_module, "setup_logging", lambda *args, **kwargs: levels.append(kwargs.get("level")) or tmp_path / "app.log")
        try:
            assert app_module.main(["--config", str(config_path), "--log-level", "DEBUG"]) == 0
        finally:
            for application in created:
                if application.root.winfo_exists():
                    application.on_close()

        assert json.loads(config_path.read_text(encoding="utf-8")) == parse_config({}).to_dict(), "第一次启动应写入默认配置"
        assert levels == [logging.DEBUG], "--log-level 应传给日志初始化"
        assert loops == [0] and len(created) == 1 and created[0].root is windows[0]
