"""可缩放的图像画布：标注界面和主界面共用。

显示缩放只影响显示，不改变原图像素。鼠标的 Canvas 坐标通过 layout 映射回原图坐标，
标注框始终以原图像素为单位裁剪。
"""
from __future__ import annotations

import math
import tkinter as tk
from dataclasses import dataclass
from typing import Callable, Iterable

import cv2
import numpy as np
from PIL import Image, ImageTk

from .models import Bbox

# 小图在“适应窗口”模式下最多放大到 8 倍，避免几像素的图被拉成一整屏。
MAX_FIT_SCALE = 8.0

# (显示名, 缩放倍数)；None 表示适应窗口。
ZOOM_OPTIONS: tuple[tuple[str, float | None], ...] = (
    ("适应窗口", None),
    ("1:1", 1.0),
    ("2x", 2.0),
    ("3x", 3.0),
    ("4x", 4.0),
)

OVERLAY_COLORS = ("#00e5ff", "#ffb300", "#ff4d6d", "#7cff4f", "#ff8c00", "#d38cff", "#4fa3ff", "#ffffff")


@dataclass(frozen=True)
class ViewLayout:
    """图像在 Canvas 上的摆放：缩放比例、左上角位置和显示尺寸。"""

    scale: float
    offset: tuple[int, int]  # 图像左上角在 Canvas 坐标中的位置
    display_size: tuple[int, int]  # (width, height) 显示尺寸

    def image_to_canvas(self, x: float, y: float) -> tuple[float, float]:
        return self.offset[0] + x * self.scale, self.offset[1] + y * self.scale

    def canvas_to_image(self, cx: float, cy: float) -> tuple[int, int]:
        """Canvas 坐标 → 原图像素坐标（未按图像边界裁剪）。"""
        return (
            int(round((cx - self.offset[0]) / self.scale)),
            int(round((cy - self.offset[1]) / self.scale)),
        )


def clamp(value: float, low: int, high: int) -> int:
    return min(max(int(value), low), high)


def compute_layout(
    image_size: tuple[int, int], view_size: tuple[int, int], zoom: float | None
) -> ViewLayout:
    """zoom 为 None 时适应可用区域并居中；给定倍数时图像从 Canvas 原点开始，靠滚动查看。"""
    width, height = image_size
    if zoom is None:
        scale = min(view_size[0] / width, view_size[1] / height, MAX_FIT_SCALE)
    else:
        scale = float(zoom)
    display = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
    if zoom is None:
        offset = ((view_size[0] - display[0]) // 2, (view_size[1] - display[1]) // 2)
    else:
        offset = (0, 0)
    return ViewLayout(scale=scale, offset=offset, display_size=display)


def bbox_from_image_points(
    first: tuple[int, int], second: tuple[int, int], image_size: tuple[int, int]
) -> Bbox | None:
    """把原图坐标上的两个点变成 (x, y, width, height)；零宽或零高返回 None。

    两点分别裁剪到画面范围后取左上/右下；右和下边界取到 width/height，
    裁剪用 image[top:bottom, left:right]，因此裁剪区域正好是界面上看到的那一圈像素。
    """
    width, height = image_size
    left, right = sorted((clamp(first[0], 0, width), clamp(second[0], 0, width)))
    top, bottom = sorted((clamp(first[1], 0, height), clamp(second[1], 0, height)))
    if right <= left or bottom <= top:
        return None
    return (left, top, right - left, bottom - top)


def selection_bbox(
    start: tuple[float, float],
    end: tuple[float, float],
    layout: ViewLayout,
    image_size: tuple[int, int],
) -> Bbox | None:
    """把 Canvas 上的拖框起止点映射回原图，返回 (x, y, width, height)；零宽或零高返回 None。"""
    return bbox_from_image_points(
        layout.canvas_to_image(*start), layout.canvas_to_image(*end), image_size
    )


def crop_bbox(image: np.ndarray, bbox: Bbox) -> np.ndarray:
    """按原图坐标从 BGR 图像上裁出模板。"""
    x, y, width, height = bbox
    return image[y : y + height, x : x + width]


class FrameCanvas(tk.Frame):
    """带滚动条的图像画布，支持缩放、拖框回调和检测框叠加。

    滚动条只在图像超出可视区域的方向上出现；“适应窗口”下图像总是放得下，不显示滚动条。
    """

    def __init__(
        self,
        parent: tk.Misc,
        *,
        on_select_start: Callable[..., None] | None = None,
        on_select_drag: Callable[..., None] | None = None,
        on_select_end: Callable[..., None] | None = None,
        on_layout_change: Callable[[], None] | None = None,
        background: str = "#101418",
    ) -> None:
        super().__init__(parent)
        self._on_layout_change = on_layout_change
        self.canvas = tk.Canvas(self, background=background, highlightthickness=0)
        self._vbar = tk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self._hbar = tk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self._vbar.set, xscrollcommand=self._hbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self._bars_shown = (False, False)

        self._photo: ImageTk.PhotoImage | None = None
        self._rendered_size: tuple[int, int] | None = None  # 当前 PhotoImage 对应的显示尺寸
        self._image: np.ndarray | None = None
        self._zoom: float | None = None
        self.layout = ViewLayout(1.0, (0, 0), (1, 1))
        self._image_item = self.canvas.create_image(0, 0, anchor="nw")
        self._frame_item = self.canvas.create_rectangle(0, 0, 0, 0, outline="#3a4652", width=1)
        self._overlay_items: list[int] = []
        self._overlay_specs: list[tuple[Bbox, str, str]] = []

        self.canvas.bind("<Configure>", lambda _event: self._on_resize())
        # 回调收到 (canvas x, canvas y, 修饰键状态)；状态是 Tk 的 event.state（Shift 是 0x1，Ctrl 是 0x4）。
        for sequence, handler in (
            ("<ButtonPress-1>", on_select_start),
            ("<B1-Motion>", on_select_drag),
            ("<ButtonRelease-1>", on_select_end),
        ):
            if handler is not None:
                self.canvas.bind(sequence, lambda event, handler=handler: self._forward(handler, event))

    # ---------- 坐标 ----------

    def event_xy(self, event) -> tuple[float, float]:
        """把鼠标事件换算成 Canvas 坐标（已考虑滚动）。"""
        return self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)

    def _forward(self, handler: Callable[..., None], event) -> None:
        """把鼠标事件交给选区回调：Canvas 坐标加上修饰键状态。"""
        handler(*self.event_xy(event), event.state)

    def view_size(self) -> tuple[int, int]:
        return max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())

    def full_size(self) -> tuple[int, int]:
        """整个组件（画布加上可能出现的滚动条）的尺寸。"""
        return max(1, self.winfo_width()), max(1, self.winfo_height())

    @property
    def scrollbars_shown(self) -> tuple[bool, bool]:
        """(是否显示竖向滚动条, 是否显示横向滚动条)。"""
        return self._bars_shown

    def _show_scrollbars(self, show_x: bool, show_y: bool) -> None:
        """按需显示或收起滚动条。判断依据是整个组件的尺寸，与滚动条当前是否显示无关，所以不会来回抖动。"""
        if (show_x, show_y) == self._bars_shown:
            return
        self._bars_shown = (show_x, show_y)
        if show_x:
            self._vbar.grid(row=0, column=1, sticky="ns")
        else:
            self._vbar.grid_remove()
        if show_y:
            self._hbar.grid(row=1, column=0, sticky="ew")
        else:
            self._hbar.grid_remove()

    # ---------- 图像与缩放 ----------

    def set_image(self, image: np.ndarray, *, keep_overlays: bool = False) -> None:
        """显示一帧 BGR 图像；图像会被复制，之后调用方修改原数组不影响显示。"""
        self._photo = None  # 释放上一张 PhotoImage
        self._image = np.array(image, copy=True)
        if not keep_overlays:
            self.clear_overlays()
        self.render()

    def set_zoom(self, zoom: float | None) -> None:
        self._zoom = zoom
        self.render()

    @property
    def zoom(self) -> float | None:
        return self._zoom

    @property
    def image_size(self) -> tuple[int, int]:
        if self._image is None:
            return (1, 1)
        height, width = self._image.shape[:2]
        return (width, height)

    def _make_photo(self) -> ImageTk.PhotoImage:
        scale = self.layout.scale
        if scale >= 1:
            resample = Image.Resampling.NEAREST  # 放大时保持像素边界清晰，便于精确框选
        else:
            resample = Image.Resampling.BOX
        rgb = cv2.cvtColor(self._image, cv2.COLOR_BGR2RGB)
        pil_image = Image.fromarray(rgb).resize(self.layout.display_size, resample)
        return ImageTk.PhotoImage(pil_image)

    def render(self) -> None:
        """按当前缩放重新布局图像、边框、滚动条和叠加层。

        窗口大小变化时也会调用；图像的显示尺寸没变时复用已生成的 PhotoImage，不重新缩放。
        """
        if self._image is None:
            return
        view_width, view_height = self.view_size()
        self.layout = compute_layout(self.image_size, (view_width, view_height), self._zoom)
        if self._photo is None or self._rendered_size != self.layout.display_size:
            self._photo = self._make_photo()
            self._rendered_size = self.layout.display_size
            self.canvas.itemconfigure(self._image_item, image=self._photo)
        ox, oy = self.layout.offset
        display_width, display_height = self.layout.display_size
        self.canvas.coords(self._image_item, ox, oy)
        self.canvas.coords(self._frame_item, ox - 1, oy - 1, ox + display_width, oy + display_height)
        full_width, full_height = self.full_size()
        if self._zoom is None:
            self._show_scrollbars(False, False)  # 适应窗口：图像总是放得下
        else:
            self._show_scrollbars(display_width > full_width, display_height > full_height)
        self.canvas.configure(
            scrollregion=(
                0,
                0,
                max(view_width, ox + display_width),
                max(view_height, oy + display_height),
            )
        )
        if not self._bars_shown[0]:
            self.canvas.xview_moveto(0)
        if not self._bars_shown[1]:
            self.canvas.yview_moveto(0)
        self._redraw_overlays()
        if self._on_layout_change is not None:
            self._on_layout_change()

    def _on_resize(self) -> None:
        # 固定倍数下图像尺寸不变，但窗口大小决定滚动条是否出现，所以任何缩放下都要重新布局。
        self.render()

    # ---------- 叠加层 ----------

    def set_overlays(self, specs: Iterable[tuple[Bbox, str, str]]) -> None:
        """叠加检测框：[(bbox, 颜色, 文字), ...]。"""
        self._overlay_specs = list(specs)
        self._redraw_overlays()

    def clear_overlays(self) -> None:
        self._overlay_specs = []
        self._redraw_overlays()

    def _redraw_overlays(self) -> None:
        for item in self._overlay_items:
            self.canvas.delete(item)
        self._overlay_items = []
        for bbox, color, label in self._overlay_specs:
            x, y, width, height = bbox
            x1, y1 = self.layout.image_to_canvas(x, y)
            x2, y2 = self.layout.image_to_canvas(x + width, y + height)
            self._overlay_items.append(self.canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=2))
            if label:
                font = ("Microsoft YaHei UI", 9)
                text_x, text_y = x1 + 2, max(2.0, y1 - 18)
                self._overlay_items.append(
                    self.canvas.create_rectangle(
                        text_x - 2, text_y - 1, text_x + 8 * len(label) + 4, text_y + 16,
                        fill="#000000", outline=color, width=1,
                    )
                )
                self._overlay_items.append(
                    self.canvas.create_text(text_x, text_y + 1, text=label, anchor="nw", fill="#ffffff", font=font)
                )

    def color_for(self, index: int) -> str:
        return OVERLAY_COLORS[index % len(OVERLAY_COLORS)]


def zoom_label(zoom: float | None) -> str:
    for label, value in ZOOM_OPTIONS:
        if value == zoom:
            return label
    return "适应窗口" if zoom is None else f"{zoom:g}x"


def format_scale(scale: float) -> str:
    if math.isclose(scale, round(scale), rel_tol=1e-9):
        return f"{int(round(scale))}x"
    return f"{scale:.2f}x"
