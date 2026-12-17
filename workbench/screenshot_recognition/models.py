"""线程间传递的帧与识别结果数据结构。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

# bbox 统一为 (x, y, width, height)，原点是实际捕获图像的左上角，单位为像素。
Bbox = tuple[int, int, int, int]


class InvalidImageError(ValueError):
    """图像不是 H×W×3、uint8 的数组，或宽高为零。"""


def validate_image(image: object, *, what: str = "图像") -> tuple[int, int]:
    """校验图像契约（H×W×3、uint8、非空），返回 (height, width)。"""
    if not isinstance(image, np.ndarray):
        raise InvalidImageError(f"{what}必须是 numpy.ndarray")
    if image.ndim != 3 or image.shape[2] != 3:
        raise InvalidImageError(f"{what}必须为 H×W×3，实际 shape={image.shape}")
    if image.dtype != np.uint8:
        raise InvalidImageError(f"{what}必须为 uint8，实际 dtype={image.dtype}")
    height, width = image.shape[:2]
    if height <= 0 or width <= 0:
        raise InvalidImageError(f"{what}宽高必须大于 0，实际 shape={image.shape}")
    return height, width


@dataclass(frozen=True)
class Frame:
    """一帧截图。

    image 为 BGR、发布后只读；captured_at 是 time.monotonic() 秒。
    """

    sequence: int
    captured_at: float
    image: np.ndarray

    @classmethod
    def create(
        cls, sequence: int, image: np.ndarray, captured_at: float | None = None
    ) -> "Frame":
        """校验并复制图像后构造帧，避免后端复用缓冲区时识别线程读到变化中的画面。"""
        validate_image(image, what="帧")
        copy = np.array(image, dtype=np.uint8, copy=True, order="C")
        copy.flags.writeable = False
        return cls(
            sequence=sequence,
            captured_at=time.monotonic() if captured_at is None else captured_at,
            image=copy,
        )


@dataclass(frozen=True)
class Detection:
    """模板命中时 score 是相似度。OCR 文本命中用 1.0 标记，表示已通过文本规则。"""

    category_id: str
    category_name: str
    score: float
    bbox: Bbox
    template_id: str
    recognized_text: str | None = None

    @property
    def center(self) -> tuple[int, int]:
        x, y, width, height = self.bbox
        return x + width // 2, y + height // 2

    def to_dict(self) -> dict[str, Any]:
        x, y, width, height = self.bbox
        center_x, center_y = self.center
        data = {
            "category_id": self.category_id,
            "category_name": self.category_name,
            "score": round(self.score, 4),
            "bbox": [x, y, width, height],
            "center": [center_x, center_y],
            "template_id": self.template_id,
        }
        if self.recognized_text is not None:
            data.update(source="ocr", text=self.recognized_text)
        return data


@dataclass(frozen=True)
class RecognitionResult:
    """一帧的识别结果；无命中时 detections 为空元组。"""

    frame_sequence: int
    captured_at_monotonic: float
    processed_at_monotonic: float
    image_size: tuple[int, int]  # (width, height)
    processing_ms: float
    detections: tuple[Detection, ...]
    # 每类的候选数、保留框数和最高分（CategoryStat），用于校准和排错，不进入 to_dict()。
    category_stats: dict[str, Any] = field(default_factory=dict)

    @property
    def frame_age_ms(self) -> float:
        """结果帧年龄：processed_at_monotonic - captured_at_monotonic。"""
        return max(0.0, (self.processed_at_monotonic - self.captured_at_monotonic) * 1000.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_sequence": self.frame_sequence,
            "captured_at_monotonic": round(self.captured_at_monotonic, 6),
            "processed_at_monotonic": round(self.processed_at_monotonic, 6),
            "image_size": [self.image_size[0], self.image_size[1]],
            "processing_ms": round(self.processing_ms, 3),
            "detections": [detection.to_dict() for detection in self.detections],
        }
