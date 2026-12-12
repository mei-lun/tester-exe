"""后台截图线程。Tk 的控件只在界面线程里碰，这里只产出纯数据。"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass

import pythoncom

import comhost


@dataclass(frozen=True)
class Frame:
    """一帧画面：自上而下的 BGR 字节，每行 stride 字节（补齐到 4 的倍数）。rect 是它在屏幕上的位置。"""

    pixels: bytes
    width: int
    height: int
    stride: int
    rect: tuple[int, int, int, int]
    backend: str
    area: str
    captured_at: float  # time.monotonic()


@dataclass(frozen=True)
class Settings:
    handle: int
    pid: int
    backend: str
    area: str


class CaptureWorker(threading.Thread):
    """按固定间隔截目标窗口，只保留最新的一帧；没有任务时就休息。

    截图是同步调用：目标窗口卡住时 PrintWindow 会一直等它，所以放在后台线程里做，界面不会被拖住。
    COM 对象不能跨线程直接用，线程自己建一个 WindowCapture 对象、自己核对目标。
    出错时把说明放进 errors 队列并停下来（窗口关了、被隐藏了，再截也是一样的结果）。
    """

    def __init__(self) -> None:
        super().__init__(name="workbench-capture", daemon=True)
        self.errors: queue.Queue[tuple[str, int | None]] = queue.Queue()
        self._lock = threading.Lock()
        self._settings: Settings | None = None
        self._interval = 0.1
        self._single = False
        self._latest: Frame | None = None
        self._sequence = 0
        self._stop = threading.Event()
        self._wake = threading.Event()

    # ---- 界面线程调用 ----

    def start_continuous(self, settings: Settings, interval: float) -> None:
        with self._lock:
            self._settings = settings
            self._interval = max(0.01, interval)
            self._single = False
        self._wake.set()

    def capture_once(self, settings: Settings) -> None:
        with self._lock:
            self._settings = settings
            self._single = True
        self._wake.set()

    def cancel(self) -> None:
        with self._lock:
            self._settings = None
        self._wake.set()

    def take_latest(self) -> tuple[Frame, int] | None:
        """最新的一帧和它的序号；界面线程记住序号，只有变了才重画。"""
        with self._lock:
            return (self._latest, self._sequence) if self._latest is not None else None

    def stop(self, timeout: float = 3.0) -> bool:
        self._stop.set()
        self._wake.set()
        self.join(timeout)
        return not self.is_alive()

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._settings is not None

    # ---- 线程体 ----

    def run(self) -> None:
        pythoncom.CoInitialize()
        try:
            capture = comhost.capture_object()
            target = None
            target_key = None
            while not self._stop.is_set():
                with self._lock:
                    settings, interval, single = self._settings, self._interval, self._single
                if settings is None:
                    self._wake.wait(0.2)
                    self._wake.clear()
                    continue
                started = time.monotonic()
                try:
                    key = (settings.handle, settings.pid)
                    if key != target_key:
                        target = comhost.invoke("核对目标窗口", capture.CreateTarget, settings.handle, settings.pid)
                        target_key = key
                    comhost.invoke("核对目标窗口", target.Validate)
                    frame = comhost.invoke(
                        "截图", capture.Capture, settings.handle, settings.backend, settings.area, settings.pid, True
                    )
                    captured = Frame(
                        pixels=frame.Pixels,
                        width=frame.Width,
                        height=frame.Height,
                        stride=frame.Stride,
                        rect=(frame.Left, frame.Top, frame.Right, frame.Bottom),
                        backend=frame.Backend,
                        area=frame.Area,
                        captured_at=time.monotonic(),
                    )
                except comhost.ComponentError as error:
                    with self._lock:
                        self._settings = None
                    self.errors.put((error.text, error.code))
                    continue
                with self._lock:
                    self._latest = captured
                    self._sequence += 1
                    if single:
                        self._settings = None
                remaining = interval - (time.monotonic() - started)
                if remaining > 0:
                    self._wake.wait(remaining)
                    self._wake.clear()
        except comhost.ComponentError as error:  # 连组件都建不出来
            self.errors.put((error.text, error.code))
        finally:
            pythoncom.CoUninitialize()
