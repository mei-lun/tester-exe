"""截图后端的分发与校验逻辑：用假窗口和假 Pillow，不依赖真实桌面。"""
from __future__ import annotations

import ctypes

import numpy as np
import pytest
from PIL import Image

from screenshot_recognition import process_picker as pp
from screenshot_recognition import window_capture as wc

HWND = 4321
PID = 777
CLIENT = (0, 0, 40, 20)
WINDOW_RECT = (100, 120, 148, 153)
DESKTOP = (0, 0, 1920, 1080)  # (left, top, width, height)


class FakeWin32:
    error = type("error", (Exception,), {})

    def __init__(self):
        self.visible = True
        self.iconic = False
        self.grab_calls = []
        self.grab_result = None
        self.grab_error = None

    def IsWindow(self, hwnd):
        return hwnd == HWND

    def IsIconic(self, hwnd):
        return self.iconic

    def IsWindowVisible(self, hwnd):
        return self.visible

    def GetClientRect(self, hwnd):
        return CLIENT

    def GetWindowRect(self, hwnd):
        return WINDOW_RECT

    def ClientToScreen(self, hwnd, point):
        return WINDOW_RECT[0] + point[0], WINDOW_RECT[1] + point[1]

    def GetWindowThreadProcessId(self, hwnd):
        return 1, PID

    # 假的 Pillow 抓屏
    def grab(self, *, window=None, bbox=None, all_screens=False, **_):
        self.grab_calls.append({"window": window, "bbox": bbox, "all_screens": all_screens})
        if self.grab_error is not None:
            raise self.grab_error
        if window is not None:
            size = (CLIENT[2], CLIENT[3])
        else:
            left, top, right, bottom = self.grab_calls[-1]["bbox"]
            size = (right - left, bottom - top)
        if self.grab_result is not None:
            return self.grab_result
        return Image.new("RGB", size, (10, 20, 30))


@pytest.fixture
def fake(monkeypatch):
    fake = FakeWin32()
    monkeypatch.setattr(wc, "win32gui", fake)
    monkeypatch.setattr(pp, "win32gui", fake)
    monkeypatch.setattr(pp, "win32process", fake)
    monkeypatch.setattr(wc, "ImageGrab", fake)
    # 桌面范围固定为单屏 1920x1080，测试结果不依赖运行测试的机器接了几台显示器。
    monkeypatch.setattr(wc, "_virtual_screen_physical", lambda: DESKTOP)
    return fake


def test_unknown_backend_is_config_error(fake):
    with pytest.raises(wc.CaptureConfigError):
        wc.capture(HWND, "bogus", "client")


@pytest.mark.parametrize(
    "backend, area",
    [
        ("pillow_window", "window"),
        ("print_window", "bogus"),
        ("screen_region", "whole"),
    ],
)
def test_unsupported_area_is_config_error(fake, backend, area):
    with pytest.raises(wc.CaptureConfigError):
        wc.capture(HWND, backend, area)


def test_every_backend_supports_client_area():
    for backend in wc.BACKENDS:
        assert "client" in wc.SUPPORTED_AREAS[backend]


def test_invalid_handle(fake):
    with pytest.raises(pp.WindowLostError):
        wc.capture(HWND + 1, "pillow_window", "client")


def test_pid_mismatch(fake):
    with pytest.raises(pp.WindowPidMismatchError):
        wc.capture(HWND, "pillow_window", "client", expected_pid=PID + 1)


def test_minimized_rejected_before_dispatch(fake):
    fake.iconic = True
    with pytest.raises(wc.WindowNotCapturableError):
        wc.capture(HWND, "print_window", "client")
    assert fake.grab_calls == []


def test_pillow_converts_rgb_to_bgr(fake):
    image = wc.capture(HWND, "pillow_window", "client")
    assert image.shape == (20, 40, 3)
    assert image.dtype == np.uint8
    assert image.flags.c_contiguous
    assert image[0, 0].tolist() == [30, 20, 10]
    assert fake.grab_calls == [{"window": HWND, "bbox": None, "all_screens": False}]


def test_pillow_rejects_size_that_does_not_match_client_area(fake):
    fake.grab_result = Image.new("RGB", (41, 20), (1, 2, 3))
    with pytest.raises(wc.CaptureError):
        wc.capture(HWND, "pillow_window", "client")


def test_pillow_rejects_hidden_window(fake):
    fake.visible = False
    with pytest.raises(wc.WindowNotCapturableError):
        wc.capture(HWND, "pillow_window", "client")


def test_pillow_oserror_becomes_capture_error(fake):
    fake.grab_error = OSError("screen grab failed")
    with pytest.raises(wc.CaptureError) as info:
        wc.capture(HWND, "pillow_window", "client")
    assert "Pillow" in str(info.value)


def test_screen_region_grabs_window_rect(fake):
    image = wc.capture(HWND, "screen_region", "window")
    assert image.shape == (153 - 120, 148 - 100, 3)
    assert fake.grab_calls == [{"window": None, "bbox": WINDOW_RECT, "all_screens": True}]


def test_screen_region_grabs_client_rect_in_screen_coordinates(fake):
    wc.capture(HWND, "screen_region", "client")
    assert fake.grab_calls[-1]["bbox"] == (100, 120, 140, 140)


def test_screen_region_rejects_hidden_window(fake):
    fake.visible = False
    with pytest.raises(wc.WindowNotCapturableError):
        wc.capture(HWND, "screen_region", "window")
    assert fake.grab_calls == []


def test_screen_region_rejects_window_outside_desktop(fake):
    fake.GetWindowRect = lambda hwnd: (-3000, -3000, -2900, -2900)
    with pytest.raises(wc.WindowNotCapturableError) as info:
        wc.capture(HWND, "screen_region", "window")
    assert "没有完整落在桌面范围" in str(info.value)
    assert "黑边" in str(info.value), "应说明该后端越界时的后果"
    assert fake.grab_calls == [], "越界窗口不应再发起截图"


def test_pillow_rejects_window_partially_outside_desktop(fake):
    # Pillow 窗口截图读的是窗口已绘制的内容：一创建就越界的窗口，越界部分是空白（实测纯白）。
    fake.ClientToScreen = lambda hwnd, point: (100, 1070 + point[1])
    with pytest.raises(wc.WindowNotCapturableError) as info:
        wc.capture(HWND, "pillow_window", "client")
    assert "没有完整落在桌面范围" in str(info.value)
    assert "PrintWindow" in str(info.value), "应给出可用替代后端"
    assert fake.grab_calls == [], "越界窗口不应再发起截图"


def test_pillow_rejects_window_fully_outside_desktop(fake):
    fake.ClientToScreen = lambda hwnd, point: (-3000 + point[0], -3000 + point[1])
    with pytest.raises(wc.WindowNotCapturableError):
        wc.capture(HWND, "pillow_window", "client")
    assert fake.grab_calls == []


def test_screen_region_accepts_negative_coordinates_on_left_monitor(fake, monkeypatch):
    monkeypatch.setattr(wc, "_virtual_screen_physical", lambda: (-1920, 0, 3840, 1080))
    fake.GetWindowRect = lambda hwnd: (-1500, 100, -1460, 130)
    image = wc.capture(HWND, "screen_region", "window")
    assert image.shape == (30, 40, 3)
    assert fake.grab_calls[-1]["all_screens"] is True


def test_pillow_accepts_window_on_left_monitor(fake, monkeypatch):
    monkeypatch.setattr(wc, "_virtual_screen_physical", lambda: (-1920, 0, 3840, 1080))
    fake.ClientToScreen = lambda hwnd, point: (-1500 + point[0], 100 + point[1])
    assert wc.capture(HWND, "pillow_window", "client").shape == (20, 40, 3)


def test_screen_region_rejects_clipped_result(fake):
    fake.grab_result = Image.new("RGB", (10, 10), (0, 0, 0))
    with pytest.raises(wc.CaptureError):
        wc.capture(HWND, "screen_region", "window")


def test_pil_to_bgr_swaps_channels():
    rgb = np.zeros((2, 3, 3), dtype=np.uint8)
    rgb[..., 0] = 200  # R
    rgb[..., 2] = 50  # B
    bgr = wc._pil_to_bgr(Image.fromarray(rgb, "RGB"))
    assert bgr[0, 0].tolist() == [50, 0, 200]


def test_in_dpi_context_switches_and_restores():
    user32 = wc._user32
    user32.GetAwarenessFromDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
    user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
    before = user32.GetThreadDpiAwarenessContext()
    seen = []
    unaware = ctypes.c_void_p(-1)  # DPI_AWARENESS_CONTEXT_UNAWARE
    wc._in_dpi_context(
        unaware,
        lambda: seen.append(
            user32.GetAwarenessFromDpiAwarenessContext(user32.GetThreadDpiAwarenessContext())
        ),
    )
    assert seen == [0], "回调应运行在指定的 DPI 上下文中"
    assert user32.GetThreadDpiAwarenessContext() == before, "结束后必须恢复原上下文"


def test_in_dpi_context_propagates_callback_errors_and_still_restores():
    user32 = wc._user32
    before = user32.GetThreadDpiAwarenessContext()
    with pytest.raises(RuntimeError):
        wc._in_dpi_context(ctypes.c_void_p(-1), lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert user32.GetThreadDpiAwarenessContext() == before
