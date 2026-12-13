"""窗口截图后端：输出 H×W×3、uint8、BGR 的 NumPy 图像。

截图由 TestBox.WindowCapture 组件做（components/window-capture）；这里只负责调用它、把帧转成 NumPy 数组、
把组件的错误翻译成本模块的异常。三种后端的坐标约定和原来一样：图像原点都是实际捕获区域的左上角，单位是像素。
area 表示要截取的区域：window 是整个窗口（含标题栏和边框），client 是客户区。
切换后端时只要 area 不变，坐标原点就不变，已建的模板仍然有效。

- pillow_window：窗口客户区的绘图表面（GetDC + BitBlt）。原来由 Pillow 的 ImageGrab.grab(window=hwnd) 做，
  组件里叫 window_dc，取法相同、逐像素一致，旧名 pillow_window 仍然接受。只有客户区；它读到的是窗口已经绘制过的
  内容，窗口只要有一部分在桌面范围之外，那一部分就可能是空白，所以客户区必须完整落在桌面范围内。
- print_window：Win32 PrintWindow，整窗口或客户区；窗口在屏幕外也能取到完整画面。
- screen_region：按窗口/客户区矩形截取屏幕，窗口必须可见、未最小化、未被遮挡且在桌面范围内。
"""
from __future__ import annotations

import logging

import numpy as np

import comhost
import win32util

from .component import window_capture
from .models import validate_image
from .process_picker import WindowLostError, validate_window_handle

logger = logging.getLogger(__name__)

BACKENDS = ("pillow_window", "print_window", "screen_region")
AREAS = ("window", "client")

# 后端与区域的支持关系：不兼容的组合在配置校验时直接报错。
SUPPORTED_AREAS: dict[str, tuple[str, ...]] = {
    "pillow_window": ("client",),
    "print_window": ("window", "client"),
    "screen_region": ("window", "client"),
}


class CaptureConfigError(ValueError):
    """截图后端或区域的配置值不受支持。"""


class CaptureError(RuntimeError):
    """截图失败：后端报错、窗口当前不可截取，或返回内容不合法。"""


class WindowNotCapturableError(CaptureError):
    """窗口当前不可截取（例如已最小化，或有一部分在桌面范围之外）。"""


def capture_rect(hwnd: int, area: str = "window") -> tuple[int, int, int, int]:
    """返回给定区域对应的屏幕矩形 (left, top, right, bottom)，单位为像素。

    矩形在本进程的 DPI 上下文中测量；整个窗口的矩形可能包含不可见边框。
    """
    if area == "client":
        return win32util.client_rect(hwnd)
    return win32util.window_rect(hwnd)


def desktop_rect() -> tuple[int, int, int, int]:
    """所有显示器合起来的桌面范围 (left, top, right, bottom)，物理像素。"""
    return win32util.desktop_rect()


def rect_is_on_desktop(rect: tuple[int, int, int, int]) -> bool:
    """一个屏幕矩形是否完整落在桌面范围（所有显示器）以内。"""
    left, top, right, bottom = rect
    screen_left, screen_top, screen_right, screen_bottom = desktop_rect()
    return left >= screen_left and top >= screen_top and right <= screen_right and bottom <= screen_bottom


def _failure(error: comhost.ComponentError, hwnd: int, backend: str, area: str) -> Exception:
    """组件的错误码 → 本模块的异常。说明文字用组件给的那一份（里面带着句柄和原因）。"""
    reason = error.text.split("：", 1)[1] if "：" in error.text else error.text
    if error.code == comhost.WINDOW_LOST:
        return WindowLostError(reason or f"窗口句柄已失效: hwnd={hwnd}")
    if error.code == comhost.NOT_CAPTURABLE:
        return WindowNotCapturableError(reason)
    return CaptureError(f"{backend} 截图失败: hwnd={hwnd} area={area}" + (f"（{reason}）" if reason else ""))


def _to_image(frame, backend: str) -> np.ndarray:
    """组件的帧（自上而下的 BGR 字节，每行补齐到 4 字节）→ H×W×3 的 NumPy 数组。"""
    width, height, stride = int(frame.Width), int(frame.Height), int(frame.Stride)
    pixels = bytes(frame.Pixels)
    if width <= 0 or height <= 0 or stride < width * 3 or len(pixels) < stride * height:
        raise CaptureError(
            f"{backend} 截图返回的帧不合法: {width}x{height}，每行 {stride} 字节，共 {len(pixels)} 字节"
        )
    rows = np.frombuffer(pixels, dtype=np.uint8, count=stride * height).reshape(height, stride)
    image = np.ascontiguousarray(rows[:, : width * 3].reshape(height, width, 3))
    validate_image(image, what=f"{backend} 截图")
    return image


def capture(
    hwnd: int,
    backend: str,
    area: str = "window",
    *,
    expected_pid: int | None = None,
    full_content: bool = True,
) -> np.ndarray:
    """按后端名截取窗口，返回 H×W×3、uint8、BGR 图像。

    未知后端、未知区域或后端不支持的区域按配置错误（CaptureConfigError）报告。
    句柄失效或已属于其他进程抛 WindowLostError；窗口已最小化等不可截取的状态抛
    WindowNotCapturableError；其余截图失败抛 CaptureError。
    """
    if backend not in BACKENDS:
        raise CaptureConfigError(f"unsupported capture backend: {backend}")
    if area not in SUPPORTED_AREAS[backend]:
        raise CaptureConfigError(
            f"capture backend {backend} 不支持 area={area}，"
            f"可选: {', '.join(SUPPORTED_AREAS[backend])}"
        )
    validate_window_handle(hwnd, expected_pid)
    try:
        frame = comhost.invoke(
            "截图", window_capture().Capture, int(hwnd), backend, area, int(expected_pid or 0), bool(full_content)
        )
        return _to_image(frame, backend)
    except comhost.ComponentError as error:
        raise _failure(error, hwnd, backend, area) from None
