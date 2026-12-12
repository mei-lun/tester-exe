"""捕获图像坐标到桌面坐标的映射，以及已知点标定。"""
from __future__ import annotations

import math

import pytest

from input_controller.actions import InputAction
from input_controller.coordinates import AxisFit, CalibrationError, CaptureMapping, CoordinateError, OutOfCaptureError


def test_identity_mapping_adds_the_capture_origin() -> None:
    mapping = CaptureMapping.identity(1280, 720, origin_x=-1920, origin_y=40)  # 副屏在主屏左边，原点为负
    assert mapping.to_desktop(0, 0) == (-1920, 40)
    assert mapping.to_desktop(1279, 719) == (-641, 759)
    assert mapping.to_desktop(100.5, 200.5) == (-1819, 241)  # 四舍五入到最近的像素
    assert mapping.max_residual == 0


def test_calibration_recovers_scale_and_offset() -> None:
    # 截图被放大到 1.5 倍，并且窗口客户区原点在桌面的 (300, 200)
    points = [(0, 0, 300, 200), (400, 0, 900, 200), (0, 300, 300, 650), (400, 300, 900, 650), (200, 150, 600, 425)]
    mapping = CaptureMapping.calibrate((401, 301), points)
    assert mapping.x == AxisFit(1.5, 300.0) and mapping.y == AxisFit(1.5, 200.0)
    assert mapping.max_residual == 0
    assert mapping.to_desktop(100, 50) == (450, 275)


def test_calibration_tolerates_sub_pixel_noise() -> None:
    points = [(0, 0, 10.2, -0.3), (100, 0, 210.1, 0.2), (0, 50, 9.8, 99.6), (100, 50, 209.6, 100.4)]
    mapping = CaptureMapping.calibrate((101, 51), points)
    assert mapping.to_desktop(0, 0) == (10, 0)
    assert mapping.to_desktop(100, 50) == (210, 100)
    assert 0 < mapping.max_residual < 0.5


def test_calibration_rejects_data_that_is_not_a_similarity() -> None:
    # 第二个点的桌面坐标差了 30 像素：截图与桌面不是简单的缩放平移关系
    # 前三个点各自都能被完美拟合，第四个点在 y 轴上偏离了 30 像素
    points = [(0, 0, 0, 0), (100, 0, 200, 0), (0, 100, 0, 200), (50, 50, 100, 130)]
    with pytest.raises(CalibrationError, match="残差"):
        CaptureMapping.calibrate((101, 101), points)
    with pytest.raises(CalibrationError):
        CaptureMapping.calibrate((100, 100), [(0, 0, 0, 0), (50, 0, 100, 0)], max_residual=-1)


def test_calibration_needs_two_distinct_points_per_axis() -> None:
    with pytest.raises(CalibrationError, match="至少需要 2 个"):
        CaptureMapping.calibrate((100, 100), [(0, 0, 0, 0)])
    with pytest.raises(CalibrationError, match="x 轴"):
        CaptureMapping.calibrate((100, 100), [(0, 0, 0, 0), (0, 50, 0, 100)])  # x 全相同
    with pytest.raises(CalibrationError, match="y 轴"):
        CaptureMapping.calibrate((100, 100), [(0, 0, 0, 0), (50, 0, 100, 0)])  # y 全相同


def test_calibration_rejects_unusable_points() -> None:
    inside = (0, 0, 0, 0)
    with pytest.raises(CalibrationError):
        CaptureMapping.calibrate((100, 100), [inside, (100, 0, 200, 0)])  # x=100 不在宽 100 的图像里
    with pytest.raises(CalibrationError):
        CaptureMapping.calibrate((100, 100), [inside, (50, 0, 100)])  # 少一个坐标
    with pytest.raises(CalibrationError):
        CaptureMapping.calibrate((100, 100), [inside, (50, 0, math.nan, 0)])


def test_positions_outside_the_image_are_rejected() -> None:
    mapping = CaptureMapping.identity(100, 50, 10, 20)
    assert mapping.to_desktop(0, 0) == (10, 20)
    assert mapping.to_desktop(99, 49) == (109, 69)
    for bad in ((-1, 0), (100, 0), (0, 50), (50, -0.5), (math.inf, 0), (math.nan, 0)):
        with pytest.raises(OutOfCaptureError):
            mapping.to_desktop(*bad)


def test_bbox_center_is_mapped() -> None:
    mapping = CaptureMapping.identity(1920, 1080, 0, 0)
    assert mapping.bbox_center_to_desktop((100, 200, 60, 40)) == (130, 220)
    assert mapping.bbox_center_to_desktop((100, 200, 61, 41)) == (131, 221)  # 中心落在半个像素上时向上取整
    with pytest.raises(OutOfCaptureError):
        mapping.bbox_center_to_desktop((1900, 0, 60, 40))  # 中心落在图像之外
    with pytest.raises(OutOfCaptureError):
        mapping.bbox_center_to_desktop((0, 0, 0, 10))


def test_invalid_sizes_are_rejected() -> None:
    for size in ((0, 10), (10, 0), (-1, 10), (100.0, 10), ("100", 10)):
        with pytest.raises(CoordinateError):
            CaptureMapping.identity(*size)  # type: ignore[arg-type]


def test_mapping_feeds_the_action_queue() -> None:
    """识别结果 → 桌面坐标 → InputAction 的完整衔接（测试桩，不依赖界面）。"""
    mapping = CaptureMapping.calibrate((401, 301), [(0, 0, 300, 200), (400, 0, 900, 200), (0, 300, 300, 650)])
    detection = (120, 60, 40, 30)  # 识别模块输出的 bbox，相对捕获图像
    x, y = mapping.bbox_center_to_desktop(detection)
    assert (x, y) == (510, 313)
    action = InputAction("a1", "click", target_category="login_button", screen_x=x, screen_y=y)
    assert (action.screen_x, action.screen_y) == (510, 313)
    assert issubclass(CoordinateError, ValueError)  # 坐标错误属于参数错误
