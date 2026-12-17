"""识别服务：线程生命周期、运行时设置和结果交付。

- UI 线程调用 start/stop/set_interval_ms/reload_templates，并轮询结果；
- 采样线程按间隔采集窗口画面，发布到容量为 1 的最新帧缓冲；
- 识别线程串行消费最新帧并执行匹配，结果放入只保留最新项的结果槽。

采样和识别都不在 UI 线程执行；结果回调在识别线程里调用，必须快速返回。
"""
from __future__ import annotations

import enum
import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Callable

import numpy as np

from .capture_scheduler import CaptureScheduler, is_blank
from .config import AppConfig, parse_interval_ms, with_interval
from .latest_frame import EventMailbox, LatestFrameBuffer
from .matcher import Matcher
from .models import Frame, RecognitionResult
from .process_picker import WindowInfo, WindowTarget, list_windows_for_pid
from .template_store import TemplateProblem, TemplateStore
from .window_capture import capture

logger = logging.getLogger(__name__)


class State(enum.Enum):
    STOPPED = "已停止"
    RUNNING = "识别中"
    WINDOW_LOST = "目标窗口已失效，等待重新选择"


@dataclass(frozen=True)
class StatusEvent:
    level: str  # info / warning / error
    message: str
    at: float  # time.monotonic()
    # 问题已消除的消息（例如“采集已恢复”）：界面用它替换之前显示的错误或警告。
    clears_error: bool = False


@dataclass(frozen=True)
class RecognitionUpdate:
    """最新一帧的识别结果及对应的画面，供界面叠加检测框。"""

    result: RecognitionResult
    image: np.ndarray  # 只读
    text_reads: tuple = ()
    text_error: str | None = None


@dataclass(frozen=True)
class WindowLostEvent:
    """目标窗口失效：附带按 PID 重新枚举出的候选窗口，供用户重新选择。"""

    message: str
    candidates: tuple[WindowInfo, ...]


@dataclass(frozen=True)
class ServiceStats:
    """某一时刻的运行指标，供状态栏显示。"""

    state: State
    template_count: int
    published: int  # 放入缓冲的帧数
    processed: int  # 完成识别的帧数
    dropped: int  # 被新帧替换掉的待处理帧数
    rejected: int  # 因尺寸变化或格式不合法被拒绝的帧数
    capture_errors: int
    recognition_errors: int
    blank_frames: int
    last_frame_sequence: int
    configured_interval_ms: int
    measured_interval_ms: float | None  # 实测采样间隔
    capture_ms: float | None
    processing_ms: float | None
    frame_age_ms: float | None  # processed_at_monotonic - captured_at_monotonic
    detection_count: int
    last_error: str | None


class ServiceError(RuntimeError):
    """启动校验失败；problems 是模板库里发现的问题文件。"""

    def __init__(self, message: str, problems: tuple[TemplateProblem, ...] = ()) -> None:
        super().__init__(message)
        self.problems = problems


def _recognition_changed(old: AppConfig, new: AppConfig) -> bool:
    return old.recognition != new.recognition or old.capture.expected_size != new.capture.expected_size


class RecognitionService:
    """把模板库、匹配器和两个工作线程串起来。"""

    # 运行指标写进日志的最小间隔（秒）：默认日志只记录耗时、丢帧、帧年龄和匹配分数，不刷屏。
    METRICS_LOG_INTERVAL_S = 5.0

    def __init__(
        self,
        config: AppConfig,
        store: TemplateStore,
        *,
        capture_fn: Callable[..., np.ndarray] = capture,
        on_config_changed: Callable[[AppConfig], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.store = store
        self._capture_fn = capture_fn
        self._on_config_changed = on_config_changed
        self._clock = clock

        self.state = State.STOPPED
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._frames: LatestFrameBuffer[Frame] = LatestFrameBuffer()
        self._updates: LatestFrameBuffer[RecognitionUpdate] = LatestFrameBuffer()
        # 状态和窗口失效事件每条都要送到界面（日志里也要完整），所以用有界队列而不是只留最新。
        self._statuses: EventMailbox[StatusEvent] = EventMailbox()
        self._window_events: EventMailbox[WindowLostEvent] = EventMailbox()
        self._callbacks: list[Callable[[RecognitionResult], None]] = []

        self._matcher: Matcher | None = None
        self.text_recognizer = None
        self._template_count = 0
        self._recognition_thread: threading.Thread | None = None
        self._sampler_thread: threading.Thread | None = None
        self._scheduler: CaptureScheduler | None = None
        self._window: WindowTarget | None = None

        self._sequence = 0
        self._sequence_lock = threading.Lock()
        self._processed = 0
        self._recognition_errors = 0
        self._last_result: RecognitionResult | None = None
        self._last_image: np.ndarray | None = None
        self._last_captured: np.ndarray | None = None
        self._last_metrics_log = float("-inf")  # 只在识别线程里读写

    # ---------- 生命周期 ----------

    def start(self, window: WindowTarget | None = None) -> tuple[TemplateProblem, ...]:
        """校验模板并启动识别线程；给出 window 时同时开始采集。

        没有可用模板时抛 ServiceError，不进入识别状态；模板库里有损坏文件时照常启动，
        问题文件通过返回值和状态事件报告。
        """
        with self._lock:
            if self.state is not State.STOPPED:
                raise ServiceError("识别已经在运行，请先停止")
            library = self.store.load(
                default_threshold=self.config.recognition.default_threshold,
                expected_size=self.config.capture.expected_size,
            )
            matcher = self._build_matcher(library.templates)
            if not matcher.templates and not self.text_recognizer:
                raise ServiceError(
                    "模板库中没有可用的模板，请先在标注界面框选对象并保存模板。", library.problems
                )
            self._reset_session(matcher)
        self._report_library(library, matcher)
        if window is not None:
            self.attach_window(window)
        return library.problems

    def _build_matcher(self, templates) -> Matcher:
        return Matcher(
            templates,
            nms_iou_threshold=self.config.recognition.nms_iou_threshold,
            preserve_color=self.config.recognition.preserve_color,
        )

    def _reset_session(self, matcher: Matcher) -> None:
        self._processed = 0
        self._recognition_errors = 0
        self._last_result = None
        self._last_image = None
        self._last_captured = None
        self._last_metrics_log = float("-inf")  # 第一帧识别完就写一行指标
        self._matcher = matcher
        self._template_count = len(matcher.templates)
        self._stop_event = threading.Event()
        self._frames = LatestFrameBuffer()
        self._updates = LatestFrameBuffer()
        self._statuses = EventMailbox()
        self._window_events = EventMailbox()
        self.state = State.RUNNING
        self._recognition_thread = threading.Thread(
            target=self._recognition_loop, name="screenshot-recognition", daemon=True
        )
        self._recognition_thread.start()

    def attach_window(self, window: WindowTarget) -> None:
        """开始（或窗口失效后恢复）对目标窗口的采集。"""
        window.validate()  # 句柄失效或进程已更换时抛 WindowLostError
        with self._lock:
            if self.state is State.STOPPED:
                raise ServiceError("识别没有启动，无法开始采集")
            # WINDOW_LOST 只会由采样线程自己在退出前设置，所以即使旧线程还差几十微秒才结束，
            # 也允许直接换上新窗口；只有正常采集进行中才拒绝重复挂接。
            sampler_alive = self._sampler_thread is not None and self._sampler_thread.is_alive()
            if self.state is State.RUNNING and sampler_alive:
                raise ServiceError("已经在采集一个窗口；更换目标前请先停止识别")
            self._window = window
            self.state = State.RUNNING
            capture_config = self.config.capture
            scheduler = CaptureScheduler(
                target=window,
                backend=capture_config.backend,
                area=capture_config.area,
                interval_provider=lambda: self.config.capture.interval_ms / 1000.0,
                mailbox=self._frames,
                stop_event=self._stop_event,
                on_window_lost=self._on_window_lost,
                on_error=lambda message: self._publish("error", message),
                capture_fn=self._capture_fn,
                on_captured=self._on_captured,
                on_recovered=lambda message: self._publish("info", message, clears_error=True),
                next_sequence=self._allocate_sequence,
                expected_size=capture_config.expected_size,
                full_content=capture_config.print_window_full_content,
            )
            self._scheduler = scheduler
            self._sampler_thread = threading.Thread(
                target=scheduler.run, name="screenshot-capture", daemon=True
            )
            self._sampler_thread.start()
        self._publish(
            "info",
            f"开始采集 hwnd={window.hwnd} pid={window.pid}，后端 {self.config.capture.backend}/"
            f"{self.config.capture.area}，间隔 {self.config.capture.interval_ms}ms",
        )

    def stop(self, timeout: float = 5.0) -> list[str]:
        """通知线程退出并等待收尾；返回超时后仍未退出的线程名。不强制杀线程。"""
        with self._lock:
            if self.state is State.STOPPED:
                return []
            self.state = State.STOPPED
            sampler, recognition, scheduler = self._sampler_thread, self._recognition_thread, self._scheduler
            self._sampler_thread = None
            self._recognition_thread = None
            self._scheduler = None
            self._window = None
            self._stop_event.set()
        if scheduler is not None:
            scheduler.wake()
        self._frames.close()  # 丢弃待处理帧并唤醒识别线程
        stuck: list[str] = []
        for thread in (sampler, recognition):
            if thread is None:
                continue
            thread.join(timeout)
            if thread.is_alive():
                stuck.append(thread.name)
        if stuck:
            logger.error("停止时仍有线程未退出: %s", stuck)
            self._publish("error", f"停止时仍有线程未退出: {', '.join(stuck)}（可能在等待同步的截图调用）")
        else:
            self._publish("info", "识别已停止")
        return stuck

    @property
    def window(self) -> WindowTarget | None:
        return self._window

    # ---------- 运行时设置 ----------

    def set_interval_ms(self, value: int) -> None:
        """校验并更新采样间隔：立即影响后续采样周期，并写入配置文件。

        间隔无效时抛 ConfigError，当前设置不变。
        """
        interval = parse_interval_ms(value)
        with self._lock:
            self.config = with_interval(self.config, interval)
            scheduler = self._scheduler
        if scheduler is not None:
            scheduler.wake()  # 让等待中的采样线程按新间隔重新排期
        self._persist()

    def apply_config(self, new_config: AppConfig) -> tuple[TemplateProblem, ...]:
        """整体替换运行配置（设置对话框“应用”时调用）。识别参数从后续帧生效。"""
        with self._lock:
            old, self.config = self.config, new_config
            scheduler = self._scheduler
        if scheduler is not None and old.capture.interval_ms != new_config.capture.interval_ms:
            scheduler.wake()
        self._persist()
        if self.state is not State.STOPPED and _recognition_changed(old, new_config):
            return self.reload_templates()
        return ()

    def reload_templates(self) -> tuple[TemplateProblem, ...]:
        """模板库或识别参数变化后重新加载。

        正在识别的帧用旧的模板集处理完，之后的新帧使用新的模板集。
        没有有效模板时停止识别。
        """
        with self._lock:
            if self.state is State.STOPPED:
                return ()
            config = self.config
        library = self.store.load(
            default_threshold=config.recognition.default_threshold,
            expected_size=config.capture.expected_size,
        )
        if not library.templates and not self.text_recognizer:
            self._publish("error", "模板库中没有可用的模板，识别已停止。")
            self.stop()
            return library.problems
        matcher = self._build_matcher(library.templates)
        with self._lock:
            self._matcher = matcher
            self._template_count = len(matcher.templates)
        self._report_library(library, matcher)
        return library.problems

    def _report_library(self, library, matcher: Matcher) -> None:
        self._publish("info", f"已加载 {len(matcher.templates)} 张可用模板，{len(library.categories)} 个类别")
        if library.disabled_count:
            self._publish("warning", f"有 {library.disabled_count} 张模板属于已停用的类别，不参与匹配")
        for problem in library.problems:
            self._publish("warning", f"模板库问题: {problem}")
        for template_id, reason in matcher.skipped_templates.items():
            self._publish("warning", f"模板 {template_id} 已忽略: {reason}")

    def _persist(self) -> None:
        """写盘失败不回滚已生效的运行设置，但必须让用户知道文件没有更新。"""
        if self._on_config_changed is None:
            return
        try:
            self._on_config_changed(self.config)
        except Exception as exc:  # noqa: BLE001
            logger.exception("写入配置文件失败")
            self._publish("error", f"设置已在本次运行中生效，但写入配置文件失败: {exc}")

    # ---------- 帧与结果 ----------

    def _allocate_sequence(self) -> int:
        with self._sequence_lock:
            self._sequence += 1
            return self._sequence

    def submit_frame(self, image: np.ndarray, captured_at: float | None = None) -> bool:
        """内存帧入口：窗口采集线程使用，也便于测试直接注入样本。

        帧尺寸与配置的预期尺寸不符时拒绝并报告，返回 False。
        """
        expected = self.config.capture.expected_size
        if expected is not None and (image.shape[1], image.shape[0]) != expected:
            self._publish(
                "error",
                f"画面尺寸为 {image.shape[1]}x{image.shape[0]}，与配置的预期尺寸 "
                f"{expected[0]}x{expected[1]} 不符，已拒绝该帧",
            )
            return False
        frame = Frame.create(self._allocate_sequence(), image, captured_at)
        return self._frames.publish(frame)

    def on_result(self, callback: Callable[[RecognitionResult], None]) -> None:
        """注册结果消费者。回调在识别线程里调用，必须快速返回。"""
        with self._lock:
            self._callbacks.append(callback)

    def remove_callback(self, callback: Callable[[RecognitionResult], None]) -> None:
        with self._lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

    def take_update(self) -> RecognitionUpdate | None:
        """取走最新结果；界面忙时旧结果被新结果替换，不会积压。"""
        return self._updates.take_nowait()

    def take_status(self) -> StatusEvent | None:
        """取最早一条未处理的状态消息（先进先出）。"""
        return self._statuses.take_nowait()

    def take_window_lost(self) -> WindowLostEvent | None:
        return self._window_events.take_nowait()

    def latest_image(self) -> np.ndarray | None:
        """最近采集到（或最近识别过）的一帧，只读；用于“冻结最新帧”再标注。"""
        return self._last_captured if self._last_captured is not None else self._last_image

    def stats(self) -> ServiceStats:
        with self._lock:
            scheduler = self._scheduler
            result = self._last_result
            published, dropped, _pending = self._frames.counters()  # 两个计数在锁内一起读，保证相互一致
            return ServiceStats(
                state=self.state,
                template_count=self._template_count,
                published=published,
                processed=self._processed,
                dropped=dropped,
                rejected=scheduler.rejected if scheduler is not None else 0,
                capture_errors=scheduler.errors if scheduler is not None else 0,
                recognition_errors=self._recognition_errors,
                blank_frames=scheduler.blank_frames if scheduler is not None else 0,
                last_frame_sequence=result.frame_sequence if result else 0,
                configured_interval_ms=self.config.capture.interval_ms,
                measured_interval_ms=scheduler.last_interval_ms if scheduler is not None else None,
                capture_ms=scheduler.last_capture_ms if scheduler is not None else None,
                processing_ms=result.processing_ms if result else None,
                frame_age_ms=result.frame_age_ms if result else None,
                detection_count=len(result.detections) if result else 0,
                last_error=scheduler.last_error if scheduler is not None else None,
            )

    # ---------- 工作线程 ----------

    def _publish(self, level: str, message: str, *, clears_error: bool = False) -> None:
        log = logger.info if level == "info" else logger.warning if level == "warning" else logger.error
        log("%s", message)
        self._statuses.publish(StatusEvent(level, message, self._clock(), clears_error))

    def _on_captured(self, frame: Frame) -> None:
        with self._lock:
            self._last_captured = frame.image

    def _on_window_lost(self, message: str) -> None:
        """采样线程发现窗口失效：暂停采集、重新枚举候选窗口并提示用户重新选择。"""
        with self._lock:
            if self.state is State.STOPPED:
                return
            self.state = State.WINDOW_LOST
            window = self._window
        candidates: list[WindowInfo] = []
        if window is not None:
            try:
                candidates = list_windows_for_pid(window.pid)
            except Exception:  # noqa: BLE001 - 枚举失败不掩盖窗口失效这一事实
                logger.exception("重新枚举窗口失败 pid=%s", window.pid)
        if window is not None and not candidates:
            message += "（目标进程已退出或没有可见的顶层窗口）"
        elif candidates:
            names = "、".join(info.display_title for info in candidates)
            message += f"（重新枚举到 {len(candidates)} 个候选窗口: {names}）"
        self._window_events.publish(WindowLostEvent(message, tuple(candidates)))
        self._publish("error", f"{message}。采集已暂停，请重新选择目标窗口。")

    def _recognition_loop(self) -> None:
        while not self._stop_event.is_set():
            frame = self._frames.take()
            if frame is None:  # 缓冲已关闭
                return
            with self._lock:
                matcher = self._matcher
            if matcher is None:
                continue
            reads, text_error = (), None
            try:
                result = matcher.detect(frame)
            except Exception as exc:  # noqa: BLE001 - 错误不得无声杀死工作线程
                with self._lock:
                    self._recognition_errors += 1
                logger.exception("识别失败 frame=%s", frame.sequence)
                self._publish("error", f"识别异常（帧 {frame.sequence}）: {exc}")
                continue
            recognizer = self.text_recognizer
            if recognizer is not None:
                if not is_blank(frame.image):
                    try:
                        reads, detections = recognizer.detect(frame.image)
                        finished = time.monotonic()
                        result = replace(result, detections=result.detections + detections,
                                         processed_at_monotonic=finished,
                                         processing_ms=result.processing_ms + (finished - result.processed_at_monotonic) * 1000)
                    except Exception as exc:
                        text_error = str(exc) or type(exc).__name__
            with self._lock:
                self._processed += 1
                self._last_result = result
                self._last_image = frame.image
                callbacks = list(self._callbacks)
            self._updates.publish(RecognitionUpdate(result, frame.image, reads, text_error))
            for callback in callbacks:
                try:
                    callback(result)
                except Exception:  # noqa: BLE001 - 消费者的异常不应影响识别线程
                    logger.exception("结果回调出错 frame=%s", frame.sequence)
            self._log_metrics_if_due(result)

    def _log_metrics_if_due(self, result: RecognitionResult) -> None:
        """定期把运行指标写进日志：时间由日志格式给出，另含 PID、HWND、帧序号、后端，
        以及耗时、丢帧、帧年龄和各类别的匹配分数；不含截图内容。"""
        now = self._clock()
        if now - self._last_metrics_log < self.METRICS_LOG_INTERVAL_S:
            return
        self._last_metrics_log = now
        stats = self.stats()
        window = self._window
        target = f"pid={window.pid} hwnd={window.hwnd}" if window is not None else "无目标窗口"
        width, height = result.image_size  # (width, height)
        logger.info(
            "帧 %s %s %s/%s %dx%d 采集 %s 识别 %.1fms 帧龄 %s 实测间隔 %s 丢弃 %d 拒绝 %d "
            "采集错误 %d 识别错误 %d 命中 %d%s%s",
            result.frame_sequence,
            target,
            self.config.capture.backend,
            self.config.capture.area,
            width,
            height,
            _format_ms(stats.capture_ms),
            result.processing_ms,
            _format_ms(result.frame_age_ms),
            _format_ms(stats.measured_interval_ms),
            stats.dropped,
            stats.rejected,
            stats.capture_errors,
            stats.recognition_errors,
            len(result.detections),
            _format_scores(result),
            f" 最近错误: {stats.last_error}" if stats.last_error else "",
        )


def _format_ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}ms"


def _format_scores(result: RecognitionResult) -> str:
    """把一帧的检测结果压缩成“类别 最高分×数量”，例如“敌人 1.000×3，道具 0.912×1”。"""
    if not result.detections:
        return ""
    order: list[str] = []
    best: dict[str, float] = {}
    count: dict[str, int] = {}
    for detection in result.detections:
        name = detection.category_name
        if name not in best:
            order.append(name)
            best[name] = detection.score
            count[name] = 0
        best[name] = max(best[name], detection.score)
        count[name] += 1
    return "（" + "，".join(f"{name} {best[name]:.3f}×{count[name]}" for name in order) + "）"
