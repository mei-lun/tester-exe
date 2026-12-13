"""窗口截图后端（截图改由 TestBox.WindowCapture 组件做）：参数校验、调用组件、帧转换、错误翻译。

大部分用例用一个假的组件对象（FakeCapture）；标了 win32 的用例用真正的组件去截一个放在桌面范围之外的测试窗口，
那个窗口不抢焦点，也不出现在任务栏里。
"""
from __future__ import annotations

import os
import time
from types import SimpleNamespace

import numpy as np
import pytest

import comhost
import pythoncom
from screenshot_recognition import process_picker as pp
from screenshot_recognition import window_capture as wc
from screenshot_recognition.process_picker import WindowLostError, WindowPidMismatchError

GAME, OTHER = 111, 222


def com_error(hresult: int, description: str):
    """组件抛出来的那种 com_error：真正的错误码在 excepinfo 的 scode 里。"""
    signed = hresult - (1 << 32) if hresult & 0x80000000 else hresult
    return pythoncom.com_error(-2147352567, "发生意外。", (0, "TestBox.WindowCapture", description, None, 0, signed), None)


def frame(width: int, height: int, stride: int | None = None, fill: int = 0x7F) -> SimpleNamespace:
    """组件的帧：自上而下的 BGR 字节，每行补齐到 4 字节。"""
    stride = (width * 3 + 3) // 4 * 4 if stride is None else stride
    return SimpleNamespace(Width=width, Height=height, Stride=stride, Pixels=bytes([fill]) * (stride * height))


class FakeCapture:
    """假的 TestBox.WindowCapture：记下调用，按设定返回帧或者抛错。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.frames: dict[tuple[str, str], object] = {}
        self.owners = {GAME: 4242, OTHER: 555}

    def ValidateWindow(self, hwnd, expected_pid):
        self.calls.append(("ValidateWindow", hwnd, expected_pid))
        owner = self.owners.get(hwnd)
        if owner is None:
            raise com_error(comhost.WINDOW_LOST, f"窗口句柄已失效： hwnd={hwnd}")
        if expected_pid and owner != expected_pid:
            raise com_error(comhost.WINDOW_LOST, f"窗口句柄已经属于别的进程： hwnd={hwnd}")
        return owner

    def GetWindowInfo(self, hwnd):
        self.calls.append(("GetWindowInfo", hwnd))
        owner = self.owners.get(hwnd)
        if owner is None:
            raise com_error(comhost.WINDOW_LOST, f"窗口句柄已失效： hwnd={hwnd}")
        return SimpleNamespace(Handle=hwnd, Pid=owner, Title="Game", ClassName="UnityWndClass", Left=0, Top=0, Right=320, Bottom=200)

    def Capture(self, hwnd, backend, area, expected_pid, full_content):
        self.calls.append(("Capture", hwnd, backend, area, expected_pid, full_content))
        outcome = self.frames.get((backend, area))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def fake(monkeypatch):
    component = FakeCapture()
    monkeypatch.setattr(wc, "window_capture", lambda: component)
    monkeypatch.setattr(pp, "window_capture", lambda: component)
    return component


class TestConfiguration:
    def test_unknown_backend_is_config_error(self, fake):
        with pytest.raises(wc.CaptureConfigError, match="unsupported capture backend: bogus"):
            wc.capture(GAME, "bogus", "client")
        assert fake.calls == [], "参数不对就不去打扰组件"

    @pytest.mark.parametrize(
        "backend, area",
        [("pillow_window", "window"), ("print_window", "tiny"), ("screen_region", "")],
    )
    def test_unsupported_area_is_config_error(self, fake, backend, area):
        with pytest.raises(wc.CaptureConfigError, match=f"{backend} 不支持 area={area}"):
            wc.capture(GAME, backend, area)
        assert fake.calls == []

    def test_backend_names_and_capabilities_are_the_same_as_before(self):
        assert wc.BACKENDS == ("pillow_window", "print_window", "screen_region")
        assert wc.AREAS == ("window", "client")
        assert wc.SUPPORTED_AREAS == {
            "pillow_window": ("client",),
            "print_window": ("window", "client"),
            "screen_region": ("window", "client"),
        }
        assert all("client" in areas for areas in wc.SUPPORTED_AREAS.values()), "每个后端都支持客户区"


class TestDispatch:
    def test_capture_passes_the_request_to_the_component(self, fake):
        fake.frames[("print_window", "window")] = frame(202, 150)
        wc.capture(GAME, "print_window", "window", expected_pid=4242, full_content=False)
        assert fake.calls == [("ValidateWindow", GAME, 4242), ("Capture", GAME, "print_window", "window", 4242, False)]

    def test_without_an_expected_pid_the_component_only_checks_the_handle(self, fake):
        fake.frames[("screen_region", "client")] = frame(202, 150)
        wc.capture(GAME, "screen_region", "client")
        assert fake.calls == [("ValidateWindow", GAME, 0), ("Capture", GAME, "screen_region", "client", 0, True)], "默认带 PW_RENDERFULLCONTENT"

    def test_the_old_pillow_backend_name_is_sent_as_is(self, fake):
        fake.frames[("pillow_window", "client")] = frame(202, 150)
        wc.capture(GAME, "pillow_window", "client")
        assert fake.calls[1][1:4] == (GAME, "pillow_window", "client"), "配置和界面里的名字不变，组件自己认得这个旧名"

    def test_invalid_handle_is_reported_before_the_component_is_asked_to_capture(self, fake):
        with pytest.raises(WindowLostError, match="hwnd=999"):
            wc.capture(999, "print_window", "client")
        assert [call[0] for call in fake.calls] == ["ValidateWindow"]

    def test_window_of_another_process_is_never_captured(self, fake, monkeypatch):
        monkeypatch.setattr(pp.win32util, "is_window", lambda hwnd: True)  # 句柄还在，只是已经属于别的进程
        with pytest.raises(WindowPidMismatchError) as info:
            wc.capture(GAME, "print_window", "client", expected_pid=555)
        assert "当前属于 PID 4242" in str(info.value) and "PID 555" in str(info.value)
        assert [call[0] for call in fake.calls] == ["ValidateWindow", "GetWindowInfo"]


class TestFrameConversion:
    def test_rows_are_unpadded_into_a_contiguous_bgr_image(self, fake):
        # 202 像素宽：每行 606 字节，补齐到 608。补的字节和下一行都不能混进图像。
        width, height, stride = 202, 150, 608
        pixels = bytearray([0xEE] * (stride * height))
        for row in range(height):
            for column in range(width * 3):
                pixels[row * stride + column] = (row * 7 + column) % 256
        fake.frames[("print_window", "client")] = SimpleNamespace(Width=width, Height=height, Stride=stride, Pixels=bytes(pixels))
        image = wc.capture(GAME, "print_window", "client")
        assert image.shape == (height, width, 3) and image.dtype == np.uint8 and image.flags["C_CONTIGUOUS"]
        assert image[10, 5].tolist() == list(pixels[10 * stride + 15:10 * stride + 18])
        assert image[height - 1, width - 1].tolist() == list(pixels[(height - 1) * stride + width * 3 - 3:(height - 1) * stride + width * 3])
        assert image[1, 0].tolist() == list(pixels[stride:stride + 3]), "第二行的开头没有带上第一行补的字节"
        assert image.flags["OWNDATA"], "返回的数组自己持有数据，不引用组件给的字节"

    @pytest.mark.parametrize(
        "bad",
        [
            SimpleNamespace(Width=202, Height=150, Stride=608, Pixels=b"\x00" * 607),  # 字节不够一行
            SimpleNamespace(Width=0, Height=150, Stride=0, Pixels=b""),  # 宽是 0
            SimpleNamespace(Width=202, Height=150, Stride=600, Pixels=b"\x00" * (600 * 150)),  # 每行放不下一行像素
        ],
    )
    def test_a_frame_that_does_not_add_up_is_a_capture_error(self, fake, bad):
        fake.frames[("print_window", "client")] = bad
        with pytest.raises(wc.CaptureError, match="不合法") as info:
            wc.capture(GAME, "print_window", "client")
        assert not isinstance(info.value, WindowLostError), "帧不合法不是窗口没了"


class TestErrors:
    def test_window_lost_during_capture(self, fake):
        fake.frames[("print_window", "client")] = com_error(comhost.WINDOW_LOST, "窗口句柄已失效： hwnd=111")
        with pytest.raises(WindowLostError, match="窗口句柄已失效： hwnd=111"):
            wc.capture(GAME, "print_window", "client")

    def test_window_that_cannot_be_captured(self, fake):
        fake.frames[("pillow_window", "client")] = com_error(comhost.NOT_CAPTURABLE, "窗口没有完整落在桌面范围内")
        with pytest.raises(wc.WindowNotCapturableError, match="没有完整落在桌面范围内") as info:
            wc.capture(GAME, "pillow_window", "client")
        assert isinstance(info.value, wc.CaptureError)

    def test_other_component_failure_keeps_the_backend_and_the_reason(self, fake):
        fake.frames[("screen_region", "window")] = com_error(0x80004005, "BitBlt 失败")
        with pytest.raises(wc.CaptureError, match=r"screen_region 截图失败: hwnd=111 area=window（BitBlt 失败）") as info:
            wc.capture(GAME, "screen_region", "window")
        assert not isinstance(info.value, WindowLostError)


class TestGeometry:
    def test_rect_is_on_desktop(self, monkeypatch):
        monkeypatch.setattr(wc, "desktop_rect", lambda: (-1920, 0, 1920, 1080))
        assert wc.rect_is_on_desktop((-1920, 0, 1920, 1080)) and wc.rect_is_on_desktop((0, 0, 10, 10))
        assert not wc.rect_is_on_desktop((-1921, 0, 0, 10)), "左边出去一点也算"
        assert not wc.rect_is_on_desktop((0, 0, 1921, 10))
        assert not wc.rect_is_on_desktop((0, -1, 10, 10))
        assert not wc.rect_is_on_desktop((0, 0, 10, 1081))

    def test_capture_rect_is_the_window_or_client_rectangle_in_screen_coordinates(self, monkeypatch):
        monkeypatch.setattr(wc.win32util, "client_rect", lambda hwnd: (10, 20, 210, 170))
        monkeypatch.setattr(wc.win32util, "window_rect", lambda hwnd: (2, 2, 218, 199))
        assert wc.capture_rect(GAME, "client") == (10, 20, 210, 170)
        assert wc.capture_rect(GAME, "window") == (2, 2, 218, 199)


@pytest.mark.win32
class TestRealComponent:
    """真正的组件，屏幕范围之外的测试窗口（见 conftest 的 offscreen_window）。"""

    def test_print_window_captures_a_window_outside_the_desktop(self, offscreen_window):
        image = wc.capture(offscreen_window.handle, "print_window", "client", expected_pid=os.getpid())
        assert image.shape == (150, 202, 3) and image.dtype == np.uint8

    def test_the_captured_pixels_are_the_window_content(self, offscreen_window, smoke):
        # 桌面的合成是异步的：窗口刚建出来时先截到空白，等到四个色块都出来。
        points, colours = smoke._sample_points(202, 150), smoke.QUADRANT_BGR
        deadline = time.monotonic() + 5.0
        while True:
            image = wc.capture(offscreen_window.handle, "print_window", "client", expected_pid=os.getpid())
            if all(image[y, x].tolist() == list(colour) for (x, y), colour in zip(points, colours)):
                break
            assert time.monotonic() < deadline, f"四个色块没有出来，采样点是 {[image[y, x].tolist() for x, y in points]}"
            time.sleep(0.05)

    def test_window_and_client_area_are_the_same_for_a_popup_window(self, offscreen_window):
        whole = wc.capture(offscreen_window.handle, "print_window", "window", expected_pid=os.getpid())
        client = wc.capture(offscreen_window.handle, "print_window", "client", expected_pid=os.getpid())
        assert whole.shape == client.shape == (150, 202, 3)

    @pytest.mark.parametrize("backend, area", [("pillow_window", "client"), ("screen_region", "client"), ("screen_region", "window")])
    def test_desktop_backends_refuse_a_window_outside_the_desktop(self, offscreen_window, backend, area):
        with pytest.raises(wc.WindowNotCapturableError, match="没有完整落在桌面范围"):
            wc.capture(offscreen_window.handle, backend, area, expected_pid=os.getpid())

    def test_window_of_another_process_is_a_pid_mismatch(self, offscreen_window):
        with pytest.raises(WindowPidMismatchError, match="不是目标进程 PID"):
            wc.capture(offscreen_window.handle, "print_window", "client", expected_pid=os.getpid() + 1)

    def test_a_closed_window_is_reported_as_lost_every_time(self, offscreen_window):
        handle = offscreen_window.handle
        offscreen_window.close()
        for _attempt in range(3):
            with pytest.raises(WindowLostError, match=f"hwnd={handle}"):
                wc.capture(handle, "print_window", "client", expected_pid=os.getpid())
