from __future__ import annotations

import ctypes
import os
import time

import numpy as np
import pytest
from PIL import ImageGrab

import benchmark
import capture_probe
import synthetic_scene as ss
from screenshot_recognition import process_picker as pp
from screenshot_recognition import window_capture as wc

pytestmark = pytest.mark.win32

SW_MINIMIZE, SW_HIDE = 6, 0
# 恢复和显示都用不激活的方式：激活会让测试窗口抢走正在使用这台电脑的人的键盘焦点，
# 而且被激活的置顶窗口会一直排在最前，别的进程无权把窗口排到它上面。
SW_SHOWNOACTIVATE = 4
SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x1, 0x4, 0x10
VALID_COMBOS = [
    ("pillow_window", "client"),
    ("print_window", "window"),
    ("print_window", "client"),
    ("screen_region", "window"),
    ("screen_region", "client"),
]


def user32():
    return ctypes.windll.user32


@pytest.fixture(scope="module")
def target(synthetic_target):
    with synthetic_target("--topmost") as process:
        time.sleep(0.3)
        yield process


def test_target_window_is_found_by_pid(target):
    windows = pp.list_windows_for_pid(target.pid)
    assert [window.hwnd for window in windows] == [target.hwnd]
    assert windows[0].display_title.startswith("合成目标窗口")


@pytest.mark.parametrize("backend, area", VALID_COMBOS)
def test_capture_size_matches_requested_area(target, backend, area):
    image = wc.capture(target.hwnd, backend, area)
    left, top, right, bottom = wc.capture_rect(target.hwnd, area)
    assert image.shape[:2] == (bottom - top, right - left)
    assert image.dtype == np.uint8 and image.shape[2] == 3


def test_whole_window_contains_client_area_with_frame(target):
    client = wc.capture(target.hwnd, "print_window", "client")
    whole = wc.capture(target.hwnd, "print_window", "window")
    assert whole.shape[0] > client.shape[0] and whole.shape[1] > client.shape[1]


def test_client_area_backends_share_one_coordinate_system(target):
    pillow = wc.capture(target.hwnd, "pillow_window", "client")
    printed = wc.capture(target.hwnd, "print_window", "client")
    screen = wc.capture(target.hwnd, "screen_region", "client")
    assert pillow.shape == printed.shape == screen.shape
    assert np.abs(pillow.astype(int) - printed.astype(int)).max() == 0
    # 屏幕截图与窗口绘图表面只在系统绘制的圆角处有差别
    diff = np.abs(pillow.astype(int) - screen.astype(int)).max(axis=2)
    assert diff[8:-8, 8:-8].max() == 0
    assert np.count_nonzero(diff) < 200


def test_pixel_content_is_real_scene_not_black(target):
    image = wc.capture(target.hwnd, "pillow_window", "client")
    assert image.max() > 200 and image.min() < 60, "合成场景应同时含有亮色和暗色"
    assert image.std() > 20, "带纹理的场景不应接近纯色"


def test_unsupported_backend_or_area_is_a_config_error(target):
    with pytest.raises(wc.CaptureConfigError):
        wc.capture(target.hwnd, "bogus")
    with pytest.raises(wc.CaptureConfigError):
        wc.capture(target.hwnd, "pillow_window", "window")
    with pytest.raises(wc.CaptureConfigError):
        wc.capture(target.hwnd, "print_window", "bogus")


def test_minimized_window_is_rejected_by_every_backend(target):
    user32().ShowWindow(target.hwnd, SW_MINIMIZE)
    try:
        time.sleep(0.5)
        for backend, area in VALID_COMBOS:
            with pytest.raises(wc.WindowNotCapturableError):
                wc.capture(target.hwnd, backend, area)
    finally:
        user32().ShowWindow(target.hwnd, SW_SHOWNOACTIVATE)
    time.sleep(0.8)
    assert wc.capture(target.hwnd, "pillow_window", "client").shape[:2] == (540, 960)


def test_hidden_window_is_rejected_by_screen_based_backends(target):
    user32().ShowWindow(target.hwnd, SW_HIDE)
    try:
        time.sleep(0.5)
        with pytest.raises(wc.WindowNotCapturableError):
            wc.capture(target.hwnd, "pillow_window", "client")
        with pytest.raises(wc.WindowNotCapturableError):
            wc.capture(target.hwnd, "screen_region", "client")
    finally:
        user32().ShowWindow(target.hwnd, SW_SHOWNOACTIVATE)
    time.sleep(0.8)


def expected_frame() -> np.ndarray:
    """合成目标 --static 时显示的是 tick 0 的画面，与生成器的输出逐像素相同。"""
    return ss.frame_for_tick(0, (960, 540))[0]


def white_rows_of(image: np.ndarray) -> int:
    """整行都是纯白的行数：窗口从没绘制过的区域读出来就是这样。"""
    return int(np.all(image == 255, axis=2).all(axis=1).sum())


def test_moved_offscreen_pillow_and_screen_region_refuse_but_print_window_is_exact(target):
    flags = SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
    user32().SetWindowPos(target.hwnd, 0, -3000, -3000, 0, 0, flags)
    try:
        time.sleep(0.6)
        for backend in ("screen_region", "pillow_window"):
            with pytest.raises(wc.WindowNotCapturableError) as info:
                wc.capture(target.hwnd, backend, "client")
            assert "没有完整落在桌面范围" in str(info.value)
        printed = wc.capture(target.hwnd, "print_window", "client")
    finally:
        user32().SetWindowPos(target.hwnd, 0, 60, 60, 0, 0, flags)
    time.sleep(0.6)
    assert np.array_equal(printed, expected_frame())


@pytest.mark.parametrize("position", ["partial", "full"])
def test_window_created_offscreen(synthetic_target, position):
    """窗口一创建就在屏幕外：Pillow 读到的是从未绘制的空白，必须拒绝而不是返回空白帧。"""
    if position == "partial":
        # 让客户区下沿超出桌面下沿至少 100 行（标题栏高度随 DPI 变化，所以多留余量）。
        _left, _top, _width, height = wc._virtual_screen_physical()
        y = max(0, height - 400)
        arguments = ("--position", f"60+{y}")
    else:
        arguments = ("--position", "-3000+-3000")
    with synthetic_target(*arguments) as created:
        time.sleep(1.0)
        with pytest.raises(wc.WindowNotCapturableError) as info:
            wc.capture(created.hwnd, "pillow_window", "client")
        assert "PrintWindow" in str(info.value), "应告诉用户可以改用 PrintWindow"
        with pytest.raises(wc.WindowNotCapturableError):
            wc.capture(created.hwnd, "screen_region", "client")
        # 对照：不做范围检查时 Pillow 会静默返回空白（越界部分纯白，完全离屏时整帧纯白）。
        raw = ImageGrab.grab(window=created.hwnd)
        white_rows = white_rows_of(np.asarray(raw.convert("RGB")))
        assert white_rows >= (100 if position == "partial" else 540)
        printed = wc.capture(created.hwnd, "print_window", "client")
        if not np.array_equal(printed, expected_frame()):
            # 失败时过一秒再取一次并一起报告：用来区分“画面还没画完”和“这段时间里一直取不到完整画面”。
            time.sleep(1.0)
            again = wc.capture(created.hwnd, "print_window", "client")
            pytest.fail(
                f"PrintWindow 在屏幕外没有取到完整画面：白行 {white_rows_of(printed)}，"
                f"一秒后再取一次白行 {white_rows_of(again)}，窗口矩形 {wc.capture_rect(created.hwnd, 'window')}"
            )


def test_screen_region_reads_occluder_while_others_do_not(synthetic_target):
    flags = SWP_NOSIZE | 0x2 | SWP_NOACTIVATE  # SWP_NOMOVE：只调整 Z 序
    with synthetic_target("--topmost", "--position", "100+100") as behind:
        baseline = wc.capture(behind.hwnd, "pillow_window", "client")
        assert baseline.mean() > 30
        with synthetic_target(
            "--dark", "--topmost", "--size", "1300x800", "--position", "60+60"
        ) as front:
            user32().SetWindowPos(front.hwnd, -1, 0, 0, 0, 0, flags)
            time.sleep(0.8)
            screen = wc.capture(behind.hwnd, "screen_region", "client")
            pillow = wc.capture(behind.hwnd, "pillow_window", "client")
            printed = wc.capture(behind.hwnd, "print_window", "client")
    assert screen.mean() < 1.0, "屏幕区域后端应截到前面的黑色窗口"
    assert np.abs(pillow.astype(int) - baseline.astype(int)).max() == 0, "pillow_window 不应受遮挡影响"
    assert np.abs(printed.astype(int) - baseline.astype(int)).max() == 0, "print_window 不应受遮挡影响"


def test_pid_mismatch_is_rejected(target):
    with pytest.raises(pp.WindowPidMismatchError):
        wc.capture(target.hwnd, "pillow_window", "client", expected_pid=os.getpid())


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_stale_handle_after_target_restart_is_never_reused(synthetic_target):
    with synthetic_target() as first:
        old_hwnd, old_pid = first.hwnd, first.pid
        target = pp.window_target(old_hwnd, old_pid)
        target.validate()  # 目标仍在运行：通过
    # 进程退出后，Windows 清理窗口对象是异步的，通常在几十毫秒内完成。
    assert wait_until(lambda: not pp.win32gui.IsWindow(old_hwnd)), "旧窗口应被销毁"
    with pytest.raises(pp.WindowLostError):
        wc.capture(old_hwnd, "pillow_window", "client")
    with pytest.raises(pp.WindowLostError):
        pp.validate_window_handle(old_hwnd, old_pid)
    with pytest.raises(pp.WindowLostError):
        target.validate()
    assert pp.list_windows_for_pid(old_pid) == []
    with synthetic_target() as second:
        assert second.hwnd != old_hwnd
        assert [w.hwnd for w in pp.find_windows(second.pid)] == [second.hwnd]
        assert wc.capture(second.hwnd, "print_window", "client").shape[:2] == (540, 960)


def test_window_target_detects_pid_reused_by_new_process(synthetic_target, monkeypatch):
    with synthetic_target() as target_process:
        target = pp.window_target(target_process.hwnd, target_process.pid)
        assert target.create_time is not None
        target.validate()
        # 模拟进程重启后 PID 被新进程复用：创建时间变了，句柄值和 PID 恰好相同。
        monkeypatch.setattr(pp, "get_process_create_time", lambda pid: target.create_time + 5)
        with pytest.raises(pp.WindowLostError) as info:
            target.validate()
        assert "PID 被复用" in str(info.value)


def test_gdi_resources_are_released_by_print_window(target):
    # 反复截图后 GDI 对象数不应持续增长。
    user32 = ctypes.WinDLL("user32")
    user32.GetGuiResources.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    user32.GetGuiResources.restype = ctypes.c_uint32
    process = ctypes.c_void_p(-1)  # 当前进程伪句柄
    for _ in range(5):
        wc.capture(target.hwnd, "print_window", "window")
    before = user32.GetGuiResources(process, 0)  # GR_GDIOBJECTS
    for _ in range(60):
        wc.capture(target.hwnd, "print_window", "window")
    after = user32.GetGuiResources(process, 0)
    assert after - before <= 2, f"GDI 对象泄漏: {before} -> {after}"


class TestCaptureProbe:
    """截图探针是要在真实目标程序上选后端用的工具，用真实窗口走一遍它的完整流程。"""

    def test_reports_every_backend_and_saves_the_last_frame_of_each(self, synthetic_target, tmp_path, capsys):
        out = tmp_path / "probe"
        with synthetic_target("--position", "60+60") as target:  # 不置顶：屏幕区域后端可能截到遮挡物，探针应当指出这一点
            code = capture_probe.main(["--pid", str(target.pid), "--rounds", "2", "--out", str(out)])
        text = capsys.readouterr().out
        assert code == 0, text
        for label in ("pillow_window/client", "print_window/client/full", "print_window/window/full", "screen_region/client"):
            assert f"[{label}]" in text, label
        assert "默认后端 pillow_window 可用" in text
        assert "976x579" in text and "960x540" in text  # 外框和客户区尺寸
        assert (out / "pillow_window_client.png").is_file()
        assert (out / "print_window_window_full.png").is_file()
        # 客户区在整窗口截图里的位置是 (8, 31)，这一块与客户区截图逐像素一致
        assert "左上角 (8, 31)" in text and "逐像素一致" in text

    def test_refuses_to_choose_between_several_candidate_windows(self, synthetic_target, tmp_path, capsys):
        with synthetic_target() as first, synthetic_target() as second:
            code = capture_probe.main(["--name", "python.exe", "--title", "合成目标", "--out", str(tmp_path)])
            captured = capsys.readouterr()
        assert code == 2
        assert "不会自动选择" in captured.err and "--hwnd" in captured.err
        assert str(first.hwnd) in captured.err and str(second.hwnd) in captured.err

    def test_print_window_is_recommended_when_the_default_backend_cannot_be_used(self, synthetic_target, tmp_path, capsys):
        # 窗口有一部分在桌面范围之外时 Pillow 后端会拒绝；探针应当说明原因并指向 PrintWindow。
        _left, _top, _width, height = wc._virtual_screen_physical()
        with synthetic_target("--position", f"60+{max(0, height - 400)}") as target:
            code = capture_probe.main(["--pid", str(target.pid), "--rounds", "2", "--out", str(tmp_path)])
            text = capsys.readouterr().out
        assert code == 0, text
        assert "默认后端 pillow_window 不可用" in text and "改用 print_window" in text
        assert "只有 PrintWindow 能用" in text


def test_benchmark_measures_capture_time_on_a_real_window(synthetic_target, capsys):
    with synthetic_target("--position", "60+60") as target:
        code = benchmark.main(["--pid", str(target.pid), "--capture-only", "--rounds", "3"])
        text = capsys.readouterr().out
    assert code == 0, text
    assert "真实窗口截图耗时" in text
    assert "pillow_window/client" in text and "print_window/window" in text and "screen_region/client" in text
