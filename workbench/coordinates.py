"""画面坐标和屏幕坐标之间的换算。纯函数，不依赖 Tk 和 COM；自检直接调用。

画面在画布上怎么摆放、怎么缩放，见 screenshot_recognition/canvas_view.py（原来的 FrameCanvas）。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Mapping:
    """截到的画面和屏幕之间的换算：屏幕坐标 = 画面坐标 × 比例 + 原点。

    原点是画面左上角在屏幕上的位置（虚拟桌面的物理像素）。比例是“一个画面像素等于几个屏幕像素”：
    显示缩放 100% 时是 1；目标窗口按自己的 DPI 上下文计量图像，在缩放过的显示器上可能不是 1。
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
