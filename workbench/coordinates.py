"""坐标换算和画面摆放。全是纯函数，不依赖 Tk 和 COM；自检直接调用。"""

from __future__ import annotations

from dataclasses import dataclass

# “适应窗口”时小图最多放大到 8 倍，免得几十像素的窗口被拉成一整屏。
MAX_FIT_SCALE = 8.0

# (显示名, 缩放倍数)；None 表示适应窗口。
ZOOM_OPTIONS: tuple[tuple[str, float | None], ...] = (
    ("适应窗口", None),
    ("1:1", 1.0),
    ("2x", 2.0),
    ("3x", 3.0),
    ("4x", 4.0),
)


@dataclass(frozen=True)
class ViewLayout:
    """一帧画面在画布上的摆放：缩放比例、左上角位置和显示尺寸。

    缩放只影响显示，不改原图像素；鼠标在画布上的位置经这里换算回画面像素。
    """

    scale: float
    offset: tuple[int, int]  # 画面左上角在画布坐标里的位置
    display_size: tuple[int, int]

    def image_to_canvas(self, x: float, y: float) -> tuple[float, float]:
        return self.offset[0] + x * self.scale, self.offset[1] + y * self.scale

    def canvas_to_image(self, cx: float, cy: float) -> tuple[int, int]:
        """画布坐标 → 画面像素坐标（没有按画面边界裁剪）。"""
        return (
            int(round((cx - self.offset[0]) / self.scale)),
            int(round((cy - self.offset[1]) / self.scale)),
        )


def compute_layout(image_size: tuple[int, int], view_size: tuple[int, int], zoom: float | None) -> ViewLayout:
    """zoom 为 None 时适应可用区域并居中；给定倍数时画面从画布原点开始，超出部分靠滚动查看。"""
    width, height = image_size
    if zoom is None:
        scale = min(view_size[0] / width, view_size[1] / height, MAX_FIT_SCALE)
    else:
        scale = float(zoom)
    display = (max(1, round(width * scale)), max(1, round(height * scale)))
    if zoom is None:
        offset = ((view_size[0] - display[0]) // 2, (view_size[1] - display[1]) // 2)
    else:
        offset = (0, 0)
    return ViewLayout(scale=scale, offset=offset, display_size=display)


@dataclass(frozen=True)
class Mapping:
    """截到的画面和屏幕之间的换算：屏幕坐标 = 画面坐标 × 比例 + 原点。

    原点是画面左上角在屏幕上的位置（虚拟桌面的物理像素）。比例是“一个画面像素等于几个屏幕像素”：
    显示缩放 100% 时是 1；window_dc 按目标窗口自己的 DPI 上下文计量图像，在缩放过的显示器上可能不是 1。
    """

    origin: tuple[int, int]
    scale: tuple[float, float]

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        return (
            round(self.origin[0] + x * self.scale[0]),
            round(self.origin[1] + y * self.scale[1]),
        )

    def to_image(self, sx: float, sy: float) -> tuple[int, int]:
        return (
            round((sx - self.origin[0]) / self.scale[0]),
            round((sy - self.origin[1]) / self.scale[1]),
        )


def mapping_for(image_size: tuple[int, int], screen_rect: tuple[int, int, int, int]) -> Mapping:
    """画面尺寸是 image_size，它在屏幕上占 screen_rect (left, top, right, bottom) 时的换算。"""
    left, top, right, bottom = screen_rect
    return Mapping(origin=(left, top), scale=((right - left) / image_size[0], (bottom - top) / image_size[1]))


def parse_coordinate(text: str, name: str) -> int:
    """把输入框里的文字变成整数坐标；不是整数时抛 ValueError，说明文字直接给用户看。"""
    stripped = text.strip()
    try:
        return int(stripped)
    except ValueError:
        raise ValueError("%s 必须是整数，现在填的是 %r" % (name, stripped)) from None
