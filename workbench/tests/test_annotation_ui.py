"""标注界面与模板管理：需要 Tk 和桌面会话，窗口在测试中不显示。

这一组测试用“按矩形选区”的方式（只拖框，不分离对象）；点一下选中整个对象的方式见
test_annotation_object_selection.py。
"""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import ttk

import numpy as np
import pytest

import win32util
from screenshot_recognition import annotation_ui
from screenshot_recognition.annotation_ui import AnnotationWindow, TemplateManagerWindow
from screenshot_recognition.canvas_view import FrameCanvas
from screenshot_recognition.template_store import TemplateStore

pytestmark = pytest.mark.gui

SIZE = (200, 120)


def scene() -> np.ndarray:
    """带纹理的画面；左上角 30x20 区域是纯色，用来触发低纹理提示。"""
    rng = np.random.default_rng(3)
    image = rng.integers(0, 255, (SIZE[1], SIZE[0], 3), dtype=np.uint8)
    image[5:25, 5:35] = (90, 90, 90)
    return image


@pytest.fixture(scope="module")
def root():
    win32util.enable_dpi_awareness()
    application = tk.Tk()
    application.withdraw()
    yield application
    application.destroy()


@pytest.fixture
def open_window(root):
    created = []

    def open_window(factory):
        window = factory()
        window.withdraw()
        created.append(window)
        return window

    yield open_window
    for window in created:
        if window.winfo_exists():
            window.destroy()


def drag(window: AnnotationWindow, x1: int, y1: int, x2: int, y2: int) -> None:
    """按原图坐标拖框：起止点换算成 Canvas 坐标后交给鼠标处理函数。"""
    layout = window.canvas.layout
    start = layout.image_to_canvas(x1, y1)
    end = layout.image_to_canvas(x2, y2)
    window._on_press(*start)
    window._on_drag(*end)
    window._on_release(*end)


def _descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from _descendants(child)


def open_annotation(open_window, store, image=None, rectangle=True, **kwargs):
    """rectangle=True 时勾选“按矩形选区”：这一组测试验证的是不分离对象的拖框方式。
    点一下选中整个对象的方式在 test_annotation_object_selection.py 里。"""
    window = open_window(lambda: AnnotationWindow(tk._default_root, scene() if image is None else image, store, **kwargs))
    window.set_zoom(4.0)  # 固定缩放：布局不依赖尚未显示的画布尺寸
    window.keep_rectangle.set(rectangle)
    return window


class TestAnnotationWindow:
    def test_drag_selects_exact_original_pixels(self, open_window, tmp_path):
        window = open_annotation(open_window, TemplateStore(tmp_path / "t"))
        image = window.image
        drag(window, 10, 20, 50, 48)
        assert window.bbox == (10, 20, 40, 28)
        assert np.array_equal(window.current_crop(), image[20:48, 10:50])
        assert "x=10, y=20" in window.info_label.cget("text") and "40x28" in window.info_label.cget("text")
        assert window.canvas.layout.display_size == (SIZE[0] * 4, SIZE[1] * 4)

    def test_tiny_drag_is_not_a_selection(self, open_window, tmp_path):
        window = open_annotation(open_window, TemplateStore(tmp_path / "t"))
        drag(window, 10, 10, 10, 10)
        assert window.bbox is None and window.current_crop() is None

    def test_escape_clears_selection(self, open_window, tmp_path):
        window = open_annotation(open_window, TemplateStore(tmp_path / "t"))
        drag(window, 0, 0, 30, 30)
        assert window.bbox == (0, 0, 30, 30)
        window.clear_selection()
        assert window.bbox is None

    def test_low_texture_region_shows_a_warning(self, open_window, tmp_path):
        window = open_annotation(open_window, TemplateStore(tmp_path / "t"))
        drag(window, 8, 8, 30, 22)  # 纯色区域
        assert "近似纯色" in window.warning_label.cget("text")
        drag(window, 60, 50, 150, 110)  # 纹理区域
        assert window.warning_label.cget("text") == ""

    def test_selection_survives_zoom_change(self, open_window, tmp_path):
        window = open_annotation(open_window, TemplateStore(tmp_path / "t"))
        drag(window, 10, 20, 50, 48)
        for zoom in (1.0, None, 2.0):
            window.set_zoom(zoom)
            assert window.bbox == (10, 20, 40, 28)
        assert "显示 2x" in window.scale_label.cget("text")

    def test_save_requires_selection_and_category(self, open_window, tmp_path):
        store = TemplateStore(tmp_path / "t")
        window = open_annotation(open_window, store)
        assert window.save_template() is None and "点一下" in window.status
        store.create_category("敌人", category_id="enemy")
        window._refresh_categories(select_id="enemy")
        assert window.save_template() is None and "点一下" in window.status
        drag(window, 10, 20, 50, 48)
        assert window.save_template() is not None

    def test_save_needs_a_category(self, open_window, tmp_path):
        window = open_annotation(open_window, TemplateStore(tmp_path / "t"))
        drag(window, 10, 20, 50, 48)
        assert str(window.save_button.cget("state")) == "disabled"
        assert window.save_template() is None and "类别" in window.status

    def test_create_category_from_the_form(self, open_window, tmp_path):
        changes = []
        store = TemplateStore(tmp_path / "t")
        window = open_annotation(open_window, store, on_change=lambda: changes.append(1))
        window.creator.name_entry.insert(0, "确认按钮")
        window.creator.id_entry.insert(0, "confirm_button")
        category = window.creator.create()
        assert category is not None and category.id == "confirm_button"
        assert window.selected_category().id == "confirm_button"
        assert window.creator.name_entry.get() == "" and window.creator.id_entry.get() == ""
        assert changes == [1]

    def test_invalid_category_id_shows_error(self, open_window, tmp_path):
        window = open_annotation(open_window, TemplateStore(tmp_path / "t"))
        window.creator.name_entry.insert(0, "x")
        window.creator.id_entry.insert(0, "../escape")
        assert window.creator.create() is None
        assert "不合法" in window.status
        assert window.store.list_categories() == []

    def test_save_writes_template_and_clears_selection(self, open_window, tmp_path):
        changes = []
        store = TemplateStore(tmp_path / "t")
        store.create_category("敌人", category_id="enemy")
        window = open_annotation(open_window, store, on_change=lambda: changes.append(1))
        drag(window, 10, 20, 50, 48)
        window.note_entry.insert(0, "站立姿态")
        template_id = window.save_template()
        assert template_id is not None and template_id in window.status
        records = store.list_templates()
        assert len(records) == 1 and records[0].template_id == template_id
        assert records[0].bbox == (10, 20, 40, 28) and records[0].note == "站立姿态"
        assert records[0].source_size == SIZE
        assert np.array_equal(store.load_image(records[0]), window.image[20:48, 10:50])
        assert changes == [1]
        assert window.bbox is None and str(window.save_button.cget("state")) == "disabled"

    def test_same_category_collects_several_poses(self, open_window, tmp_path):
        store = TemplateStore(tmp_path / "t")
        store.create_category("敌人", category_id="enemy")
        window = open_annotation(open_window, store)
        drag(window, 10, 20, 50, 48)
        first = window.save_template()
        drag(window, 90, 40, 140, 80)
        second = window.save_template()
        assert first != second
        library = store.load(default_threshold=0.86)
        assert [t.template_id for t in library.templates] == [first, second]
        assert {t.category_id for t in library.templates} == {"enemy"}

    def test_source_screenshot_saved_only_when_enabled(self, open_window, tmp_path):
        for save_source in (False, True):
            store = TemplateStore(tmp_path / f"t{save_source}")
            store.create_category("敌人", category_id="enemy")
            window = open_annotation(open_window, store, save_source=save_source)
            drag(window, 10, 20, 50, 48)
            assert window.save_template() is not None, window.status
            records = store.list_templates()
            assert len(records) == 1, window.status
            record = records[0]
            assert (record.source_image_file is not None) is save_source
            assert ((store.category_dir("enemy") / f"{record.template_id}.source.png").exists()) is save_source


class TestTemplateManagerWindow:
    def populated_store(self, tmp_path) -> TemplateStore:
        store = TemplateStore(tmp_path / "t")
        store.create_category("敌人", category_id="enemy")
        store.create_category("英雄", category_id="hero", threshold=0.9)
        for x in (0, 40, 80):
            store.add_template(scene()[10:40, x : x + 30], "enemy", source_size=SIZE, bbox=(x, 10, 30, 30))
        store.add_template(scene()[60:100, 20:70], "hero", source_size=SIZE, bbox=(20, 60, 50, 40))
        return store

    def test_lists_categories_with_their_templates(self, open_window, tmp_path):
        store = self.populated_store(tmp_path)
        window = open_window(lambda: TemplateManagerWindow(tk._default_root, store))
        frames = [c for c in window.content.winfo_children() if isinstance(c, ttk.LabelFrame)]
        assert [f.cget("text") for f in frames] == ["敌人    [enemy]", "英雄    [hero]"]
        assert len(window._photos) == 4, "每个模板一张缩略图"
        captions = [
            str(widget.cget("text"))
            for widget in _descendants(window.content)
            if isinstance(widget, ttk.Label)
        ]
        assert sum("30x30" in text for text in captions) == 3
        assert sum("50x40" in text for text in captions) == 1

    def test_empty_library_shows_a_hint(self, open_window, tmp_path):
        window = open_window(lambda: TemplateManagerWindow(tk._default_root, TemplateStore(tmp_path / "t")))
        labels = [str(w.cget("text")) for w in window.content.winfo_children()]
        assert any("还没有类别" in t for t in labels)

    def test_delete_template_requires_confirmation(self, open_window, tmp_path, monkeypatch):
        changes = []
        store = self.populated_store(tmp_path)
        window = open_window(lambda: TemplateManagerWindow(tk._default_root, store, on_change=lambda: changes.append(1)))
        record = store.list_templates("hero")[0]
        monkeypatch.setattr(annotation_ui.messagebox, "askyesno", lambda *a, **k: False)
        assert window.delete_template(record) is False
        assert len(store.list_templates()) == 4 and changes == []
        monkeypatch.setattr(annotation_ui.messagebox, "askyesno", lambda *a, **k: True)
        assert window.delete_template(record) is True
        assert [r.category_id for r in store.list_templates()] == ["enemy"] * 3
        assert changes == [1] and "已删除模板" in window.status

    def test_delete_category_requires_confirmation(self, open_window, tmp_path, monkeypatch):
        store = self.populated_store(tmp_path)
        window = open_window(lambda: TemplateManagerWindow(tk._default_root, store))
        category = store.list_categories()[0]
        monkeypatch.setattr(annotation_ui.messagebox, "askyesno", lambda *a, **k: False)
        assert window.delete_category(category) is False
        assert len(store.list_templates()) == 4
        monkeypatch.setattr(annotation_ui.messagebox, "askyesno", lambda *a, **k: True)
        assert window.delete_category(category) is True
        assert [c.id for c in store.list_categories()] == ["hero"]
        assert not store.category_dir("enemy").exists()

    def test_new_category_from_manager(self, open_window, tmp_path):
        changes = []
        store = TemplateStore(tmp_path / "t")
        window = open_window(lambda: TemplateManagerWindow(tk._default_root, store, on_change=lambda: changes.append(1)))
        window.creator.name_entry.insert(0, "道具")
        assert window.creator.create() is not None
        assert [c.name for c in store.list_categories()] == ["道具"]
        assert changes == [1]
        frames = [c for c in window.content.winfo_children() if isinstance(c, ttk.LabelFrame)]
        assert len(frames) == 1

    def test_disabled_category_is_marked_in_annotation_list(self, open_window, tmp_path):
        store = self.populated_store(tmp_path)
        window = open_annotation(open_window, store)
        store.set_category_enabled("hero", False)
        window._refresh_categories()
        values = [str(v) for v in window.category_box.cget("values")]
        assert any("英雄 [hero]（已停用）" == v for v in values)
        assert any(v == "敌人 [enemy]" for v in values)


class TestFrameCanvasScrollbars:
    """滚动条只在图像超出可视区域的方向上出现；“适应窗口”下不显示。"""

    @pytest.fixture
    def shown(self, root):
        # 这个用例需要真实的布局结果，所以窗口必须显示出来（其余界面测试的窗口都是隐藏的）。
        # 显示出来的窗口不打扰正在用这台电脑的人：装着“不激活”的钩子（Tk 第一次显示顶层窗口时会去抢前台），
        # 窗口几乎完全透明，并且点击穿透。
        with win32util.no_activation():
            window = tk.Toplevel(root)
            window.geometry("600x400+40+40")
            window.attributes("-alpha", 1 / 255)
            frame = FrameCanvas(window)
            frame.pack(fill="both", expand=True)
            frame.set_image(np.zeros((540, 960, 3), dtype=np.uint8))
            window.update()
            win32util.make_click_through(win32util.root_window(window.winfo_id()))
            yield window, frame
            if window.winfo_exists():
                window.destroy()

    @staticmethod
    def settle(window, frame, width, height):
        """处理完布局事件，直到组件达到指定尺寸。"""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            window.update()
            if frame.full_size() == (width, height):
                return
            time.sleep(0.01)
        raise AssertionError(f"画布没有变成 {width}x{height}，实际 {frame.full_size()}")

    def test_fit_mode_hides_scrollbars_and_gives_the_whole_area_to_the_image(self, shown):
        window, frame = shown
        self.settle(window, frame, 600, 400)
        assert frame.scrollbars_shown == (False, False)
        assert frame.view_size() == (600, 400)
        assert frame.canvas.xview() == (0.0, 1.0) and frame.canvas.yview() == (0.0, 1.0)
        display = frame.layout.display_size
        assert display[0] <= 600 and display[1] <= 400 and max(display) > 0

    def test_fixed_zoom_shows_scrollbars_only_while_the_image_overflows(self, shown):
        window, frame = shown
        self.settle(window, frame, 600, 400)
        frame.set_zoom(1.0)  # 960x540 的图超过 600x400 的可视区域
        self.settle(window, frame, 600, 400)
        assert frame.scrollbars_shown == (True, True)
        view_width, view_height = frame.view_size()
        assert 0 < view_width < 600 and 0 < view_height < 400
        assert frame.canvas.xview() == (0.0, view_width / 960)

        window.geometry("1000x600+40+40")  # 放大窗口后图像放得下，滚动条应收起
        self.settle(window, frame, 1000, 600)
        assert frame.scrollbars_shown == (False, False)
        assert frame.view_size() == (1000, 600)
        assert frame.canvas.xview() == (0.0, 1.0) and frame.canvas.yview() == (0.0, 1.0)

        window.geometry("600x400+40+40")  # 缩小后又超出
        self.settle(window, frame, 600, 400)
        assert frame.scrollbars_shown == (True, True)

        frame.set_zoom(None)  # 回到适应窗口
        self.settle(window, frame, 600, 400)
        assert frame.scrollbars_shown == (False, False)
        assert frame.view_size() == (600, 400)

    def test_resizing_keeps_the_scaled_image_when_display_size_does_not_change(self, shown):
        window, frame = shown
        self.settle(window, frame, 600, 400)
        frame.set_zoom(1.0)
        self.settle(window, frame, 600, 400)
        photo = frame._photo
        window.geometry("620x400+40+40")
        self.settle(window, frame, 620, 400)
        assert frame._photo is photo, "固定倍数下显示尺寸不变，不应重新缩放图像"
        frame.set_image(np.full((540, 960, 3), 90, dtype=np.uint8))
        assert frame._photo is not photo, "换了一帧图像必须重新生成"
