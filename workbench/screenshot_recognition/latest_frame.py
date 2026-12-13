"""线程间传递的缓冲区。

- LatestFrameBuffer：容量为 1 的最新帧缓冲，新帧替换尚未处理的旧帧。
- EventMailbox：有界事件队列，装满时丢弃最旧的事件。
"""
from __future__ import annotations

import queue
import threading
from typing import Generic, TypeVar

T = TypeVar("T")


class LatestFrameBuffer(Generic[T]):
    """Condition 保护的单槽缓冲，单生产者、单消费者。

    - 槽为空时放入新帧；槽中已有未处理帧时丢弃旧帧再放入新帧，并累加 dropped。
    - 消费者取走帧后开始处理，期间到达的新帧留在槽中等待，不打断正在处理的帧。
    - close() 丢弃待处理帧并唤醒等待中的消费者；关闭后 publish() 返回 False。
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._item: T | None = None
        self._closed = False
        self.dropped = 0  # 被新帧替换掉的待处理帧数量
        self.published = 0  # 成功放入槽的帧数量（含之后被替换的）

    def publish(self, item: T) -> bool:
        with self._condition:
            if self._closed:
                return False
            if self._item is not None:
                self.dropped += 1
            self._item = item
            self.published += 1
            self._condition.notify()
            return True

    def take(self, timeout: float | None = None) -> T | None:
        """取出并清空槽；槽为空时阻塞等待新帧或关闭。timeout 秒内没有新帧返回 None。"""
        with self._condition:
            self._condition.wait_for(
                lambda: self._item is not None or self._closed, timeout
            )
            item, self._item = self._item, None
            return item

    def take_nowait(self) -> T | None:
        with self._condition:
            item, self._item = self._item, None
            return item

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._item = None
            self._condition.notify_all()

    def counters(self) -> tuple[int, int, bool]:
        """在锁内一次性读出 (published, dropped, 槽中是否有待处理帧)。

        两个计数由采样线程更新；界面线程分开读两个属性时，可能读到“一个已更新、另一个还没有”的瞬间。
        """
        with self._condition:
            return self.published, self.dropped, self._item is not None

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def pending(self) -> bool:
        """槽中是否有尚未取走的帧。"""
        return self._item is not None


class EventMailbox(Generic[T]):
    """有界事件队列：先进先出，装满时丢弃最旧的事件，为最新的事件留出位置。

    用于状态消息这类“每条都值得看、但不允许无限积压”的事件。
    """

    def __init__(self, capacity: int = 200) -> None:
        self._queue: queue.Queue = queue.Queue(maxsize=capacity)
        self.dropped = 0

    def publish(self, item: T) -> None:
        while True:
            try:
                self._queue.put_nowait(item)
                return
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self.dropped += 1
                except queue.Empty:  # pragma: no cover - 仅在并发取空时出现
                    pass

    def take_nowait(self) -> T | None:
        try:
            return self._queue.get_nowait()
        except queue.Empty:
            return None

    def __len__(self) -> int:
        return self._queue.qsize()
