"""合成场景：确定性地生成带纹理的背景、精灵和带真值的整幅画面。

用于离线验证匹配器、做耗时基准，以及给合成目标窗口提供画面。
所有函数都由种子决定：同样的参数得到逐像素相同的结果。

坐标与颜色约定和主程序一致：图像是 H×W×3、uint8、BGR；框为 (x, y, width, height)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable
import math

import cv2
import numpy as np

BASE_SIZE = (960, 540)  # 精灵的默认位置按这个尺寸设计，其他尺寸按比例缩放

# 每个精灵是一组图元：(绘制函数, 参数, 颜色, 线宽)。线宽 -1 表示填充。
# 同一组图元分别用颜色和白图画一遍，白图就是精灵的不透明掩码。
WHITE, BLACK = (255, 255, 255), (0, 0, 0)


def _circle(center, radius, color, thickness=-1):
    return ("circle", (center, radius), color, thickness)


def _ellipse(center, axes, color, thickness=-1):
    return ("ellipse", (center, axes, 0, 0, 360), color, thickness)


def _rect(pt1, pt2, color, thickness=-1):
    return ("rectangle", (pt1, pt2), color, thickness)


def _polygon(points, color, thickness=-1):
    return ("fillPoly", (np.array([points], dtype=np.int32),), color, thickness)


def _text(text, org, color, scale=0.6):
    return ("putText", (text, org, cv2.FONT_HERSHEY_SIMPLEX, scale), color, 2)


def _enemy_body() -> list:
    return [
        _circle((22, 22), 20, (59, 69, 226)),
        _circle((22, 22), 20, (26, 31, 122), 3),
        _ellipse((22, 6), (13, 12), (42, 50, 184)),
        _ellipse((22, 6), (13, 12), (26, 31, 122), 1),
    ]


def _enemy_pose_0() -> list:
    return _enemy_body() + [
        _circle((17, 9), 5, WHITE),
        _circle((27, 9), 5, WHITE),
        _circle((15, 11), 2, BLACK),
        _circle((25, 11), 2, BLACK),
    ]


def _enemy_pose_1() -> list:
    """攻击姿态：眼睛眯起，嘴部不同。"""
    return _enemy_body() + [
        _rect((12, 7), (20, 10), WHITE),
        _rect((24, 7), (32, 10), WHITE),
        _rect((15, 7), (17, 10), BLACK),
        _rect((27, 7), (29, 10), BLACK),
        ("polyline", (np.array([[15, 17], [22, 21], [29, 17]], dtype=np.int32),), BLACK, 2),
    ]


def _hero() -> list:
    return [
        _rect((1, 1), (42, 42), (226, 125, 59)),
        _rect((1, 1), (42, 42), (29, 63, 128), 3),
        _rect((12, 12), (31, 31), (255, 192, 143)),
        _rect((12, 12), (31, 31), (29, 63, 128), 2),
        _rect((18, 18), (25, 25), (29, 63, 128)),
    ]


def _button(fill, outline, text) -> list:
    return [
        _rect((2, 2), (121, 35), fill),
        _rect((2, 2), (121, 35), outline, 3),
        _text(text, (34, 27), WHITE, 0.9),
    ]


def _confirm() -> list:
    return _button((79, 168, 47), (48, 107, 26), "OK")


def _cancel() -> list:
    return _button((63, 63, 210), (31, 31, 122), "NO")


def _item() -> list:
    return [
        _polygon([(14, 1), (27, 14), (14, 27), (1, 14)], (68, 199, 242)),
        ("polylines", (np.array([[(14, 1), (27, 14), (14, 27), (1, 14)]], dtype=np.int32),), (18, 109, 138), 2),
        _circle((14, 14), 5, (176, 243, 255)),
    ]


def _portal() -> list:
    return [
        _circle((30, 30), 26, (225, 75, 164), 6),
        _circle((30, 30), 17, (255, 184, 227), 2),
    ]


@dataclass(frozen=True)
class Sprite:
    name: str
    image: np.ndarray  # BGR
    mask: np.ndarray  # uint8，255 表示精灵占用的像素

    @property
    def width(self) -> int:
        return self.image.shape[1]

    @property
    def height(self) -> int:
        return self.image.shape[0]


@dataclass(frozen=True)
class Placement:
    """精灵在画面中的位置：左上角 (x, y)。"""

    sprite: str
    x: int
    y: int
    label: str | None = None  # 真值类别；None 表示与精灵名相同


# 精灵名 -> (图元, 宽, 高)。enemy_attack 与 enemy 归入同一类别的不同姿态。
_SPRITE_SPECS: dict[str, tuple[list, int, int]] = {
    "enemy": (_enemy_pose_0(), 44, 44),
    "enemy_attack": (_enemy_pose_1(), 44, 44),
    "hero": (_hero(), 44, 44),
    "confirm_button": (_confirm(), 124, 38),
    "cancel_button": (_cancel(), 124, 38),
    "item": (_item(), 28, 28),
    "portal": (_portal(), 60, 60),
}

# 精灵所属的类别
CATEGORIES: dict[str, str] = {
    "enemy": "enemy",
    "enemy_attack": "enemy",
    "hero": "hero",
    "confirm_button": "confirm_button",
    "cancel_button": "cancel_button",
    "item": "item",
    "portal": "portal",
}

_cache: dict[str, Sprite] = {}


def make_sprite(name: str) -> Sprite:
    """按名称生成精灵（结果会被缓存，返回的数组不要修改）。"""
    if name in _cache:
        return _cache[name]
    primitives, width, height = _SPRITE_SPECS[name]
    color_canvas = np.zeros((height, width, 3), dtype=np.uint8)
    mask_canvas = np.zeros((height, width), dtype=np.uint8)
    for kind, args, color, thickness in primitives:
        _paint(cv2, kind, color_canvas, args, color, thickness)
        _paint(cv2, kind, mask_canvas, args, 255, thickness)
    sprite = Sprite(name=name, image=color_canvas, mask=mask_canvas)
    _cache[name] = sprite
    return sprite


def _paint(module, kind: str, canvas: np.ndarray, args: tuple, color, thickness: int) -> None:
    line_type = cv2.LINE_AA
    if kind == "putText":
        text, org, font_face, scale = args
        cv2.putText(canvas, text, org, font_face, scale, color, thickness, line_type)
    elif kind == "fillPoly":
        (points,) = args
        cv2.fillPoly(canvas, points, color, line_type, 0)
    elif kind == "polylines":
        (points,) = args
        cv2.polylines(canvas, points, True, color, thickness, line_type, 0)
    elif kind == "polyline":
        (points,) = args
        cv2.polylines(canvas, points, False, color, thickness, line_type, 0)
    elif kind == "circle":
        center, radius = args
        cv2.circle(canvas, center, radius, color, thickness, line_type)
    elif kind == "ellipse":
        center, axes, angle, start, end = args
        cv2.ellipse(canvas, center, axes, angle, start, end, color, thickness, line_type)
    elif kind == "rectangle":
        pt1, pt2 = args
        cv2.rectangle(canvas, pt1, pt2, color, thickness, line_type)
    else:  # pragma: no cover - 新增图元类型时才会走到
        raise ValueError(f"unknown primitive: {kind}")


def make_background(width: int, height: int, seed: int = 20261206) -> np.ndarray:
    """有纹理的场景背景：低频色块 + 细噪声 + 网格 + 散落形状。"""
    rng = np.random.default_rng(seed)
    small = rng.integers(
        40, 110, size=(max(2, height // 24), max(2, width // 24), 3), dtype=np.uint8
    )
    field = cv2.resize(small, (width, height), interpolation=cv2.INTER_CUBIC)
    field = cv2.GaussianBlur(field, (0, 0), 6)
    noise = rng.normal(0, 5, size=(height, width, 3))
    image = np.clip(field.astype(np.float32) + noise, 0, 255).astype(np.uint8)
    for x in range(0, width, 80):
        cv2.line(image, (x, 0), (x, height), (70, 85, 60), 1)
    for y in range(0, height, 60):
        cv2.line(image, (0, y), (width, y), (70, 85, 60), 1)
    for _ in range(40):
        x, y = int(rng.integers(0, width)), int(rng.integers(0, height))
        w, h = int(rng.integers(12, 50)), int(rng.integers(12, 50))
        color = tuple(int(c) for c in rng.integers(50, 140, size=3))
        if rng.random() < 0.5:
            cv2.rectangle(image, (x, y), (x + w, y + h), color, -1)
        else:
            cv2.ellipse(image, (x, y), (w // 2, h // 2), 0, 0, 360, color, -1)
    return image


def compose(
    width: int,
    height: int,
    placements: Iterable[Placement] = (),
    *,
    seed: int = 20261206,
    background: np.ndarray | None = None,
) -> tuple[np.ndarray, list[tuple[str, tuple[int, int, int, int]]]]:
    """把精灵贴到背景上，返回 (画面, 真值框列表)。

    真值框为 (类别, (x, y, width, height))，坐标是画面像素。
    """
    image = make_background(width, height, seed).copy() if background is None else background.copy()
    truths: list[tuple[str, tuple[int, int, int, int]]] = []
    for placement in placements:
        sprite = make_sprite(placement.sprite)
        x, y = placement.x, placement.y
        region = image[y : y + sprite.height, x : x + sprite.width]
        occupied = sprite.mask > 0
        region[occupied] = sprite.image[occupied]
        truths.append((placement.label or CATEGORIES[placement.sprite], (x, y, sprite.width, sprite.height)))
    return image, truths


def perturb(
    image: np.ndarray,
    *,
    noise: float = 0.0,
    brightness: float = 0.0,
    blur: int = 0,
    seed: int = 1,
) -> np.ndarray:
    """给画面加噪声、整体明暗变化或轻微模糊，模拟采集差异。"""
    result = image.astype(np.float32)
    if blur:
        result = cv2.GaussianBlur(result, (blur, blur), 0)
    if brightness:
        result = result + brightness
    if noise:
        rng = np.random.default_rng(seed)
        result = result + rng.normal(0, noise, size=image.shape)
    return np.clip(result, 0, 255).astype(np.uint8)


# 合成目标窗口的默认布局：锚点按 960x540 设计。
_DEFAULT_ANCHORS: dict[str, tuple[int, int]] = {
    "enemy": (240, 200),
    "hero": (300, 430),
    "confirm_button": (760, 470),
    "cancel_button": (890, 470),
    "item": (600, 330),
    "portal": (840, 120),
}


def default_placements(tick: int = 0, size: tuple[int, int] = BASE_SIZE) -> list[Placement]:
    """合成目标窗口在第 tick 帧的精灵布局：三个敌人绕圈，英雄和道具左右移动。

    位置全部取整，因此精灵在移动中保持逐像素相同的外观。
    布局按 960x540 设计；画面更小时精灵的位置会被限制在画面以内（可能互相重叠），
    所以做验证时请使用 960x540 或更大的画面。
    """
    scale_x, scale_y = size[0] / BASE_SIZE[0], size[1] / BASE_SIZE[1]
    placements = []
    enemies = [("enemy", (240, 200), 90, 40, 0.6, 3), ("enemy", (600, 170), 70, 60, -0.5, 1), ("enemy_attack", (420, 330), 110, 25, 0.8, 5)]
    for name, (ax, ay), rx, ry, speed, phase in enemies:
        angle = tick * speed + phase
        sprite = make_sprite(name)
        cx = ax * scale_x + rx * scale_x * math.cos(angle)
        cy = ay * scale_y + ry * scale_y * math.sin(angle)
        placements.append(Placement(name, round(cx - sprite.width / 2), round(cy - sprite.height / 2)))

    def bounce(name: str, y: int, low: int, high: int, step: float) -> Placement:
        sprite = make_sprite(name)
        low, high = round(low * scale_x), round(high * scale_x)
        span = max(1, high - low)
        travelled = step * tick
        offset = abs(travelled) % (2 * span)
        x = offset if offset <= span else 2 * span - offset
        return Placement(name, low + round(x), round(y * scale_y - sprite.height / 2))

    placements.append(bounce("hero", 430, 150, 470, 9))
    placements.append(bounce("item", 330, 520, 820, -7))
    for name in ("confirm_button", "cancel_button", "portal"):
        sprite = make_sprite(name)
        ax, ay = _DEFAULT_ANCHORS[name]
        if name == "confirm_button" and tick % 5 == 0:
            continue  # 模拟按钮偶尔消失
        placements.append(Placement(name, round(ax * scale_x - sprite.width / 2), round(ay * scale_y - sprite.height / 2)))
    return [_keep_inside(placement, size) for placement in placements]


def _keep_inside(placement: Placement, size: tuple[int, int]) -> Placement:
    """把精灵的位置限制在画面以内；画面比精灵还小时给出明确的错误。"""
    sprite = make_sprite(placement.sprite)
    if sprite.width > size[0] or sprite.height > size[1]:
        raise ValueError(
            f"画面 {size[0]}x{size[1]} 放不下精灵 {placement.sprite}（{sprite.width}x{sprite.height}）"
        )
    x = min(max(0, placement.x), size[0] - sprite.width)
    y = min(max(0, placement.y), size[1] - sprite.height)
    return placement if (x, y) == (placement.x, placement.y) else Placement(placement.sprite, x, y, placement.label)


def frame_for_tick(tick: int, size: tuple[int, int] = BASE_SIZE, background: np.ndarray | None = None):
    return compose(size[0], size[1], default_placements(tick, size), background=background)
