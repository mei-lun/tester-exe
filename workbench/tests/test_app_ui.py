"""第一页“窗口获取”（原来的主界面）：目标选择、设置、预览、结果渲染和窗口失效处理。窗口在测试中不显示。

主窗口（workbench.AppWindow）在这里用一个只记下横幅和状态栏文字的替身代替，见 FakeApp；
真正的主窗口在 test_workbench.py 里。
"""
from __future__ import annotations

import json
import logging
import time
import tkinter as tk
from types import SimpleNamespace

import numpy as np
import pytest
from synthetic_scene import Placement, compose

import capture_page as page_module
from capture_page import CapturePage, SettingsDialog
from screenshot_recognition import service as service_module
from screenshot_recognition.config import parse_config, save_config
from screenshot_recognition.models import Detection, RecognitionResult
from screenshot_recognition.process_picker import WindowInfo, WindowLostError
from screenshot_recognition.service import State
from screenshot_recognition.window_capture import WindowNotCapturableError

pytestmark = pytest.mark.gui

GAME = WindowInfo(hwnd=111, pid=4242, title="Game - Server 1", class_name="UnityWndClass", rect=(0, 0, 1296, 759))
LAUNCHER = WindowInfo(hwnd=222, pid=4242, title="Launcher", class_name="UnityWndClass", rect=(0, 0, 400, 300))
OTHER = WindowInfo(hwnd=333, pid=555, title="Game", class_name="TkTopLevel", rect=(10, 10, 500, 400))
UNTITLED = WindowInfo(hwnd=444, pid=4242, title="", class_name="UnityWndClass", rect=(0, 0, 300, 200))


def textured(width=320, height=200, seed=1):
    return compose(width, height, [Placement("hero", 60, 40), Placement("enemy", 200, 100)], seed=seed)[0]


class FakeApp:
    """主窗口里第一页用到的几个方法：记下横幅和状态栏的文字。"""

    def __init__(self) -> None:
        self.banner = ""
        self.banner_level = "info"
        self.status = ""
        self.target_changes = 0
        self.points: list[tuple[int, int]] = []

    def set_banner(self, text: str, level: str = "info") -> None:
        self.banner, self.banner_level = text, level if text else "info"

    def set_status(self, text: str) -> None:
        self.status = text

    def target_changed(self) -> None:
        self.target_changes += 1

    def pick_point(self, x: int, y: int) -> None:
        self.points.append((x, y))


@pytest.fixture
def listing(monkeypatch):
    """替身组件：有窗口的进程，以及每个进程的窗口。测试按需改 processes 和 windows。

    进程列表给的是排好序的（排序在 list_processes_with_windows 里做，第一页照它给的顺序显示）。
    """
    state = SimpleNamespace(
        processes=[(4242, "Game.exe", 2), (555, "Other.exe", 1)],
        windows={4242: [GAME, LAUNCHER], 555: [OTHER]},
        names={4242: "Game.exe", 555: "Other.exe"},
        fail=None,  # 设成 "processes" 或 "windows" 时对应的枚举抛异常
    )

    def processes():
        if state.fail == "processes":
            raise RuntimeError("组件加载不出来")
        return list(state.processes)

    def windows(pid):
        if state.fail == "windows":
            raise RuntimeError("组件加载不出来")
        return list(state.windows.get(pid, []))

    def describe(hwnd):
        for candidates in state.windows.values():
            for window in candidates:
                if window.hwnd == hwnd:
                    return window
        raise WindowLostError(f"窗口句柄已失效: hwnd={hwnd}")

    monkeypatch.setattr(page_module, "list_processes_with_windows", processes)
    monkeypatch.setattr(page_module, "list_windows_for_pid", windows)
    monkeypatch.setattr(page_module, "describe_window", describe)
    monkeypatch.setattr(page_module, "get_process_name", lambda pid: state.names.get(pid))
    return state


@pytest.fixture
def make_page(tmp_path, monkeypatch, tk_root, listing):
    created = []
    shown = []
    monkeypatch.setattr(page_module.messagebox, "showwarning", lambda *args, **kwargs: shown.append(args[0]) or None)
    monkeypatch.setattr(page_module.messagebox, "showerror", lambda *args, **kwargs: None)

    def make(**overrides) -> tuple[CapturePage, FakeApp]:
        data = {"storage": {"root": str(tmp_path / "data")}, "target": {"process_id": None, "process_name": None}}
        data.update(overrides)
        config = parse_config(data)
        config_path = tmp_path / "config.json"
        save_config(config, config_path)
        # 第一页挂在隐藏的 Toplevel 上。
        window = tk.Toplevel(tk_root)
        window.withdraw()
        app = FakeApp()
        page = CapturePage(window, app, config, config_path)
        page.dialogs = shown
        created.append(page)
        return page, app

    yield make
    for page in created:
        page.close()
        if page.master.winfo_exists():
            page.master.destroy()


def choose_process(page: CapturePage, pid: int) -> None:
    index = [item[0] for item in page._processes].index(pid)
    page.process_box.current(index)
    page._on_select_process()


def choose_window(page: CapturePage, hwnd: int) -> None:
    index = [window.hwnd for window in page._windows].index(hwnd)
    page.window_box.current(index)
    page._on_select_window()


def window_values(page: CapturePage) -> tuple[str, ...]:
    return tuple(page.window_box.cget("values"))


def pump_until(page: CapturePage, predicate, timeout: float = 5.0) -> None:
    """反复执行页面的轮询处理（相当于 mainloop 里的 after 回调），直到条件成立。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        page.poll()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("界面在超时内没有到达预期状态")


def add_hero_template(page: CapturePage) -> None:
    page.store.create_category("英雄", category_id="hero")
    frame = textured()
    crop = frame[40:84, 60:104]
    page.store.add_template(crop, "hero", source_size=(320, 200), bbox=(60, 40, 44, 44))


class TestTargetDropdowns:
    def test_builds_and_uses_the_configured_storage(self, make_page):
        page, app = make_page()
        assert page.store.root.name == "templates" and page.store.root.parent.name == "data"
        assert page.interval_entry.get() == "250"
        assert str(page.start_button.cget("text")) == "开始识别"
        assert str(page.start_button.cget("state")) == "normal"
        assert str(page.freeze_button.cget("state")) == "disabled"

    def test_startup_lists_processes_and_how_to_choose_but_never_selects_a_window(self, make_page):
        page, app = make_page()
        assert page.selected is None and page.window_box.get() == "" and window_values(page) == ()
        assert tuple(page.process_box.cget("values")) == ("Game.exe (4242)", "Other.exe (555)"), "按进程名排序"
        assert "请在“进程”下拉框里选择目标进程" in app.banner and "窗口" in app.banner

    def test_remembered_process_is_chosen_for_the_user_when_it_has_one_instance(self, make_page):
        page, app = make_page(target={"process_name": "game"})  # 不区分大小写，.exe 可省略
        assert page.process_box.get() == "Game.exe (4242)"
        assert window_values(page) == (
            "Game - Server 1 · 句柄 111 · UnityWndClass · 1296x759",
            "Launcher · 句柄 222 · UnityWndClass · 400x300",
        )
        assert page.selected is None, "只列出候选，不替用户选择"

    def test_a_remembered_process_with_a_single_window_is_still_not_chosen_at_startup(self, make_page, listing):
        listing.windows = {4242: [GAME], 555: [OTHER]}
        page, app = make_page(target={"process_name": "Game.exe"})
        assert page.process_box.get() == "Game.exe (4242)"
        assert window_values(page) == ("Game - Server 1 · 句柄 111 · UnityWndClass · 1296x759",) and page.selected is None
        choose_process(page, 4242)  # 用户自己点了这个进程：这时候唯一的那个窗口直接选上
        assert page.selected == GAME

    def test_remembered_process_with_several_instances_asks_for_a_pid(self, make_page, listing):
        listing.processes = [(4242, "Game.exe", 2), (555, "Game.exe", 1)]
        page, app = make_page(target={"process_name": "Game.exe"})
        assert page.process_box.get() == "" and window_values(page) == ()
        assert "2 个实例" in app.banner and "PID" in app.banner and app.banner_level == "warning"

    def test_remembered_process_that_is_not_running_is_explained(self, make_page):
        page, app = make_page(target={"process_name": "Nothere.exe"})
        assert page.process_box.get() == ""
        assert "上次使用的进程“Nothere.exe”现在没有在运行" in app.banner and app.banner_level == "warning"

    def test_every_instance_of_a_process_name_is_its_own_item(self, make_page, listing):
        listing.processes = [(4242, "Game.exe", 2), (555, "Game.exe", 1), (777, "Game.exe", 1)]
        page, app = make_page()
        assert tuple(page.process_box.cget("values")) == ("Game.exe (4242)", "Game.exe (555)", "Game.exe (777)")

    def test_choosing_a_process_lists_its_windows_for_the_user_to_choose(self, make_page):
        page, app = make_page()
        choose_process(page, 4242)
        assert len(page._windows) == 2, "一个进程的多个顶层窗口都列出，由用户选"
        assert page.selected is None and page.window_box.get() == ""

    def test_choosing_a_process_with_a_single_window_selects_it(self, make_page, listing):
        listing.windows = {4242: [GAME], 555: [OTHER]}
        page, app = make_page()
        choose_process(page, 4242)
        assert page.selected == GAME, "只有一个候选窗口时没有选错的可能，不用再点一次下拉框"
        assert page.window_box.get() == "Game - Server 1 · 句柄 111 · UnityWndClass · 1296x759"
        assert app.banner == "" and app.target_changes >= 1

    def test_choosing_a_window_sets_the_target(self, make_page):
        page, app = make_page()
        choose_process(page, 4242)
        told = app.target_changes
        choose_window(page, 111)
        assert page.selected == GAME and app.banner == ""
        assert app.target_changes == told + 1, "主窗口被通知目标窗口变了（第二页跟着改）"
        assert page.window_box.get() == "Game - Server 1 · 句柄 111 · UnityWndClass · 1296x759"

    def test_untitled_window_is_shown_with_its_class_and_handle(self, make_page, listing):
        listing.windows = {4242: [UNTITLED], 555: [OTHER]}
        page, app = make_page()
        choose_process(page, 4242)
        assert window_values(page) == ("UnityWndClass (hwnd=444) · 句柄 444 · UnityWndClass · 300x200",)

    def test_refresh_lists_candidates_again_and_clears_the_selection(self, make_page, listing):
        page, app = make_page()
        choose_process(page, 4242)
        choose_window(page, 111)
        listing.windows = {4242: [LAUNCHER], 555: [OTHER]}
        page.refresh_lists()
        assert page.selected is None and page.window_box.get() == "", "原来点“刷新”也会取消选择、只列候选"
        assert window_values(page) == ("Launcher · 句柄 222 · UnityWndClass · 400x300",)

    def test_a_process_that_disappeared_takes_its_selection_with_it(self, make_page, listing):
        page, app = make_page()
        choose_process(page, 4242)
        choose_window(page, 111)
        listing.processes = [(555, "Other.exe", 1)]
        page.refresh_processes()
        assert page.process_box.get() == "" and page.selected is None and page.window_box.get() == ""

    def test_a_process_without_windows_is_explained(self, make_page, listing):
        listing.windows = {4242: [], 555: [OTHER]}
        page, app = make_page()
        choose_process(page, 4242)
        assert window_values(page) == ()
        assert "PID 4242 现在没有可见的顶层窗口" in app.banner and app.banner_level == "warning"

    def test_enumeration_failure_is_reported_and_does_not_crash(self, make_page, listing):
        listing.fail = "processes"
        page, app = make_page()
        assert "列出进程失败" in app.banner and app.banner_level == "error"
        assert page.process_box.get() == "" and page.selected is None
        listing.fail = None
        page.refresh_processes()  # 恢复以后照常列出
        assert tuple(page.process_box.cget("values")) == ("Game.exe (4242)", "Other.exe (555)")
        listing.fail = "windows"
        choose_process(page, 4242)
        assert window_values(page) == () and page.selected is None
        assert "枚举窗口失败" in app.banner and app.banner_level == "error"

    def test_select_window_finds_the_process_of_a_handle(self, make_page, listing):
        listing.windows = {4242: [GAME, LAUNCHER, UNTITLED], 555: [OTHER]}
        page, app = make_page()
        assert page.select_window(444) is True
        assert page.process_box.get() == "Game.exe (4242)" and page.selected == UNTITLED
        assert page.select_window(99999) is False and page.selected == UNTITLED, "找不到的句柄：返回 False，原来的选择不动"


class TestCaptureSettings:
    def test_area_options_follow_backend_capabilities(self, make_page):
        page, app = make_page()
        labels = [page_module.BACKEND_LABELS[b] for b in page_module.BACKENDS]
        page.backend_box.current(labels.index("Pillow 窗口截图"))
        page._sync_areas()
        assert list(page.area_box.cget("values")) == ["客户区"]
        assert page.area == "client"
        page.backend_box.current(labels.index("Win32 PrintWindow"))
        page._sync_areas()
        assert list(page.area_box.cget("values")) == ["整个窗口", "客户区"]
        page._sync_areas(select="window")
        assert page.area == "window"

    def test_apply_interval_updates_service_and_config_file(self, make_page):
        page, app = make_page()
        page.interval_entry.delete(0, "end")
        page.interval_entry.insert(0, "500")
        page.apply_interval()
        assert page.service.config.capture.interval_ms == 500
        assert json.loads(page.config_path.read_text(encoding="utf-8"))["capture"]["interval_ms"] == 500
        assert "已设为 500" in app.banner

    @pytest.mark.parametrize("text", ["abc", "0", "5", "12.5", ""])
    def test_invalid_interval_is_rejected_with_the_config_untouched(self, make_page, text):
        page, app = make_page()
        page.interval_entry.delete(0, "end")
        page.interval_entry.insert(0, text)
        page.apply_interval()
        assert page.service.config.capture.interval_ms == 250
        assert json.loads(page.config_path.read_text(encoding="utf-8"))["capture"]["interval_ms"] == 250
        assert "未修改" in app.banner and app.banner_level == "error"


class TestPreviewAndResults:
    def test_preview_renders_the_frame_and_warns_about_blank_images(self, make_page, monkeypatch):
        page, app = make_page()
        monkeypatch.setattr(page_module, "capture_rect", lambda hwnd, area: (0, 0, 320, 200))
        page._show_preview(np.zeros((200, 320, 3), np.uint8), GAME)
        assert page.canvas.image_size == (320, 200)
        assert "黑屏" in app.banner and "捕获预览" in str(page.view_label.cget("text"))
        page._show_preview(textured(), GAME)
        assert "捕获成功" in app.banner

    def test_preview_warns_when_capture_differs_from_the_window_rect(self, make_page, monkeypatch):
        page, app = make_page()
        monkeypatch.setattr(page_module, "capture_rect", lambda hwnd, area: (0, 0, 400, 300))
        page._show_preview(textured(), GAME)
        assert "与窗口矩形 400x300 不同" in app.banner

    def test_preview_captures_in_the_background_with_the_chosen_backend(self, make_page, monkeypatch):
        page, app = make_page()
        choose_process(page, 4242)
        choose_window(page, 111)
        labels = [page_module.BACKEND_LABELS[b] for b in page_module.BACKENDS]
        page.backend_box.current(labels.index("Win32 PrintWindow"))
        page._sync_areas(select="window")
        calls = []

        def fake_capture(hwnd, backend, area, **kwargs):
            calls.append((hwnd, backend, area, kwargs))
            return textured()

        monkeypatch.setattr(page_module, "capture", fake_capture)
        monkeypatch.setattr(page_module, "capture_rect", lambda hwnd, area: (0, 0, 320, 200))
        page.preview_capture()
        assert "正在用 Win32 PrintWindow/整个窗口 捕获预览" in app.banner
        assert str(page.preview_button.cget("state")) == "disabled", "截图在后台进行，这期间不能再点"
        pump_until(page, lambda: not page._preview_busy)
        assert calls == [(111, "print_window", "window", {"expected_pid": 4242, "full_content": True})]
        assert page.canvas.image_size == (320, 200) and "捕获成功" in app.banner
        assert str(page.preview_button.cget("state")) == "normal"

    def test_capture_failure_is_reported_and_the_button_comes_back(self, make_page, monkeypatch):
        page, app = make_page()
        choose_process(page, 4242)
        choose_window(page, 111)

        def failing(hwnd, backend, area, **kwargs):
            raise WindowNotCapturableError("窗口没有完整落在桌面范围内")

        monkeypatch.setattr(page_module, "capture", failing)
        page.preview_capture()
        pump_until(page, lambda: not page._preview_busy)
        assert app.banner == "操作失败: 窗口没有完整落在桌面范围内" and app.banner_level == "error"
        assert str(page.preview_button.cget("state")) == "normal"

    def test_capture_and_annotate_opens_the_annotation_window_with_the_captured_frame(self, make_page, monkeypatch):
        page, app = make_page()
        choose_process(page, 4242)
        choose_window(page, 111)
        monkeypatch.setattr(page_module, "capture", lambda hwnd, backend, area, **kwargs: textured(seed=9))
        page.capture_and_annotate()
        pump_until(page, lambda: page._annotation is not None)
        assert page._annotation.title() == "标注（捕获帧）"
        assert page._annotation.image.shape[:2] == (200, 320)
        page._annotation.destroy()

    def test_render_update_lists_detections_and_draws_overlays(self, make_page):
        page, app = make_page()
        result = RecognitionResult(
            frame_sequence=7, captured_at_monotonic=1.0, processed_at_monotonic=1.02, image_size=(320, 200),
            processing_ms=20.0,
            detections=(
                Detection("hero", "英雄", 0.97, (60, 40, 44, 44), "tpl-a"),
                Detection("enemy", "敌人", 0.91, (200, 100, 44, 44), "tpl-b"),
            ),
        )
        page._render_update(result, textured())
        rows = [page.results_tree.item(item, "values") for item in page.results_tree.get_children()]
        assert [row[0] for row in rows] == ["英雄 [hero]", "敌人 [enemy]"]
        assert rows[0][2] == "60, 40, 44x44" and rows[0][3] == "82, 62"
        assert "帧 7" in str(page.view_label.cget("text")) and "2 个目标" in str(page.view_label.cget("text"))
        assert len(page.canvas._overlay_specs) == 2

    def test_text_annotation_uses_preview_and_saves_live_category(self, make_page, monkeypatch):
        from screenshot_recognition.text_recognition import TextRead

        page, _app = make_page()
        page.select_window(GAME.hwnd)
        monkeypatch.setattr("screenshot_recognition.text_annotation.installed_languages", lambda: ("en-US",))
        page._show_preview(textured(), GAME)
        assert str(page.text_button.cget("state")) == "normal"
        page.annotate_text()
        dialog = page._text_window
        try:
            dialog.label.set("玩家 ID")
            dialog.expected.set("Player7")
            dialog.whole_image()
            dialog.save()
            assert page.text_categories() == {dialog.rule_id: "玩家 ID"}
            assert page.text_store.load()[0].region == (0, 0, 320, 200)
            page._render_text((TextRead("玩家 ID", "Player8", (30, 24, 30, 14), False),), None, preview=True)
            rows = [page.results_tree.item(row, "values") for row in page.results_tree.get_children()]
            assert rows[-1][-1] == "Player8"
        finally:
            dialog.destroy()

    def test_latest_warning_is_shown_in_the_banner(self, make_page):
        page, app = make_page()
        page.service._publish("info", "已加载")
        page.service._publish("warning", "模板库问题: x")
        page.poll()
        assert "模板库问题" in app.banner

    def test_recovery_message_replaces_an_earlier_error_in_the_banner(self, make_page):
        page, app = make_page()
        page.service._publish("error", "截图失败: 窗口已最小化")
        page.poll()
        assert "截图失败" in app.banner
        page.service._publish("info", "已加载 7 张可用模板")
        page.poll()
        assert "截图失败" in app.banner, "普通信息不应冲掉用户还没看到的错误"
        page.service._publish("info", "采集已恢复", clears_error=True)
        page.poll()
        assert app.banner == "采集已恢复"

    def test_status_bar_and_metrics_follow_the_service(self, make_page):
        page, app = make_page()
        page.poll()
        assert app.status == (
            "已停止   |   模板 0   |   帧 -   |   间隔 250ms（实测 -）   |   识别 -   |   帧龄 -   |   丢弃 0   |   拒绝 0   |   命中 0"
        )
        assert str(page.metrics["状态"].cget("text")) == "已停止" and str(page.metrics["画面尺寸"].cget("text")) == "-"
        page._show_preview(textured(), GAME)
        page.poll()
        assert str(page.metrics["画面尺寸"].cget("text")) == "(320, 200)"

    def test_click_on_the_picture_takes_a_point_and_hover_shows_image_coordinates(self, make_page):
        page, app = make_page()
        page.canvas.set_image(textured())
        page.canvas.set_zoom(1.0)  # 固定缩放：布局不依赖尚未显示的画布尺寸
        layout = page.canvas.layout
        x, y = layout.image_to_canvas(82, 62)
        page._on_canvas_motion(SimpleNamespace(x=x, y=y))
        assert app.status.endswith("   |   鼠标 (82, 62)"), "鼠标停在画面上时状态栏末尾显示画面坐标"
        page._on_canvas_click(SimpleNamespace(x=x, y=y))
        assert app.points == [(82, 62)], "在画面上点一下，这个点交给主窗口（填进第二页）"
        outside_x, outside_y = layout.image_to_canvas(319, 199)
        page._on_canvas_motion(SimpleNamespace(x=outside_x + 40, y=outside_y))
        assert "鼠标 (" not in app.status, "鼠标移到画面外面不再显示坐标"
        page._on_canvas_click(SimpleNamespace(x=outside_x + 40, y=outside_y))
        assert app.points == [(82, 62)], "画面外面的点击不是取点"

    def test_no_picture_means_no_points(self, make_page):
        page, app = make_page()
        page._on_canvas_click(SimpleNamespace(x=5, y=5))
        page._on_canvas_motion(SimpleNamespace(x=5, y=5))
        assert app.points == [] and "鼠标 (" not in app.status


class TestTemplateLabel:
    def test_library_summary_is_shown_right_after_startup(self, make_page):
        page, app = make_page()
        add_hero_template(page)
        restarted, _ = make_page()  # 同一个模板库、重新构造界面：相当于退出后再次启动
        assert "1 张可用模板 / 1 个类别" in str(restarted.template_label.cget("text"))

    def test_problem_files_are_counted_in_the_summary(self, make_page):
        page, app = make_page()
        add_hero_template(page)
        page.store.list_templates()[0].image_path.write_bytes(b"broken")
        restarted, _ = make_page()
        assert "1 个问题文件" in str(restarted.template_label.cget("text"))


class TestStartStop:
    def test_start_requires_a_selected_window(self, make_page):
        page, app = make_page()
        page.start()
        assert "请先在“窗口”下拉框中选择目标窗口" in app.banner
        assert page.service.state is State.STOPPED

    def test_start_without_templates_explains_what_to_do(self, make_page):
        page, app = make_page()
        page.selected = GAME
        page.start()
        assert "没有可用的模板" in app.banner and page.service.state is State.STOPPED
        assert page.dialogs == ["没有可用的模板"], "弹窗说明该先做什么"

    def test_start_reports_an_invalid_window(self, make_page, monkeypatch):
        page, app = make_page()
        add_hero_template(page)
        page.selected = GAME

        def gone(hwnd, pid):
            raise WindowLostError("窗口句柄已失效: hwnd=111")

        monkeypatch.setattr(page_module, "window_target", gone)
        page.start()
        assert "失效" in app.banner and app.banner_level == "error" and page.service.state is State.STOPPED

    def test_start_writes_the_chosen_backend_and_area_into_the_config(self, make_page, monkeypatch):
        page, app = make_page()
        add_hero_template(page)
        page.selected = GAME

        class Target:
            hwnd, pid = 111, 4242

            def validate(self) -> None:
                return None

        monkeypatch.setattr(page_module, "window_target", lambda hwnd, pid: Target())
        labels = [page_module.BACKEND_LABELS[b] for b in page_module.BACKENDS]
        page.backend_box.current(labels.index("Win32 PrintWindow"))
        page._sync_areas(select="window")
        monkeypatch.setattr(page_module, "get_process_name", lambda pid: "Game.exe")
        page.service._capture_fn = lambda *args, **kwargs: textured()
        page.start()
        try:
            saved = json.loads(page.config_path.read_text(encoding="utf-8"))
            assert (saved["capture"]["backend"], saved["capture"]["area"]) == ("print_window", "window"), "预览用什么，采集就用什么"
            assert saved["target"]["process_name"] == "Game.exe", "记下进程名，下次启动时预选它"
        finally:
            page.stop()

    def test_run_with_an_injected_frame_source(self, make_page, monkeypatch):
        page, app = make_page()
        add_hero_template(page)
        page.selected = GAME

        class Target:
            hwnd, pid = 111, 4242

            def validate(self):
                return None

        frames = [textured(seed=3), textured(seed=4)]

        def fake_capture(hwnd, backend, area, **kwargs):
            return frames.pop(0) if frames else textured(seed=5)

        monkeypatch.setattr(page_module, "window_target", lambda hwnd, pid: Target())
        monkeypatch.setattr(page_module, "get_process_name", lambda pid: "Game.exe")
        page.service._capture_fn = fake_capture
        page.start()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                page.poll()
                if len(page.results_tree.get_children()) >= 1 and page.service.stats().processed >= 3:
                    break
                time.sleep(0.01)
            stats = page.service.stats()
            assert stats.state is State.RUNNING and stats.processed >= 3
            assert "英雄" in str(page.results_tree.item(page.results_tree.get_children()[0], "values")[0])
            assert app.banner == "识别中"
            assert str(page.start_button.cget("state")) == "disabled"
            assert str(page.stop_button.cget("state")) == "normal"
            assert str(page.freeze_button.cget("state")) == "normal"
            assert str(page.backend_box.cget("state")) == "disabled", "识别期间不能更换截图后端"
            assert "Game.exe" in json.loads(page.config_path.read_text(encoding="utf-8"))["target"]["process_name"]
        finally:
            page.stop()
        assert page.service.state is State.STOPPED and app.banner == "识别已停止"
        assert str(page.start_button.cget("state")) == "normal"

    def test_annotate_latest_uses_the_newest_frame(self, make_page):
        page, app = make_page()
        add_hero_template(page)
        page.service._last_captured = textured(seed=8)
        page.poll()
        assert str(page.freeze_button.cget("state")) == "normal"
        page.annotate_latest()
        assert page._annotation.image.shape[:2] == (200, 320)

    def test_annotate_latest_without_any_frame_explains(self, make_page):
        page, app = make_page()
        page.annotate_latest()
        assert "还没有可用的画面" in app.banner


class TestWindowLost:
    def test_lost_window_pauses_capture_and_user_can_resume(self, make_page, monkeypatch):
        """真实流程：采样线程发现句柄失效 → 界面列出重新枚举出的候选 → 用户重选 → “继续识别”。"""
        page, app = make_page(capture={"interval_ms": 20})
        add_hero_template(page)
        page.selected = GAME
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
        monkeypatch.setattr(page_module, "window_target", lambda hwnd, pid: Target())
        monkeypatch.setattr(service_module, "list_windows_for_pid", lambda pid: [GAME])
        monkeypatch.setattr(page_module, "list_windows_for_pid", lambda pid: [GAME])

        def fake_capture(hwnd, backend, area, **kwargs):
            captures.append(1)
            return textured(seed=6)

        page.service._capture_fn = fake_capture
        page.start()
        try:
            pump_until(page, lambda: page.service.state is State.WINDOW_LOST and page.selected is None)
            assert window_values(page) == ("Game - Server 1 · 句柄 111 · UnityWndClass · 1296x759",), "下拉框换成重新枚举出的候选窗口"
            assert page.dialogs == ["目标窗口已失效"], "弹窗告诉用户窗口失效了"
            assert "重新选择" in app.banner and app.banner_level == "error"
            assert str(page.start_button.cget("text")) == "继续识别"
            assert str(page.start_button.cget("state")) == "normal"
            paused_at = len(captures)
            time.sleep(0.1)
            assert len(captures) == paused_at, "失效后不再用旧句柄采集"
            choose_window(page, 111)  # 用户在“窗口”下拉框里重新选
            page.start()  # 用户点击“继续识别”
            assert page.service.state is State.RUNNING
            pump_until(page, lambda: len(captures) >= paused_at + 3)
            assert str(page.start_button.cget("text")) == "开始识别"
        finally:
            page.stop()

    def test_lost_window_with_no_candidates_left_stays_paused_until_the_user_chooses(self, make_page, monkeypatch):
        page, app = make_page(capture={"interval_ms": 20})
        add_hero_template(page)
        page.selected = GAME
        created = []

        class Target:
            hwnd, pid = 111, 4242

            def __init__(self) -> None:
                self.validations = 0
                created.append(self)
                self.works_for = 3 if len(created) == 1 else 0  # 第一个窗口采集几帧后失效；之后的窗口一上来就没了

            def validate(self) -> None:
                self.validations += 1
                if self.validations > self.works_for:
                    raise WindowLostError("窗口句柄已失效: hwnd=111")

        monkeypatch.setattr(page_module, "window_target", lambda hwnd, pid: Target())
        monkeypatch.setattr(service_module, "list_windows_for_pid", lambda pid: [])  # 这个进程已经没有别的窗口
        page.service._capture_fn = lambda *args, **kwargs: textured()
        page.start()
        try:
            pump_until(page, lambda: page.service.state is State.WINDOW_LOST and page.selected is None)
            assert window_values(page) == () and "没有可见的顶层窗口" in app.banner
            page.start()  # 没重新选窗口就点“继续识别”
            assert "请先在“窗口”下拉框中选择目标窗口" in app.banner
            assert page.service.state is State.WINDOW_LOST
            page.selected = GAME  # 选了一个窗口，但它在点下去以前就没了
            page.start()
            assert "无法恢复采集" in app.banner and app.banner_level == "error"
            assert page.service.state is State.WINDOW_LOST
        finally:
            page.stop()

    def test_close_stops_the_service(self, make_page):
        page, app = make_page()
        add_hero_template(page)
        assert page.close() == []
        assert page.service.state is State.STOPPED


class TestSettingsDialog:
    def make_dialog(self, make_page) -> tuple[SettingsDialog, list]:
        page, app = make_page()
        applied = []
        dialog = SettingsDialog(page, page.config, on_apply=applied.append)
        dialog.withdraw()
        return dialog, applied

    def test_valid_input_builds_a_new_config(self, make_page):
        dialog, applied = self.make_dialog(make_page)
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
    def test_invalid_input_keeps_the_current_config(self, make_page, field, text, fragment):
        dialog, applied = self.make_dialog(make_page)
        if field == "height":
            dialog.width.insert(0, "640")  # 宽度合法，只让高度出错
        entry = getattr(dialog, field)
        entry.delete(0, "end")
        entry.insert(0, text)
        assert dialog.apply() is False and applied == []
        assert fragment in str(dialog.status.cget("text"))

    def test_empty_size_clears_the_expected_size(self, make_page):
        page, app = make_page(capture={"expected_size": [1280, 720]})
        applied = []
        dialog = SettingsDialog(page, page.config, on_apply=applied.append)
        dialog.withdraw()
        assert dialog.width.get() == "1280"
        dialog.width.delete(0, "end")
        dialog.height.delete(0, "end")
        assert dialog.apply() is True and applied[0].capture.expected_size is None


class TestResultTable:
    def test_columns_fit_long_category_names_and_coordinates(self, make_page):
        import tkinter.font as tkfont

        page, app = make_page()
        font = tkfont.Font(root=page, name="TkDefaultFont", exists=True)
        longest = {
            "category": "取消按钮 [cancel_button]",
            "score": "1.000",
            "bbox": "1919, 1079, 1920x1080",
            "center": "1919, 1079",
            "template": "tpl-4b3b4a",
        }
        for column, text in longest.items():
            width = int(page.results_tree.column(column, "width"))
            assert width >= font.measure(text) + 16, f"{column} 列宽 {width} 放不下 {text!r}"
