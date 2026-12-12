"""窗口截图后端：输出 H×W×3、uint8、BGR 的 NumPy 图像。

三种后端的坐标约定一致：图像原点都是实际捕获区域的左上角，单位是像素。
area 表示要截取的区域：window 是整个窗口（含标题栏和边框），client 是客户区。
切换后端时只要 area 不变，坐标原点就不变，已建的模板仍然有效。

- pillow_window：Pillow ``ImageGrab.grab(window=hwnd)``。Pillow 没有“整窗口/客户区”
  开关；锁定版本 Pillow 13.0.0 的实现是 ``GetDC(hwnd)`` + 客户区矩形 + ``BitBlt``，
  所以该后端只支持 area=client。它读到的是窗口已经绘制过的内容：窗口只要有一部分
  在桌面范围之外，那一部分就可能是空白（实测一创建就越界的窗口越界部分为纯白，
  完全离屏时整帧纯白），所以客户区必须完整落在桌面范围内，否则拒绝截图。
- print_window：Win32 ``PrintWindow``，整窗口或客户区；同步调用，只能在采集线程执行。
  实测窗口一创建就在屏幕外也能取到完整画面。
- screen_region：按窗口/客户区矩形截取屏幕，窗口必须可见、未最小化、未被遮挡且在桌面范围内。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
from typing import Callable, TypeVar

import cv2
import numpy as np
import win32gui
import win32ui
from PIL import ImageGrab, __version__ as PIL_VERSION

from .models import validate_image
from .process_picker import validate_window_handle

logger = logging.getLogger(__name__)

PW_CLIENTONLY = 0x1
# 请求绘制 DWM 合成的内容（含硬件加速窗口）。该标志没有写进 SDK 头文件，
# 但被截图工具广泛使用；对具体目标程序是否有效必须实测。
PW_RENDERFULLCONTENT = 0x2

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


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.PrintWindow.argtypes = (wt.HWND, wt.HDC, wt.UINT)
_user32.PrintWindow.restype = wt.BOOL
_user32.GetWindowDpiAwarenessContext.argtypes = (wt.HWND,)
_user32.GetWindowDpiAwarenessContext.restype = ctypes.c_void_p
_user32.SetThreadDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
_user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p

# DPI_AWARENESS_CONTEXT 的“值”是句柄而不是普通整数，必须按指针宽度传入，
# 否则在 64 位进程里会被截断。
_PER_MONITOR_AWARE = ctypes.c_void_p(-3)

T = TypeVar("T")


def _in_dpi_context(context, fn: Callable[[], T]) -> T:
    """在指定 DPI 感知上下文下调用 fn，然后恢复原上下文。

    系统不支持该 API（Windows 10 1607 之前）或上下文切换失败时直接调用 fn。
    """
    try:
        previous = _user32.SetThreadDpiAwarenessContext(context)
    except AttributeError:
        return fn()
    if not previous:
        return fn()
    try:
        return fn()
    finally:
        _user32.SetThreadDpiAwarenessContext(previous)


def _window_dpi_context(hwnd: int):
    """目标窗口自己的 DPI 感知上下文；查询不到时按每显示器感知处理。"""
    try:
        return _user32.GetWindowDpiAwarenessContext(hwnd) or _PER_MONITOR_AWARE
    except AttributeError:
        return None


def _require_pillow_window_support() -> None:
    """按 HWND 截图的 window 参数从 Pillow 11.2.1 起才有。"""
    major, minor, patch = (int(part) for part in PIL_VERSION.split(".")[:3])
    if (major, minor, patch) < (11, 2, 1):
        raise CaptureError(
            f"Pillow {PIL_VERSION} 不支持按窗口句柄截图，需要 11.2.1 或更新版本"
        )


def capture_rect(hwnd: int, area: str = "window") -> tuple[int, int, int, int]:
    """返回给定区域对应的屏幕矩形 (left, top, right, bottom)，单位为像素。

    矩形在当前进程的 DPI 上下文中测量；GetWindowRect 可能包含不可见边框。
    """
    if area == "client":
        left, top, right, bottom = win32gui.GetClientRect(hwnd)
        start = win32gui.ClientToScreen(hwnd, (left, top))
        end = win32gui.ClientToScreen(hwnd, (right, bottom))
        return start[0], start[1], end[0], end[1]
    return win32gui.GetWindowRect(hwnd)


def _screen_rect_physical(hwnd: int, area: str) -> tuple[int, int, int, int]:
    """屏幕区域后端用的矩形：在每显示器 DPI 感知上下文中测量，得到物理像素坐标。

    Pillow 的屏幕截图同样在该上下文中进行，两者必须使用同一坐标系。
    """

    def measure() -> tuple[int, int, int, int]:
        if area == "client":
            left, top, right, bottom = win32gui.GetClientRect(hwnd)
            start = win32gui.ClientToScreen(hwnd, (left, top))
            end = win32gui.ClientToScreen(hwnd, (right, bottom))
            return start[0], start[1], end[0], end[1]
        return win32gui.GetWindowRect(hwnd)

    return _in_dpi_context(_PER_MONITOR_AWARE, measure)


def _client_size_for_pillow(hwnd: int) -> tuple[int, int]:
    """Pillow 按 HWND 截图时的客户区尺寸。

    Pillow 内部会把线程切换到目标窗口自己的 DPI 上下文再取客户区矩形，
    这里用同样的方式测量，才能和它的截图尺寸逐像素对应。
    """
    context = _window_dpi_context(hwnd)
    if context is None:
        left, top, right, bottom = win32gui.GetClientRect(hwnd)
    else:
        left, top, right, bottom = _in_dpi_context(
            context, lambda: win32gui.GetClientRect(hwnd)
        )
    if right - left <= 0 or bottom - top <= 0:
        raise WindowNotCapturableError(f"窗口 hwnd={hwnd} 的客户区为空，无法截图")
    return right - left, bottom - top


def _require_on_screen(hwnd: int) -> None:
    """读取桌面画面或窗口绘图表面的后端要求窗口可见且未最小化。"""
    if win32gui.IsIconic(hwnd):
        raise WindowNotCapturableError(f"窗口 hwnd={hwnd} 已最小化，无法截图")
    if not win32gui.IsWindowVisible(hwnd):
        raise WindowNotCapturableError(f"窗口 hwnd={hwnd} 已隐藏，无法从屏幕截取")


# 窗口区域越出桌面范围时，各后端得到的结果不同，报错里要说清楚原因和出路。
_OFFSCREEN_REASONS = {
    "pillow_window": (
        "Pillow 窗口截图只能读到窗口已绘制的内容，屏幕外的部分会是空白；"
        "请把窗口完整移回桌面范围，或改用 PrintWindow 后端（屏幕外也能取到完整画面）"
    ),
    "screen_region": "屏幕区域截图只能截到桌面以内的像素，越界部分会是黑边；请把窗口移回桌面范围",
}


def desktop_rect() -> tuple[int, int, int, int]:
    """所有显示器合起来的桌面范围 (left, top, right, bottom)，物理像素。"""
    left, top, width, height = _virtual_screen_physical()
    return left, top, left + width, top + height


def rect_is_on_desktop(rect: tuple[int, int, int, int]) -> bool:
    """一个屏幕矩形是否完整落在桌面范围（所有显示器）以内。"""
    left, top, right, bottom = rect
    screen_left, screen_top, screen_right, screen_bottom = desktop_rect()
    return left >= screen_left and top >= screen_top and right <= screen_right and bottom <= screen_bottom


def _require_on_desktop(hwnd: int, rect: tuple[int, int, int, int], backend: str) -> None:
    """窗口区域必须完整落在桌面范围内；不在时按后端说明原因。"""
    if rect_is_on_desktop(rect):
        return
    screen_left, screen_top, screen_right, screen_bottom = desktop_rect()
    raise WindowNotCapturableError(
        f"窗口 hwnd={hwnd} 的区域 {rect} 没有完整落在桌面范围 "
        f"({screen_left}, {screen_top}, {screen_right}, {screen_bottom}) 内。"
        f"{_OFFSCREEN_REASONS[backend]}"
    )


def _pil_to_bgr(pil_image) -> np.ndarray:
    """Pillow 的 RGB 图像在采集器边界转换为 BGR NumPy 数组。"""
    rgb = np.asarray(pil_image.convert("RGB"))
    return np.ascontiguousarray(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))


def capture_window_pillow(hwnd: int) -> np.ndarray:
    """按 HWND 截取客户区，不激活窗口、不改变前台焦点。

    Pillow 不接受区域参数；这里核对返回尺寸确实等于客户区，
    避免 Pillow 升级后截图范围悄悄变化，造成坐标错位。
    客户区必须完整落在桌面范围内：这个后端读的是窗口已绘制的内容，
    窗口在屏幕外的部分从未被绘制，会得到空白而不是画面。
    """
    _require_pillow_window_support()
    _require_on_screen(hwnd)
    _require_on_desktop(hwnd, _screen_rect_physical(hwnd, "client"), "pillow_window")
    try:
        pil_image = ImageGrab.grab(window=hwnd)
    except OSError as exc:
        raise CaptureError(f"Pillow 窗口截图失败: hwnd={hwnd} ({exc})") from exc
    expected = _client_size_for_pillow(hwnd)
    if pil_image.size != expected:
        raise CaptureError(
            f"Pillow {PIL_VERSION} 按 HWND 截图得到 {pil_image.size[0]}x{pil_image.size[1]}，"
            f"与客户区 {expected[0]}x{expected[1]} 不符；该 Pillow 版本的截图范围可能已变化"
        )
    return _pil_to_bgr(pil_image)


def _virtual_screen_physical() -> tuple[int, int, int, int]:
    """所有显示器合起来的桌面范围 (left, top, width, height)，物理像素。"""

    def measure() -> tuple[int, int, int, int]:
        return (
            _user32.GetSystemMetrics(76),  # SM_XVIRTUALSCREEN
            _user32.GetSystemMetrics(77),  # SM_YVIRTUALSCREEN
            _user32.GetSystemMetrics(78),  # SM_CXVIRTUALSCREEN
            _user32.GetSystemMetrics(79),  # SM_CYVIRTUALSCREEN
        )

    return _in_dpi_context(_PER_MONITOR_AWARE, measure)


def capture_screen_region(hwnd: int, area: str = "window") -> np.ndarray:
    """截取窗口在屏幕上的区域。

    读取的是桌面合成结果：窗口被遮挡时会截到遮挡它的内容。
    all_screens=True 让负坐标（主显示器左侧/上方的显示器）也能被截取。
    """
    _require_on_screen(hwnd)
    bbox = _screen_rect_physical(hwnd, area)
    left, top, right, bottom = bbox
    if right - left <= 0 or bottom - top <= 0:
        raise WindowNotCapturableError(
            f"窗口 hwnd={hwnd} 的{area}区域尺寸为 {right - left}x{bottom - top}，无法截图"
        )
    _require_on_desktop(hwnd, bbox, "screen_region")
    pil_image = ImageGrab.grab(bbox=bbox, all_screens=True)
    if pil_image.size != (right - left, bottom - top):
        raise CaptureError(
            f"屏幕区域 {bbox} 截图尺寸 {pil_image.size} 与矩形不符，窗口可能已移出桌面"
        )
    return _pil_to_bgr(pil_image)


def capture_window_printwindow(
    hwnd: int, area: str = "window", *, full_content: bool = True
) -> np.ndarray:
    """用 Win32 PrintWindow 把窗口内容绘制到内存位图后读出像素。

    它是同步调用，必须只在采集线程执行。目标应用可能不支持，或返回黑屏、
    不完整内容；返回成功不代表画面可用，需要通过预览确认。
    GDI 资源（位图、内存 DC、窗口 DC）在 finally 中全部释放。
    """
    left, top, right, bottom = capture_rect(hwnd, area)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise WindowNotCapturableError(
            f"窗口 hwnd={hwnd} 的{area}区域尺寸为 {width}x{height}，无法截图"
        )
    flags = PW_CLIENTONLY if area == "client" else 0
    if full_content:
        flags |= PW_RENDERFULLCONTENT

    window_dc = win32gui.GetWindowDC(hwnd)
    memory_dc = None
    copy_dc = None
    previous_object = None
    bitmap = None
    try:
        memory_dc = win32ui.CreateDCFromHandle(window_dc)
        copy_dc = memory_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(memory_dc, width, height)
        previous_object = copy_dc.SelectObject(bitmap)
        if not _user32.PrintWindow(hwnd, copy_dc.GetSafeHdc(), flags):
            raise CaptureError(
                f"PrintWindow 失败: hwnd={hwnd} area={area} "
                f"GetLastError={ctypes.GetLastError()}"
            )
        info = bitmap.GetInfo()
        bits_per_pixel = info["bmBitsPixel"]
        if bits_per_pixel not in (24, 32):
            raise CaptureError(f"PrintWindow 返回了不支持的位深: {bits_per_pixel}")
        if (info["bmWidth"], info["bmHeight"]) != (width, height):
            raise CaptureError(
                f"PrintWindow 位图尺寸 {(info['bmWidth'], info['bmHeight'])} "
                f"与目标 {(width, height)} 不符"
            )
        channels = bits_per_pixel // 8
        stride = info["bmWidthBytes"] // channels
        pixels = np.frombuffer(bitmap.GetBitmapBits(True), dtype=np.uint8)
        # 位图按 BGR(A) 逐行存储；每行可能有对齐字节，按 stride 还原后再裁掉。
        bgra = pixels.reshape(height, stride, channels)
        return np.ascontiguousarray(bgra[:, :width, :3])
    except win32gui.error as exc:
        raise CaptureError(
            f"PrintWindow 截图失败: hwnd={hwnd} area={area} ({exc})"
        ) from exc
    except win32ui.error as exc:
        raise CaptureError(
            f"PrintWindow 截图失败: hwnd={hwnd} area={area} ({exc})"
        ) from exc
    finally:
        _release_gdi(hwnd, window_dc, memory_dc, copy_dc, previous_object, bitmap)


def _release_gdi(hwnd, window_dc, memory_dc, copy_dc, previous_object, bitmap) -> None:
    """逐项释放，前一项失败不影响后面的释放。"""
    releases: list[Callable[[], object]] = []
    if copy_dc is not None and previous_object is not None:
        releases.append(lambda: copy_dc.SelectObject(previous_object))
    if copy_dc is not None:
        releases.append(copy_dc.DeleteDC)
    if bitmap is not None:
        releases.append(lambda: win32gui.DeleteObject(bitmap.GetHandle()))
    if memory_dc is not None:
        releases.append(memory_dc.DeleteDC)
    releases.append(lambda: win32gui.ReleaseDC(hwnd, window_dc))
    for release in releases:
        try:
            release()
        except Exception:  # noqa: BLE001 - 清理失败只记录，不掩盖原始异常
            logger.exception("释放 GDI 资源失败 hwnd=%s", hwnd)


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
    if win32gui.IsIconic(hwnd):
        raise WindowNotCapturableError(f"窗口 hwnd={hwnd} 已最小化，无法截图")

    if backend == "pillow_window":
        image = capture_window_pillow(hwnd)
    elif backend == "screen_region":
        image = capture_screen_region(hwnd, area)
    else:
        image = capture_window_printwindow(hwnd, area, full_content=full_content)
    validate_image(image, what=f"{backend} 截图")
    return image
