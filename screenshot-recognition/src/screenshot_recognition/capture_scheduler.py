"""可调采样线程：按配置的间隔采集窗口画面，发布到容量为 1 的最新帧缓冲。

采样线程只负责产生帧；识别由消费该缓冲的识别线程完成。
每轮都重新读取采样间隔，所以运行中修改间隔不需要重启。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

import numpy as np

from .latest_frame import LatestFrameBuffer
from .models import Frame, InvalidImageError, validate_image
from .process_picker import WindowLostError, WindowTarget
from .window_capture import capture

logger = logging.getLogger(__name__)


def is_blank(image: np.ndarray) -> bool:
    """疑似黑屏/空帧：整幅全黑，或整幅只有一个颜色。

    游戏画面本身可能就是暗场，所以这只是一个提示，不作为拒绝帧或切换后端的依据。
    """
    if int(image.max()) == 0:
        return True
    low = image.min(axis=(0, 1))
    high = image.max(axis=(0, 1))
    return bool(np.all(high == low))


class _Throttle:
    """同一条提示连续出现时按次数节流：第一次放行，之后每 every 次放行一次。

    用 key 区分“同一条提示”，与消息文字无关（消息里可能带帧序号，每帧都不同）。
    """

    def __init__(self, every: int) -> None:
        self.every = every
        self.key: str | None = None
        self.count = 0

    def allow(self, key: str) -> bool:
        if key != self.key:
            self.key = key
            self.count = 1
            return True
        self.count += 1
        return self.count % self.every == 0

    def reset(self) -> None:
        self.key = None
        self.count = 0


class CaptureScheduler:
    """按固定周期采集一个窗口。

    clock 和 wait 可以注入：wait 等待最多 delay 秒，期间被唤醒则返回 True。
    生产环境用 threading.Event.wait，测试用虚拟时钟。
    """

    # 连续相同的错误每出现这么多次才向界面再提示一次，避免日志被刷屏。
    ERROR_REPEAT_EVERY = 50

    def __init__(
        self,
        *,
        target: WindowTarget,
        backend: str,
        area: str,
        interval_provider: Callable[[], float],
        mailbox: LatestFrameBuffer,
        stop_event: threading.Event,
        on_window_lost: Callable[[str], None],
        on_error: Callable[[str], None],
        capture_fn: Callable[..., np.ndarray] = capture,
        on_captured: Callable[[Frame], None] | None = None,
        on_recovered: Callable[[str], None] | None = None,
        next_sequence: Callable[[], int] | None = None,
        expected_size: tuple[int, int] | None = None,
        full_content: bool = True,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        self._target = target
        self._backend = backend
        self._area = area
        self._interval_provider = interval_provider
        self._mailbox = mailbox
        self._stop_event = stop_event
        self._on_window_lost = on_window_lost
        self._on_error = on_error
        self._capture_fn = capture_fn
        self._on_captured = on_captured
        self._on_recovered = on_recovered
        self._expected_size = expected_size
        self._full_content = full_content
        self._clock = clock
        self._wake = threading.Event()
        self._wait = wait if wait is not None else self._wake.wait

        # 帧序号用来诊断丢帧。窗口采样和外部注入帧可能交替出现，所以序号由服务统一分配；
        # 单独使用采样器时退化为本地递增。
        self._next_sequence = next_sequence
        self._sequence = 0
        self._learned_size: tuple[int, int] | None = None
        self._last_capture_at: float | None = None
        # 截图/校验错误在采集成功后算恢复，节流状态清零；
        # 疑似黑屏的帧本身是采集成功的帧，所以单独节流，持续黑屏时不会每帧提示一次。
        self._error_throttle = _Throttle(self.ERROR_REPEAT_EVERY)
        self._blank_throttle = _Throttle(self.ERROR_REPEAT_EVERY)

        # 统计信息（由界面线程读取）
        self.captured = 0
        self.errors = 0
        self.rejected = 0
        self.blank_frames = 0
        self.last_error: str | None = None
        self.last_capture_ms: float | None = None
        self.last_interval_ms: float | None = None
        self.last_frame_size: tuple[int, int] | None = None

    def wake(self) -> None:
        """提前唤醒等待中的采样线程，让新设置的间隔立即参与排期。"""
        self._wake.set()

    @property
    def interval_seconds(self) -> float:
        return self._interval_provider()

    def run(self) -> None:
        """采样主循环；窗口失效时退出，其余错误都在下一个周期重试。"""
        started = self._clock()
        next_tick = started  # 启动后立即采集第一帧
        last_tick: float | None = None
        while not self._stop_event.is_set():
            now = self._clock()
            delay = max(0.0, next_tick - now)
            if delay > 0:
                if self._wait(delay):
                    self._wake.clear()
                    if self._stop_event.is_set():
                        break
                    # 等待期间设置可能变了：以最近一次采集时刻为基准重新排期，
                    # 新间隔从下一个采样周期生效，已经过去很久也不会连续补采。
                    last_tick = last_tick if last_tick is not None else started
                    next_tick = last_tick + self._interval_provider()
                    continue
            last_tick = self._clock()
            if not self._tick(last_tick):
                return
            interval = self._interval_provider()
            next_tick = last_tick + interval
            now = self._clock()
            if next_tick <= now:
                # 截图耗时超过间隔：实际采样周期自然变长，跳过错过的周期，避免随后突发采集。
                next_tick = now + interval

    def _tick(self, now: float) -> bool:
        """采集一帧。返回 False 表示目标窗口已失效，调用方应结束循环。"""
        try:
            self._target.validate()
            started = self._clock()
            image = self._capture_fn(
                self._target.hwnd,
                self._backend,
                self._area,
                expected_pid=self._target.pid,
                full_content=self._full_content,
            )
            self.last_capture_ms = (self._clock() - started) * 1000.0
        except WindowLostError as exc:
            logger.warning("目标窗口失效，停止采集: %s", exc)
            self.last_error = f"目标窗口已失效: {exc}"
            self._on_window_lost(str(exc))
            return False
        except Exception as exc:  # noqa: BLE001 - 任何截图错误都不能杀死采样线程
            self.errors += 1
            message = f"截图失败: {exc}"
            self.last_error = message
            if self._error_throttle.allow(f"capture:{exc}"):
                # 只在第一次出现（以及之后每 ERROR_REPEAT_EVERY 次）记录：持续性错误
                # （例如窗口一直不可截取）不会每个采样周期都往日志里写一段堆栈。
                logger.error(
                    "截图失败 hwnd=%s backend=%s area=%s",
                    self._target.hwnd, self._backend, self._area, exc_info=exc,
                )
                self._on_error(message)
            return True
        self._accept(image, now)
        return True

    def _accept(self, image: np.ndarray, now: float) -> None:
        try:
            height, width = validate_image(image, what="截图")
        except InvalidImageError as exc:
            # 先校验格式：不合格的第一帧不能成为尺寸基准，否则之后正常的帧都会被拒绝。
            self.rejected += 1
            self._report("format", f"截图格式不合法，已拒绝该帧: {exc}")
            return
        if self._expected_size is None and self._learned_size is None:
            # 配置里没有预期尺寸时，以本次运行第一张合格画面的尺寸为基准。
            self._learned_size = (int(width), int(height))
            logger.info("画面尺寸基准设为 %dx%d", width, height)
        expected = self._expected_size or self._learned_size
        if (int(width), int(height)) != expected:
            self.rejected += 1
            self._report(
                f"size:{width}x{height}",
                f"画面尺寸变为 {width}x{height}（预期 {expected[0]}x{expected[1]}），已拒绝该帧"
                f"（已成功采集 {self.captured} 帧）。请恢复窗口尺寸，或在识别设置中更新预期尺寸。",
            )
            return
        if self._next_sequence is not None:
            sequence = self._next_sequence()
        else:
            self._sequence += 1
            sequence = self._sequence
        frame = Frame.create(sequence, image, captured_at=now)  # 格式已校验，这里不会再抛
        if not self._mailbox.publish(frame):
            return  # 缓冲已关闭
        self.captured += 1
        self.last_frame_size = (int(width), int(height))
        if self._last_capture_at is not None:
            self.last_interval_ms = (now - self._last_capture_at) * 1000.0
        self._last_capture_at = now
        had_error = self._error_throttle.key is not None
        had_blank = self._blank_throttle.key is not None
        self._error_throttle.reset()
        self.last_error = None  # 采集恢复正常后，界面上不再显示旧的采集错误
        if is_blank(image):
            self.blank_frames += 1
            self._report(
                "blank",
                f"帧 {sequence} 截图疑似黑屏或空帧。请用“预览捕获”确认画面；程序不会自动切换后端。",
                throttle=self._blank_throttle,
            )
        else:
            self._blank_throttle.reset()
            if had_blank:
                self._notify_recovered("画面恢复正常，不再疑似黑屏或空帧")
        if had_error:
            self._notify_recovered("采集已恢复")
        if self._on_captured is not None:
            self._on_captured(frame)

    def _notify_recovered(self, message: str) -> None:
        """出错或疑似黑屏之后第一次拿到正常画面：让用户知道问题已经过去。"""
        logger.info("%s hwnd=%s backend=%s area=%s", message, self._target.hwnd, self._backend, self._area)
        if self._on_recovered is not None:
            self._on_recovered(message)

    def _report(self, key: str, message: str, *, throttle: _Throttle | None = None) -> None:
        """记住最近一条提示，并在节流允许时上报给界面（默认用截图错误的节流器）。"""
        throttle = self._error_throttle if throttle is None else throttle
        self.last_error = message
        if throttle.allow(key):
            self._on_error(message)
