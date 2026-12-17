"""Canvas 坐标映射：缩放后的标注框必须裁出正确的原图区域。"""
from __future__ import annotations

import numpy as np
import pytest

from screenshot_recognition.canvas_view import (
    MAX_FIT_SCALE,
    ViewLayout,
    compute_layout,
    crop_bbox,
    format_scale,
    selection_bbox,
)


def coordinate_image(width: int, height: int) -> np.ndarray:
    """每个像素的 B 值编码为 (x % 256)，G 值编码为 (y % 256)，可反查坐标。"""
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:, :, 0] = (np.arange(width) % 256)[None, :]
    image[:, :, 1] = (np.arange(height) % 256)[:, None]
    image[:, :, 2] = 7
    return image


class TestComputeLayout:
    def test_fit_scales_down_and_centers(self):
        layout = compute_layout((1000, 600), (800, 500), None)
        assert layout.scale == pytest.approx(0.8)
        assert layout.display_size == (800, 480)
        assert layout.offset == (0, 10)

    def test_fit_small_image_is_capped_at_eight_times(self):
        layout = compute_layout((20, 10), (800, 500), None)
        assert layout.scale == MAX_FIT_SCALE
        assert layout.display_size == (160, 80)
        assert layout.offset == (320, 210)

    def test_fixed_zoom_starts_at_origin(self):
        layout = compute_layout((100, 60), (800, 500), 3.0)
        assert (layout.scale, layout.offset, layout.display_size) == (3.0, (0, 0), (300, 180))

    def test_round_trip_mapping(self):
        layout = compute_layout((641, 479), (900, 600), None)  # 非整数缩放
        for x, y in ((0, 0), (640, 478), (317, 201), (1, 1)):
            cx, cy = layout.image_to_canvas(x, y)
            assert layout.canvas_to_image(cx, cy) == (x, y)


class TestSelection:
    @pytest.mark.parametrize("zoom", [1.0, 2.0, 3.0, 4.0])
    def test_crop_matches_the_visible_rectangle_at_integer_zoom(self, zoom):
        image = coordinate_image(200, 120)
        layout = compute_layout((200, 120), (800, 600), zoom)
        start = layout.image_to_canvas(10, 20)
        end = layout.image_to_canvas(50, 48)
        bbox = selection_bbox(start, end, layout, (200, 120))
        assert bbox == (10, 20, 40, 28)
        assert np.array_equal(crop_bbox(image, bbox), image[20:48, 10:50])

    def test_reversed_drag_gives_same_box(self):
        layout = compute_layout((200, 120), (800, 600), 4.0)
        forward = selection_bbox(layout.image_to_canvas(10, 20), layout.image_to_canvas(50, 48), layout, (200, 120))
        backward = selection_bbox(layout.image_to_canvas(50, 48), layout.image_to_canvas(10, 20), layout, (200, 120))
        assert forward == backward == (10, 20, 40, 28)

    def test_fractional_scale_rounds_to_nearest_pixel(self):
        image = coordinate_image(1000, 600)
        layout = compute_layout((1000, 600), (800, 500), None)  # scale 0.8, offset (0, 10)
        bbox = selection_bbox(layout.image_to_canvas(123, 45), layout.image_to_canvas(457, 321), layout, (1000, 600))
        assert bbox == (123, 45, 334, 276)
        assert np.array_equal(crop_bbox(image, bbox), image[45:321, 123:457])

    def test_dragging_outside_the_image_clamps_to_edges(self):
        layout = compute_layout((100, 60), (800, 600), 2.0)
        bbox = selection_bbox((-500.4, -900.7), (10**6, 10**6), layout, (100, 60))
        assert bbox == (0, 0, 100, 60)

    def test_single_pixel_and_empty_selection(self):
        layout = compute_layout((100, 60), (800, 600), 1.0)
        size = (100, 60)
        assert selection_bbox(layout.image_to_canvas(30, 20), layout.image_to_canvas(30, 20), layout, size) is None
        assert selection_bbox(layout.image_to_canvas(30, 20), layout.image_to_canvas(31, 21), layout, size) == (30, 20, 1, 1)

    def test_last_pixel_row_and_column_can_be_selected(self):
        layout = compute_layout((100, 60), (800, 600), 4.0)
        bbox = selection_bbox(layout.image_to_canvas(99, 59), layout.image_to_canvas(100, 60), layout, (100, 60))
        assert bbox == (99, 59, 1, 1)

    def test_selection_survives_zoom_change(self):
        image = coordinate_image(300, 200)
        expected = image[71:150, 40:190]
        for zoom in (None, 1.0, 2.0, 4.0):
            layout = compute_layout((300, 200), (640, 480), zoom)
            bbox = selection_bbox(layout.image_to_canvas(40, 71), layout.image_to_canvas(190, 150), layout, (300, 200))
            assert bbox == (40, 71, 150, 79)
            assert np.array_equal(crop_bbox(image, bbox), expected)

    def test_rubber_band_corners_map_back_to_the_same_pixels(self):
        layout = compute_layout((333, 211), (700, 500), 3.0)
        bbox = (17, 23, 90, 61)
        x1, y1 = layout.image_to_canvas(bbox[0], bbox[1])
        x2, y2 = layout.image_to_canvas(bbox[0] + bbox[2], bbox[1] + bbox[3])
        assert (layout.canvas_to_image(x1, y1), layout.canvas_to_image(x2, y2)) == ((17, 23), (107, 84))

    def test_canvas_coordinates_beyond_image_are_not_clipped_by_layout(self):
        layout = ViewLayout(scale=2.0, offset=(10, 20), display_size=(100, 100))
        assert layout.canvas_to_image(10, 20) == (0, 0)
        assert layout.canvas_to_image(0, 0) == (-5, -10)


def test_format_scale():
    assert format_scale(1.0) == "1x"
    assert format_scale(4.0) == "4x"
    assert format_scale(0.8) == "0.80x"
