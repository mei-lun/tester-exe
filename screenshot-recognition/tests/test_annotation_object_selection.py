"""标注界面：点一下选中整个对象、补上/去掉、选内/选外一层、按框自动贴合，以及只把对象像素存进模板。

需要 Tk 和桌面会话，窗口在测试中不显示。
"""
from __future__ import annotations

import tkinter as tk
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from synthetic_scene import make_sprite

from screenshot_recognition import annotation_ui
from screenshot_recognition.annotation_ui import AnnotationWindow, TemplateManagerWindow
from screenshot_recognition.canvas_view import FrameCanvas
from screenshot_recognition.template_store import TemplateStore
from test_annotation_ui import SIZE, _descendants, open_window, root  # noqa: F401  (夹具)

SHIFT = annotation_ui.SHIFT_MASK

ENEMY = (20, 20)  # 敌人（44x44）在画面里的左上角
HERO = (110, 44)


def object_scene() -> np.ndarray:
    """纯色背景上放着两个对象；两个对象之间没有别的东西。"""
    image = np.full((SIZE[1], SIZE[0], 3), (200, 215, 235), np.uint8)
    for name, (x, y) in (("enemy", ENEMY), ("hero", HERO)):
        sprite = make_sprite(name)
        occupied = sprite.mask > 0
        image[y : y + sprite.height, x : x + sprite.width][occupied] = sprite.image[occupied]
    return image


def click(window: AnnotationWindow, x: int, y: int, state: int = 0) -> None:
    """按原图坐标点一下（可以带修饰键）。"""
    point = window.canvas.layout.image_to_canvas(x, y)
    window._on_press(*point, state)
    window._on_release(*point, state)


def drag(window: AnnotationWindow, x1: int, y1: int, x2: int, y2: int) -> None:
    """按原图坐标拖一个框。"""
    layout = window.canvas.layout
    start, end = layout.image_to_canvas(x1, y1), layout.image_to_canvas(x2, y2)
    window._on_press(*start)
    window._on_drag(*end)
    window._on_release(*end)


def open_object_annotation(open_window, store, image=None) -> AnnotationWindow:
    window = open_window(
        lambda: AnnotationWindow(tk._default_root, object_scene() if image is None else image, store)
    )
    window.set_zoom(4.0)
    assert not window.keep_rectangle.get()
    return window


def centre(position: tuple[int, int]) -> tuple[int, int]:
    return position[0] + 22, position[1] + 22


class TestClickToSelectObject:
    def test_one_click_selects_the_whole_object_and_nothing_else(self, open_window, tmp_path):
        window = open_object_annotation(open_window, TemplateStore(tmp_path / "t"))
        click(window, *centre(ENEMY))
        assert window.bbox == (ENEMY[0], ENEMY[1], 44, 44)
        assert window.selection is not None and not window.rectangular
        mask = window.current_mask()
        assert mask.shape == (44, 44) and 0 < int(mask.sum()) < 44 * 44  # 四个角的背景不在对象里
        assert "对象" in window.info_label.cget("text") and str(mask.sum()) in window.info_label.cget("text")
        assert np.array_equal(window.current_crop(), window.image[20:64, 20:64])
        assert "Shift" in window.status

    def test_the_display_dims_everything_that_is_not_the_object(self, open_window, tmp_path):
        window = open_object_annotation(open_window, TemplateStore(tmp_path / "t"))
        click(window, *centre(ENEMY))  # 敌人是圆的：外接框的四角是背景
        shown = window.canvas._image  # 画布实际显示的画面
        assert shown is not window.image
        cx, cy = centre(ENEMY)
        mask = window.current_mask()
        assert mask[cy - ENEMY[1], cx - ENEMY[0]] and not mask[0, 0]
        # 对象里的像素原样显示；画面上别的地方（包括对象外接框里不属于对象的背景）被压暗
        assert tuple(shown[cy, cx]) == tuple(window.image[cy, cx])
        x0, y0 = ENEMY
        outside = ~mask
        original = window.image[y0 : y0 + 44, x0 : x0 + 44].astype(int)
        display = shown[y0 : y0 + 44, x0 : x0 + 44].astype(int)
        dimmed = (display.max(axis=2) <= original.max(axis=2) * 0.5 + 1)[outside]
        assert dimmed.mean() > 0.5  # 其余是描在对象外侧的那一圈亮色轮廓
        assert shown[5, 5].astype(int).max() <= window.image[5, 5].astype(int).max() * 0.5 + 1
        # 清除选区后恢复原图
        window.clear_selection()
        assert np.array_equal(window.canvas._image, window.image)

    def test_clicking_empty_background_is_refused(self, open_window, tmp_path):
        window = open_object_annotation(open_window, TemplateStore(tmp_path / "t"))
        click(window, 190, 110)
        assert window.selection is None and window.bbox is None
        assert "背景" in window.status

    def test_only_object_pixels_are_saved(self, open_window, tmp_path):
        store = TemplateStore(tmp_path / "t")
        store.create_category("敌人", category_id="enemy")
        window = open_object_annotation(open_window, store)
        click(window, *centre(ENEMY))
        selected = window.selection.area
        template_id = window.save_template()
        assert template_id is not None and "仅对象" in window.status
        record = store.list_templates()[0]
        assert record.masked is True and record.bbox == (20, 20, 44, 44)
        saved_image, saved_mask = store.load_masked_image(record)
        assert int(saved_mask.sum()) == selected
        truth = make_sprite("enemy").mask > 0
        overlap = int((saved_mask & truth).sum())
        assert overlap / int((saved_mask | truth).sum()) >= 0.95  # 和精灵真正占的像素基本一致
        library = store.load(default_threshold=0.86)
        assert library.ok and library.templates[0].mask is not None
        assert library.templates[0].mask.shape == (44, 44) and 0 < int(library.templates[0].mask.sum()) < 44 * 44
        # 选区已经清掉
        assert window.selection is None

    def test_rectangle_mode_saves_the_whole_box_with_its_background(self, open_window, tmp_path):
        store = TemplateStore(tmp_path / "t")
        store.create_category("敌人", category_id="enemy")
        window = open_object_annotation(open_window, store)
        window.keep_rectangle.set(True)
        click(window, *centre(ENEMY))  # 按矩形选区时点击无效
        assert window.selection is None
        drag(window, 10, 10, 80, 80)
        assert window.bbox == (10, 10, 70, 70) and window.rectangular and window.current_mask() is None
        assert window.save_template() is not None and "含背景" in window.status
        assert store.list_templates()[0].masked is False


class TestCorrectingASelection:
    def test_shift_click_adds_and_a_click_inside_removes(self, open_window, tmp_path):
        window = open_object_annotation(open_window, TemplateStore(tmp_path / "t"))
        click(window, *centre(HERO))
        whole = window.selection.area
        for _ in range(6):  # 一路选到最里面：只剩中间的小方块
            window.step_level(-1)
        inner_area = window.selection.area
        x, y = centre(HERO)
        assert inner_area < whole / 4
        assert window.selection.contains((x, y))
        click(window, HERO[0] + 2, HERO[1] + 22, SHIFT)  # 按住 Shift 点在选区外面（英雄的边框上）：补上
        assert "补上" in window.status and window.selection.area > inner_area
        grown = window.selection.area
        click(window, x, y)  # 在选区里点一下：去掉点到的部分
        assert "去掉" in window.status and window.selection.area < grown
        assert not window.selection.contains((x, y))

    def test_inner_and_outer_layer_buttons(self, open_window, tmp_path):
        window = open_object_annotation(open_window, TemplateStore(tmp_path / "t"))
        window.step_level(-1)
        assert "先在对象上点一下" in window.status
        click(window, *centre(HERO))
        whole = window.selection.area
        window.step_level(-1)
        assert "已选内一层" in window.status and window.selection.area < whole
        for _ in range(8):  # 不能一路缩到没有
            window.step_level(-1)
        assert window.selection is not None and "最内面" in window.status
        for _ in range(8):
            window.step_level(1)
        assert window.selection is not None and window.selection.area >= whole
        assert "最外面" in window.status or "已选外一层" in window.status

    def test_a_loose_drag_fits_itself_to_the_object(self, open_window, tmp_path):
        window = open_object_annotation(open_window, TemplateStore(tmp_path / "t"))
        drag(window, ENEMY[0] - 12, ENEMY[1] - 12, ENEMY[0] + 56, ENEMY[1] + 56)
        assert window.bbox == (ENEMY[0], ENEMY[1], 44, 44)
        assert window.current_mask() is not None and "自动贴合" in window.status

    def test_escape_clears_the_selection(self, open_window, tmp_path):
        window = open_object_annotation(open_window, TemplateStore(tmp_path / "t"))
        click(window, *centre(ENEMY))
        window.clear_selection()
        assert window.selection is None and window.current_mask() is None
        assert str(window.save_button.cget("state")) == "disabled"


class TestTransparencyPreviews:
    def test_checkerboard_replaces_pixels_that_are_not_part_of_the_object(self):
        image = np.zeros((5, 13, 3), np.uint8)
        assert annotation_ui.on_checkerboard(image, None) is image
        mask = np.zeros((5, 13), bool)
        mask[1:3, 2:5] = True
        shown = annotation_ui.on_checkerboard(image, mask)
        assert np.array_equal(shown[mask], image[mask])
        checker = {tuple(annotation_ui.CHECKER_DARK.tolist()), tuple(annotation_ui.CHECKER_LIGHT.tolist())}
        assert tuple(shown[0, 0].tolist()) in checker and tuple(shown[4, 12].tolist()) in checker
        assert shown[0, 0].tolist() != shown[0, annotation_ui.CHECKER_SIZE].tolist()  # 相邻两格颜色不同

    def test_manager_marks_templates_that_only_contain_the_object(self, open_window, tmp_path):
        store = TemplateStore(tmp_path / "t")
        store.create_category("敌人", category_id="enemy")
        image = object_scene()
        x, y = ENEMY
        mask = make_sprite("enemy").mask > 0
        store.add_template(image[y : y + 44, x : x + 44], "enemy", source_size=SIZE, bbox=(x, y, 44, 44), mask=mask)
        store.add_template(image[10:40, 100:130], "enemy", source_size=SIZE, bbox=(100, 10, 30, 30))
        window = open_window(lambda: TemplateManagerWindow(tk._default_root, store))
        captions = [
            str(widget.cget("text")) for widget in _descendants(window.content) if isinstance(widget, annotation_ui.ttk.Label)
        ]
        assert sum("仅对象" in text for text in captions) == 1
        assert len(window._photos) == 2
        tile = next(child for child in _descendants(window.content) if isinstance(child, tk.Frame))
        masked = [record for record in store.list_templates() if record.masked]
        plain = [record for record in store.list_templates() if not record.masked]
        assert len(masked) == 1 and len(plain) == 1
        window._select(tile, masked[0])
        assert "仅对象像素" in window.status
        window._select(tile, plain[0])
        assert "含背景" in window.status


def test_canvas_forwards_modifier_keys_to_selection_callbacks(open_window):
    """画布把修饰键状态传给选区回调：标注界面靠它区分“补上”和“重新选”。"""
    seen = []
    holder = open_window(lambda: tk.Toplevel(tk._default_root))
    canvas = FrameCanvas(holder, on_select_start=lambda x, y, state: seen.append((x, y, state)))
    canvas.set_image(np.zeros((10, 10, 3), np.uint8))
    event = SimpleNamespace(x=3, y=5, state=SHIFT)
    canvas._forward(lambda x, y, state: seen.append((x, y, state)), event)
    assert seen == [(3.0, 5.0, SHIFT)]
