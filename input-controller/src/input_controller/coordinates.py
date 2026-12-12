"""捕获图像坐标到桌面坐标的映射。

识别模块输出的是相对捕获图像的 bbox；点击之前要换算成 Windows 虚拟桌面的物理像素坐标。
映射参数不能靠 GetWindowRect 的差值推算——截图后端的像素尺寸不一定与窗口逻辑坐标一比一——
而是用已知点标定：在截图里选几个位置已知的点，拟合每个坐标轴的缩放和偏移，并检查残差。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

# 标定允许的最大残差（像素）。已知点应当是精确位置，残差超过 1 像素说明截图不是简单缩放，
# 例如带了未记录的边框或裁剪，这种映射不能用来点击。
DEFAULT_MAX_RESIDUAL = 1.0


class CoordinateError(ValueError):
    """坐标映射错误基类。"""


class CalibrationError(CoordinateError):
    """已知点不足以确定映射，或者拟合残差超过容差。"""


class OutOfCaptureError(CoordinateError):
    """给定的位置落在捕获图像之外。"""


@dataclass(frozen=True)
class AxisFit:
    """一个坐标轴上的线性映射：桌面坐标 = offset + scale × 图像坐标。"""

    scale: float
    offset: float

    def apply(self, value: float) -> int:
        # 四舍五入：0.5 总是向上，不用 Python round 的“五成双”。
        return math.floor(self.offset + self.scale * value + 0.5)


@dataclass(frozen=True)
class CaptureMapping:
    """一张捕获图像到桌面坐标的映射。标定之后不可变；窗口移动或缩放后需要重新获取。"""

    width: int
    height: int
    x: AxisFit
    y: AxisFit
    max_residual: float  # 标定点上的最大残差，恒等映射时为 0

    @classmethod
    def identity(cls, width: int, height: int, origin_x: int = 0, origin_y: int = 0) -> "CaptureMapping":
        """一一对应的映射：图像像素就是桌面物理像素，原点在桌面的 (origin_x, origin_y)。

        适用于截图后端保证输出物理像素、并且能给出捕获区域在虚拟桌面上的原点的情况。
        """
        _check_size(width, height)
        return cls(width, height, AxisFit(1.0, float(origin_x)), AxisFit(1.0, float(origin_y)), 0.0)

    @classmethod
    def calibrate(
        cls,
        image_size: tuple[int, int],
        known_points: Sequence[tuple[float, float, int, int]],
        *,
        max_residual: float = DEFAULT_MAX_RESIDUAL,
    ) -> "CaptureMapping":
        """用已知点标定映射。

        known_points 每项是 (图像 x, 图像 y, 桌面 x, 桌面 y)：截图中一个位置已知的点，
        以及它在虚拟桌面上的物理像素坐标。至少需要两个点，且它们在每个坐标轴上都不重合。
        拟合是每轴的最小二乘直线；任何一点上的残差超过 max_residual 时抛 CalibrationError。
        """
        _check_size(*image_size)
        if max_residual < 0:
            raise CalibrationError("max_residual 不能为负数")
        if len(known_points) < 2:
            raise CalibrationError(f"标定至少需要 2 个已知点，实际只有 {len(known_points)} 个")
        for point in known_points:
            if len(point) != 4:
                raise CalibrationError("每个已知点必须是 (图像 x, 图像 y, 桌面 x, 桌面 y)")
            local_x, local_y = point[0], point[1]
            if not (math.isfinite(local_x) and math.isfinite(local_y)):
                raise CalibrationError(f"已知点的图像坐标不是有限数：{point!r}")
            if not (0 <= local_x < image_size[0] and 0 <= local_y < image_size[1]):
                raise CalibrationError(f"已知点落在捕获图像之外：{point!r}")
            if not all(math.isfinite(value) for value in point):
                raise CalibrationError(f"已知点的桌面坐标不是有限数：{point!r}")

        fit_x, residual_x = _fit_axis([(point[0], point[2]) for point in known_points], "x")
        fit_y, residual_y = _fit_axis([(point[1], point[3]) for point in known_points], "y")
        residual = max(residual_x, residual_y)
        if residual > max_residual:
            raise CalibrationError(
                f"标定残差 {residual:.2f} 像素超过容差 {max_residual:.2f} 像素："
                "截图与桌面坐标不是简单的缩放平移关系，不能用来点击"
            )
        return cls(image_size[0], image_size[1], fit_x, fit_y, residual)

    def to_desktop(self, local_x: float, local_y: float) -> tuple[int, int]:
        """把图像坐标换算成桌面坐标。位置落在图像之外时抛 OutOfCaptureError。"""
        if not (math.isfinite(local_x) and math.isfinite(local_y)):
            raise OutOfCaptureError(f"图像坐标不是有限数：{(local_x, local_y)!r}")
        if not (0 <= local_x < self.width and 0 <= local_y < self.height):
            raise OutOfCaptureError(
                f"位置 ({local_x}, {local_y}) 落在 {self.width}×{self.height} 的捕获图像之外"
            )
        return self.x.apply(local_x), self.y.apply(local_y)

    def bbox_center_to_desktop(self, bbox: tuple[float, float, float, float]) -> tuple[int, int]:
        """取 bbox 中心的桌面坐标。bbox 是 (x, y, width, height)，原点是图像左上角。"""
        x, y, width, height = bbox
        if not (width > 0 and height > 0):
            raise OutOfCaptureError(f"bbox 的宽高必须为正数：{bbox!r}")
        return self.to_desktop(x + width / 2, y + height / 2)


def _check_size(width: int, height: int) -> None:
    if not (isinstance(width, int) and isinstance(height, int)) or width <= 0 or height <= 0:
        raise CoordinateError(f"图像尺寸必须是正整数，实际是 {width!r}×{height!r}")


def _fit_axis(pairs: Sequence[tuple[float, float]], name: str) -> tuple[AxisFit, float]:
    """对一个坐标轴做最小二乘直线拟合，返回拟合结果和最大残差。"""
    count = len(pairs)
    mean_local = sum(local for local, _ in pairs) / count
    mean_desktop = sum(desktop for _, desktop in pairs) / count
    variance = sum((local - mean_local) ** 2 for local, _ in pairs)
    if variance == 0:
        raise CalibrationError(f"{name} 轴上的已知点坐标全部相同，无法确定缩放")
    covariance = sum((local - mean_local) * (desktop - mean_desktop) for local, desktop in pairs)
    scale = covariance / variance
    offset = mean_desktop - scale * mean_local
    residual = max(abs(desktop - (offset + scale * local)) for local, desktop in pairs)
    return AxisFit(scale, offset), residual
