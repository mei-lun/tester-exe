"""采样线程的时序和容错：用虚拟时钟做确定性验证。"""
from __future__ import annotations

import logging
import threading
from typing import Callable

import numpy as np
import pytest

from screenshot_recognition.capture_scheduler import CaptureScheduler, is_blank
from screenshot_recognition.latest_frame import LatestFrameBuffer
from screenshot_recognition.process_picker import WindowLostError
from screenshot_recognition.window_capture import CaptureError, WindowNotCapturableError

START = 100.0


class FakeClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeWait:
    """替代 Event.wait：推进虚拟时钟；可以安排“等待了多久之后被唤醒”。"""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.delays: list[float] = []
        self.wake_after: float | None = None
        self.on_wake: Callable[[], None] | None = None

    def __call__(self, delay: float) -> bool:
        self.delays.append(delay)
        if self.wake_after is not None:
            elapsed, self.wake_after = self.wake_after, None
            if elapsed < delay:
                self.clock.advance(elapsed)
                callback, self.on_wake = self.on_wake, None
                if callback is not None:
                    callback()
                return True
        self.clock.advance(delay)
        return False


class Target:
    """WindowTarget 的替身：validate 可以在若干次之后开始失败。"""

    def __init__(self, fail_after: int | None = None) -> None:
        self.hwnd, self.pid = 4321, 77
        self.fail_after = fail_after
        self.validations = 0

    def validate(self) -> None:
        self.validations += 1
        if self.fail_after is not None and self.validations > self.fail_after:
            raise WindowLostError("窗口句柄已失效: hwnd=4321")


def frame_image(seed: int = 0, width: int = 40, height: int = 30) -> np.ndarray:
    """带纹理的画面；seed 决定内容。"""
    rng = np.random.default_rng(seed + 1)
    return rng.integers(0, 255, (height, width, 3), dtype=np.uint8)


class Harness:
    def __init__(self, *, interval=0.25, expected_size=None, target=None):
        self.clock = FakeClock()
        self.wait = FakeWait(self.clock)
        self.stop = threading.Event()
        self.mailbox = LatestFrameBuffer()
        self.errors: list[str] = []
        self.lost: list[str] = []
        self.frames: list[np.ndarray] = []
        self.captured: list = []  # 经 on_captured 收到的每一帧
        self.capture_times: list[float] = []
        self.capture_duration = 0.0
        self.last_kwargs: dict | None = None
        self.interval = interval
        self.scheduler = CaptureScheduler(
            target=target or Target(),
            backend="pillow_window",
            area="client",
            interval_provider=lambda: self.interval,
            mailbox=self.mailbox,
            stop_event=self.stop,
            on_window_lost=self.lost.append,
            on_error=self.errors.append,
            capture_fn=self.capture,
            on_captured=self.captured.append,
            expected_size=expected_size,
            clock=self.clock,
            wait=self.wait,
        )

    def capture(self, hwnd, backend, area, **kwargs) -> np.ndarray:
        self.capture_times.append(self.clock())
        self.clock.advance(self.capture_duration)
        self.last_kwargs = kwargs
        frame = self.frames.pop(0) if self.frames else frame_image(99)
        if not self.frames:
            self.stop.set()
        return frame

    def feed(self, *frames: np.ndarray) -> "Harness":
        self.frames.extend(frames)
        return self

    def run(self) -> "Harness":
        self.scheduler.run()
        return self

    def sequences(self) -> list[int]:
        return [frame.sequence for frame in self.captured]


def test_first_frame_is_captured_immediately_then_at_the_configured_interval():
    harness = Harness(interval=0.25).feed(frame_image(1), frame_image(2), frame_image(3), frame_image(4)).run()
    assert harness.capture_times == [START, START + 0.25, START + 0.5, START + 0.75]
    assert harness.sequences() == [1, 2, 3, 4]
    assert [frame.captured_at for frame in harness.captured] == harness.capture_times
    assert harness.scheduler.captured == 4 and harness.scheduler.errors == 0
    assert harness.scheduler.last_interval_ms == pytest.approx(250.0)
    assert harness.scheduler.last_frame_size == (40, 30)
    # 没人消费时缓冲里只留最新一帧
    assert [frame.sequence for frame in [harness.mailbox.take_nowait()]] == [4]


def test_published_frames_are_read_only_copies():
    source = frame_image(9)
    harness = Harness().feed(source).run()
    frame = harness.captured[0]
    source[:] = 0
    assert frame.image.mean() > 0 and frame.image.flags.writeable is False


def test_capture_function_receives_process_identity_and_flags():
    harness = Harness().feed(frame_image()).run()
    assert harness.last_kwargs == {"expected_pid": 77, "full_content": True}


def test_interval_change_applies_from_the_next_period():
    harness = Harness(interval=0.25).feed(frame_image(1), frame_image(2), frame_image(3), frame_image(4))
    original = harness.capture

    def capture_then_change(hwnd, backend, area, **kwargs):
        result = original(hwnd, backend, area, **kwargs)
        if len(harness.capture_times) == 1:
            harness.interval = 1.0
        return result

    harness.scheduler._capture_fn = capture_then_change
    harness.run()
    assert harness.capture_times == [START, START + 1.0, START + 2.0, START + 3.0]


def test_shortening_the_interval_wakes_a_long_wait():
    harness = Harness(interval=30.0).feed(frame_image(1), frame_image(2), frame_image(3))
    # 第一次截图后进入 30 秒的等待；10 秒后用户把间隔改成 0.25 秒。
    harness.wait.wake_after = 10.0
    harness.wait.on_wake = lambda: setattr(harness, "interval", 0.25)
    harness.run()
    assert harness.wait.delays[0] == 30.0
    assert harness.capture_times == [START, START + 10.0, START + 10.25]


def test_lengthening_the_interval_is_applied_to_the_schedule():
    harness = Harness(interval=0.25).feed(frame_image(1), frame_image(2), frame_image(3))
    harness.wait.wake_after = 0.1
    harness.wait.on_wake = lambda: setattr(harness, "interval", 2.0)
    harness.run()
    assert harness.capture_times == [START, START + 2.0, START + 4.0]


def test_wake_without_a_change_keeps_the_original_schedule():
    harness = Harness(interval=1.0).feed(frame_image(1), frame_image(2))
    harness.wait.wake_after = 0.3
    harness.run()
    assert harness.capture_times == [START, START + 1.0]


def test_capture_slower_than_interval_skips_missed_periods_without_a_burst():
    harness = Harness(interval=0.1)
    harness.capture_duration = 0.35
    harness.feed(frame_image(1), frame_image(2), frame_image(3), frame_image(4)).run()
    starts = harness.capture_times
    assert starts[0] == START
    for previous_start, next_start in zip(starts, starts[1:]):
        gap_after_capture = next_start - (previous_start + 0.35)
        assert gap_after_capture == pytest.approx(0.1), "每次截图结束后只等一个间隔，不补采错过的周期"
    assert harness.scheduler.last_interval_ms == pytest.approx(450.0), "实测间隔变长"


def test_window_lost_stops_the_loop_and_reports_once():
    harness = Harness(target=Target(fail_after=2)).feed(frame_image(1), frame_image(2), frame_image(3)).run()
    assert len(harness.capture_times) == 2
    assert len(harness.lost) == 1 and "失效" in harness.lost[0]
    assert "失效" in harness.scheduler.last_error


def test_capture_errors_are_retried_on_later_periods_and_throttled():
    harness = Harness(interval=0.1)
    attempts = []

    def failing(hwnd, backend, area, **kwargs):
        attempts.append(1)
        if len(attempts) >= 160:
            harness.stop.set()
        raise CaptureError("Pillow 窗口截图失败")

    harness.scheduler._capture_fn = failing
    harness.run()
    assert len(attempts) == 160 and harness.scheduler.errors == 160
    assert len(harness.errors) == 4, "第 1、50、100、150 次各提示一次，不刷屏"


def test_recovers_after_temporary_capture_errors():
    harness = Harness(interval=0.1).feed(frame_image(1), frame_image(2))
    state = {"attempts": 0}

    def flaky(hwnd, backend, area, **kwargs):
        state["attempts"] += 1
        if state["attempts"] <= 2:
            raise WindowNotCapturableError("窗口已最小化")
        return harness.capture(hwnd, backend, area, **kwargs)

    harness.scheduler._capture_fn = flaky
    harness.run()
    assert harness.scheduler.errors == 2 and harness.scheduler.captured == 2
    assert harness.scheduler.last_error is None, "恢复正常后不再显示旧的采集错误"


def test_recovery_after_capture_errors_is_reported_once():
    recovered: list[str] = []
    harness = Harness(interval=0.1).feed(frame_image(1), frame_image(2), frame_image(3))
    harness.scheduler._on_recovered = recovered.append
    state = {"attempts": 0}

    def flaky(hwnd, backend, area, **kwargs):
        state["attempts"] += 1
        if state["attempts"] <= 2:
            raise WindowNotCapturableError("窗口已最小化")
        return harness.capture(hwnd, backend, area, **kwargs)

    harness.scheduler._capture_fn = flaky
    harness.run()
    assert harness.scheduler.errors == 2 and harness.scheduler.captured == 3
    assert recovered == ["采集已恢复"], "恢复只提示一次，而不是每个正常帧都提示"


def test_recovery_from_blank_frames_is_reported_once():
    recovered: list[str] = []
    black = np.zeros((30, 40, 3), np.uint8)
    harness = Harness().feed(black, black, frame_image(1), frame_image(2))
    harness.scheduler._on_recovered = recovered.append
    harness.run()
    assert harness.scheduler.blank_frames == 2 and harness.scheduler.captured == 4
    assert recovered == ["画面恢复正常，不再疑似黑屏或空帧"]


def test_nothing_is_reported_when_capture_never_failed():
    recovered: list[str] = []
    harness = Harness().feed(frame_image(1), frame_image(2))
    harness.scheduler._on_recovered = recovered.append
    harness.run()
    assert recovered == []


def test_frame_size_change_is_rejected_with_a_visible_reason():
    harness = Harness().feed(frame_image(1), frame_image(2, width=44), frame_image(3)).run()
    assert harness.sequences() == [1, 2]
    assert harness.scheduler.rejected == 1
    assert len(harness.errors) == 1 and "44x30" in harness.errors[0] and "已拒绝" in harness.errors[0]


def test_configured_expected_size_rejects_other_sizes_from_the_start():
    harness = Harness(expected_size=(100, 80)).feed(frame_image(1), frame_image(2, 100, 80)).run()
    assert [frame.image.shape[:2] for frame in harness.captured] == [(80, 100)]
    assert harness.scheduler.rejected == 1 and "预期 100x80" in harness.errors[0]


def test_invalid_image_is_rejected_and_does_not_become_the_size_baseline():
    harness = Harness().feed(np.zeros((10, 10), np.float32), None, frame_image()).run()
    assert harness.scheduler.rejected == 2, "格式错误的帧被拒绝"
    assert [(frame.image.shape[1], frame.image.shape[0]) for frame in harness.captured] == [(40, 30)], (
        "合格的第一帧才成为尺寸基准，之后的正常帧不应被误拒"
    )
    assert all("格式不合法" in message for message in harness.errors)


def test_blank_frames_are_published_but_flagged():
    harness = Harness().feed(np.zeros((30, 40, 3), np.uint8), frame_image()).run()
    assert len(harness.captured) == 2, "黑屏只是提示，不拒绝帧"
    assert harness.scheduler.blank_frames == 1
    assert len(harness.errors) == 1 and "黑屏" in harness.errors[0]
    assert "不会自动切换后端" in harness.errors[0]


def test_consecutive_blank_frames_are_hinted_without_flooding():
    black = np.zeros((30, 40, 3), np.uint8)
    harness = Harness().feed(*([black] * 120)).run()
    assert harness.scheduler.blank_frames == 120
    assert len(harness.errors) == 3, "第 1、50、100 帧各提示一次，不刷屏"
    assert all("黑屏" in message for message in harness.errors)
    assert "黑屏" in harness.scheduler.last_error, "没有再次提示的帧也保留最近一条提示"


def test_persistent_capture_failure_logs_a_traceback_only_when_reported(caplog):
    caplog.set_level(logging.ERROR, logger="screenshot_recognition")
    harness = Harness(interval=0.1)
    attempts = []

    def failing(hwnd, backend, area, **kwargs):
        attempts.append(1)
        if len(attempts) >= 100:
            harness.stop.set()
        raise CaptureError("Pillow 窗口截图失败")

    harness.scheduler._capture_fn = failing
    harness.run()
    records = [record for record in caplog.records if record.name == "screenshot_recognition.capture_scheduler"]
    assert len(records) == 3, "第 1、50、100 次各记录一次，不是每个采样周期一段堆栈"
    assert all(record.exc_info is not None and "hwnd=4321" in record.getMessage() for record in records)


def test_closed_mailbox_is_handled_without_error():
    harness = Harness().feed(frame_image(1), frame_image(2))
    harness.mailbox.close()
    harness.run()
    assert harness.scheduler.captured == 0 and harness.errors == []


def test_stop_during_wait_ends_the_loop():
    harness = Harness(interval=5.0).feed(frame_image(1))

    def wait_then_stop(delay: float) -> bool:
        harness.stop.set()
        return True

    harness.scheduler._wait = wait_then_stop
    harness.run()
    assert len(harness.capture_times) == 1


def test_shared_sequence_provider_is_used():
    sequences = iter(range(100, 200))
    harness = Harness().feed(frame_image(1), frame_image(2))
    harness.scheduler._next_sequence = lambda: next(sequences)
    harness.run()
    assert harness.sequences() == [100, 101]


@pytest.mark.parametrize(
    "pixels, blank",
    [
        (np.zeros((10, 10, 3), np.uint8), True),
        (np.full((10, 10, 3), 200, np.uint8), True),
        (np.full((10, 10, 3), (10, 200, 30), np.uint8), True),
        (np.pad(np.zeros((9, 9, 3), np.uint8), ((0, 1), (0, 1), (0, 0)), constant_values=7), False),
        (frame_image(3), False),
    ],
)
def test_is_blank(pixels, blank):
    assert is_blank(pixels) is blank
