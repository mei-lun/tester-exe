from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from screenshot_recognition.latest_frame import EventMailbox, LatestFrameBuffer
from screenshot_recognition.models import (
    Detection,
    Frame,
    InvalidImageError,
    RecognitionResult,
    validate_image,
)


def bgr(height=4, width=6, value=0):
    return np.full((height, width, 3), value, dtype=np.uint8)


class TestValidateImage:
    def test_accepts_hwc_uint8(self):
        assert validate_image(bgr(3, 5)) == (3, 5)

    @pytest.mark.parametrize(
        "image",
        [
            None,
            [[1, 2, 3]],
            np.zeros((4, 6), dtype=np.uint8),  # 缺少通道维
            np.zeros((4, 6, 4), dtype=np.uint8),  # 4 通道
            np.zeros((4, 6, 3), dtype=np.float32),  # dtype 错误
            np.zeros((0, 6, 3), dtype=np.uint8),  # 空图
            np.zeros((4, 0, 3), dtype=np.uint8),
        ],
    )
    def test_rejects_invalid(self, image):
        with pytest.raises(InvalidImageError):
            validate_image(image, what="帧")


class TestFrame:
    def test_create_copies_image_and_marks_read_only(self):
        source = bgr()
        frame = Frame.create(7, source, captured_at=12.5)
        source[0, 0] = 255
        assert frame.sequence == 7
        assert frame.captured_at == 12.5
        assert frame.image[0, 0, 0] == 0, "帧必须持有独立副本"
        assert frame.image.flags.writeable is False
        with pytest.raises(ValueError):
            frame.image[0, 0] = 1

    def test_create_rejects_invalid_image(self):
        with pytest.raises(InvalidImageError):
            Frame.create(1, np.zeros((2, 2), dtype=np.uint8))

    def test_create_stamps_monotonic_time_by_default(self):
        before = time.monotonic()
        frame = Frame.create(1, bgr())
        assert before <= frame.captured_at <= time.monotonic()


class TestDetection:
    def test_spec_example_shape(self):
        detection = Detection(
            category_id="confirm_button",
            category_name="确认按钮",
            score=0.93,
            bbox=(810, 612, 124, 38),
            template_id="tpl-6f0b",
        )
        assert detection.center == (872, 631)
        assert detection.to_dict() == {
            "category_id": "confirm_button",
            "category_name": "确认按钮",
            "score": 0.93,
            "bbox": [810, 612, 124, 38],
            "center": [872, 631],
            "template_id": "tpl-6f0b",
        }

    def test_center_rounds_down_for_odd_size(self):
        detection = Detection("a", "A", 1.0, (10, 11, 5, 7), "t")
        assert detection.center == (12, 14)


class TestRecognitionResult:
    def test_to_dict_matches_spec(self):
        detection = Detection("confirm_button", "确认按钮", 0.93, (810, 612, 124, 38), "tpl-6f0b")
        result = RecognitionResult(
            frame_sequence=1042,
            captured_at_monotonic=82741.382,
            processed_at_monotonic=82741.417,
            image_size=(1280, 720),
            processing_ms=35.1,
            detections=(detection,),
        )
        data = result.to_dict()
        assert list(data) == [
            "frame_sequence",
            "captured_at_monotonic",
            "processed_at_monotonic",
            "image_size",
            "processing_ms",
            "detections",
        ]
        assert data["frame_sequence"] == 1042
        assert data["image_size"] == [1280, 720]
        assert data["detections"][0]["bbox"] == [810, 612, 124, 38]
        assert data["detections"][0]["center"] == [872, 631]
        assert result.frame_age_ms == pytest.approx(35.0, abs=0.01)

    def test_no_hit_returns_empty_detections(self):
        result = RecognitionResult(1, 0.0, 0.0, (10, 10), 0.5, ())
        assert result.to_dict()["detections"] == []


class TestEventMailbox:
    def test_fifo_order_is_preserved(self):
        mailbox = EventMailbox()
        for value in (1, 2, 3):
            mailbox.publish(value)
        assert [mailbox.take_nowait(), mailbox.take_nowait(), mailbox.take_nowait()] == [1, 2, 3]
        assert mailbox.take_nowait() is None

    def test_drops_oldest_when_full(self):
        mailbox = EventMailbox(capacity=3)
        for value in range(1, 7):
            mailbox.publish(value)
        assert len(mailbox) == 3 and mailbox.dropped == 3
        assert [mailbox.take_nowait() for _ in range(3)] == [4, 5, 6]

    def test_latest_frame_buffer_replaces_pending_item(self):
        buffer = LatestFrameBuffer()
        buffer.publish("old")
        buffer.publish("new")
        assert buffer.take_nowait() == "new" and buffer.dropped == 1


class TestLatestFrameBuffer:
    def test_new_frame_replaces_unprocessed_frame(self):
        buffer = LatestFrameBuffer()
        assert buffer.publish("A") is True
        assert buffer.publish("B") is True
        assert buffer.take() == "B"
        assert buffer.dropped == 1
        assert buffer.published == 2

    def test_frame_in_processing_is_not_interrupted(self):
        buffer = LatestFrameBuffer()
        buffer.publish("A")
        assert buffer.take() == "A"  # 消费者已取走，开始处理
        assert buffer.publish("B") is True
        assert buffer.dropped == 0, "槽为空时放入新帧不计为丢弃"
        assert buffer.publish("C") is True
        assert buffer.dropped == 1
        assert buffer.take() == "C"

    def test_take_nowait_on_empty_returns_none(self):
        assert LatestFrameBuffer().take_nowait() is None

    def test_take_times_out_when_empty(self):
        start = time.monotonic()
        assert LatestFrameBuffer().take(timeout=0.05) is None
        assert time.monotonic() - start >= 0.04

    def test_close_wakes_waiting_consumer(self):
        buffer = LatestFrameBuffer()
        results = []
        consumer = threading.Thread(target=lambda: results.append(buffer.take()))
        consumer.start()
        time.sleep(0.1)
        buffer.publish("pending")
        buffer.close()
        consumer.join(timeout=2)
        assert results == [None], "关闭时丢弃待处理帧并唤醒消费者"
        assert buffer.publish("after") is False
        assert buffer.closed is True

    def test_pending_property(self):
        buffer = LatestFrameBuffer()
        assert buffer.pending is False
        buffer.publish(1)
        assert buffer.pending is True
        buffer.take()
        assert buffer.pending is False

    def test_fast_producer_slow_consumer_only_sees_latest(self):
        buffer = LatestFrameBuffer()
        seen = []
        lags = []  # 取到某帧时，排在它前面但已被丢弃的帧数
        published = [0]
        stop = threading.Event()

        def consumer():
            while not stop.is_set():
                item = buffer.take(timeout=0.05)
                if item is not None:
                    seen.append(item)
                    lags.append(published[0] - 1 - item)
                    time.sleep(0.05)

        worker = threading.Thread(target=consumer)
        worker.start()
        try:
            for value in range(200):
                buffer.publish(value)
                published[0] = value + 1
                time.sleep(0.001)
        finally:
            stop.set()
            worker.join(timeout=3)
        assert len(seen) < 50, "过载时旧帧被替换，不应逐帧积压"
        assert lags[-1] < 60, "消费者取到的应始终接近最新帧"
        still_pending = 1 if buffer.take_nowait() is not None else 0
        assert buffer.dropped + len(seen) + still_pending == 200


def test_counters_are_read_together_in_one_lock():
    buffer = LatestFrameBuffer()
    assert buffer.counters() == (0, 0, False)
    buffer.publish("a")
    assert buffer.counters() == (1, 0, True)
    buffer.publish("b")  # a 还没被取走：被替换
    assert buffer.counters() == (2, 1, True)
    buffer.take_nowait()
    assert buffer.counters() == (2, 1, False)
