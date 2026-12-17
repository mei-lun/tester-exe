"""模板匹配：多模板、多峰提取和类内 NMS。

匹配器只消费内存中的图像，不读窗口、不操作界面、不写文件。
score 是模板匹配相似度，取值 -1..1，不是经校准的概率。

带掩膜的模板只比较对象像素：模板是从截图上分出来的，矩形模板里难免带上背景，换一个背景分数就会掉下来。
掩膜为空时走 OpenCV 原生的 TM_CCOEFF_NORMED；带掩膜时用同样的公式（按通道去均值）只对掩膜内的像素求和。
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

import cv2
import numpy as np

from .models import (
    Bbox,
    Detection,
    Frame,
    RecognitionResult,
    validate_image,
)

logger = logging.getLogger(__name__)

# 首版只开放这一种方法。TM_SQDIFF 系列是分数越低越相似，开放任意切换会让
# 阈值方向和比较方式错配，所以配置里出现其他方法名按配置错误处理。
METHOD_NAME = "TM_CCOEFF_NORMED"
METHOD = cv2.TM_CCOEFF_NORMED

# 单张模板每帧最多保留的候选数：低纹理模板可能让整片区域的响应超过阈值，
# 没有上限时 NMS 的耗时会被这些毫无意义的候选拖垮。
MAX_CANDIDATES_PER_TEMPLATE = 256

# 像素标准差低于该值的模板视为纯色。纯色模板贴到纯色区域上，TM_CCOEFF_NORMED
# 在每个位置都返回 1.0，只会制造误检，所以不参与匹配。
FLAT_TEMPLATE_STD = 0.5
# 带掩膜的模板至少要有这么多对象像素，少于这个数没有可比的内容
MIN_MASK_PIXELS = 16
# 掩膜范围内每个像素、每个通道的标准差低于 FLAT_TEMPLATE_STD（换算到 0..1 的浮点）时，这个位置算纯色，
# 掩膜匹配记 0 分。这个下限同时吸收了 float32 求和的舍入误差。
FLAT_WINDOW_VARIANCE_PER_PIXEL = 3 * (FLAT_TEMPLATE_STD / 255.0) ** 2

_LOCAL_MAX_KERNEL = np.ones((3, 3), dtype=np.uint8)
# 3x3 邻域的 9 个偏移，用于只对过阈值的少数点做局部峰值判定。
_NEIGHBOUR_ROWS = np.array([-1, -1, -1, 0, 0, 0, 1, 1, 1])
_NEIGHBOUR_COLS = np.array([-1, 0, 1, -1, 0, 1, -1, 0, 1])
# 过阈值的点超过这个数量时改用整图膨胀：实测 1280x720 下逐点判定在 1.6 万个点时
# 约 2.2ms，继续增长会超过整图膨胀的约 4.9ms。
_GATHER_LIMIT = 16384
Candidate = dict[str, Any]


@dataclass(frozen=True)
class Template:
    """参与匹配的一张模板：图像、所属类别及该类别的阈值。

    mask 为 None 时整张图都参与比较；给出时是和 image 同尺寸的布尔数组，只有 True 的像素（对象本身）参与比较。
    """

    template_id: str
    category_id: str
    category_name: str
    image: np.ndarray  # BGR
    threshold: float
    mask: np.ndarray | None = None


@dataclass(frozen=True)
class CategoryStat:
    """单个类别在一帧中的匹配统计，用于校准和排错。"""

    category_id: str
    threshold: float
    candidates: int  # 阈值筛选后、NMS 之前的候选数
    kept: int  # NMS 之后保留的框数
    best_score: float  # 该类别所有模板响应图中的最高分，无论是否过阈值


def box_iou(a: Bbox, b: Bbox) -> float:
    """两个 (x, y, width, height) 框的交并比。"""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    left, top = max(ax, bx), max(ay, by)
    right = min(ax + aw, bx + bw)
    bottom = min(ay + ah, by + bh)
    inter = max(0, right - left) * max(0, bottom - top)
    union = aw * ah + bw * bh - inter
    return inter / union if union else 0.0


def _sort_key(item: Candidate) -> tuple:
    # 分数降序；分数相同时按确定顺序排列，保证同样输入得到同样输出。
    return (-item["score"], item["category_id"], item["template_id"], item["bbox"])


def validate_mask(mask: object, image: np.ndarray, what: str = "模板掩膜") -> np.ndarray:
    """校验模板掩膜并转成布尔数组：必须是和模板同尺寸的二维数组，至少有 MIN_MASK_PIXELS 个对象像素。"""
    height, width = image.shape[:2]
    shape = getattr(mask, "shape", None)
    if not isinstance(mask, np.ndarray) or mask.ndim != 2 or shape != (height, width):
        raise ValueError(
            f"{what}必须是和模板同尺寸（{width}x{height}）的二维数组，实际 {shape}"
        )
    mask = mask.astype(bool)
    if int(mask.sum()) < MIN_MASK_PIXELS:
        raise ValueError(f"{what}的对象像素少于 {MIN_MASK_PIXELS} 个，没有可比的内容")
    return mask


class _FloatPlanes:
    """一帧画面换算成 0..1 的浮点后按通道拆开的平面及其平方。带掩膜的匹配要反复用到，多个模板共用。"""

    def __init__(self, frame: np.ndarray) -> None:
        self.scaled = frame.astype(np.float32) * np.float32(1.0 / 255.0)
        channels = range(frame.shape[2]) if frame.ndim == 3 else range(1)
        self.planes = [
            np.ascontiguousarray(self.scaled if frame.ndim == 2 else self.scaled[..., channel])
            for channel in channels
        ]
        self.squares = np.ascontiguousarray(self.scaled * self.scaled)  # 各通道平方；灰度模式下是二维的
        self.square_planes = [np.ascontiguousarray(self.squares[..., channel]) if frame.ndim == 3 else self.squares for channel in channels]


def masked_scores(planes: _FloatPlanes, template: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """只比较模板里 mask 为 True 的像素的归一化互相关，取值 -1..1。

    与 TM_CCOEFF_NORMED 的约定一致：每个通道各自去均值，再对各通道求和。
    设 I 是画面、T 是模板、M 是掩膜、n 是掩膜内的像素数::

        分子 = Σ通道 Σ像素 I·(T − T在掩膜内的均值)·M
        分母 = sqrt((Σ通道 Σ像素 I²·M − Σ通道 (Σ像素 I·M)² / n) · Σ通道 Σ像素 (T − 均值)²·M)

    分子和各通道平方之和各用一次 matchTemplate（TM_CCORR）算出所有位置；每个通道的窗口内求和再各算一次。
    掩膜内是纯色的位置没有可比的内容，记 0 分。
    """
    count = float(mask.sum())
    colour = template.ndim == 3  # 灰度模式下模板和画面都是单通道的二维数组
    channels = range(3) if colour else range(1)
    mask_float = mask.astype(np.float32)
    weighted = template * (mask[..., None] if colour else mask)
    weighted = weighted.astype(np.float32) * np.float32(1.0 / 255.0)
    # 模板一侧的量用 float64 算：它们参与所有位置的分母，不能带舍入误差
    variance_template = 0.0
    for channel in channels:
        values = (weighted[..., channel] if colour else weighted)[mask].astype(np.float64)
        variance_template += float((values * values).sum()) - float(values.sum()) ** 2 / count
    result_shape = (planes.scaled.shape[0] - template.shape[0] + 1, planes.scaled.shape[1] - template.shape[1] + 1)
    if variance_template <= 0.0:
        return np.zeros(result_shape, np.float32)  # 掩膜内是纯色：任何位置都不可比
    for channel in channels:
        values = (weighted[..., channel] if colour else weighted)[mask]
        (weighted[..., channel] if colour else weighted)[mask] -= values.mean()
    numerator = cv2.matchTemplate(planes.scaled, weighted, cv2.TM_CCORR)
    kernel = np.repeat(mask_float[..., None], len(planes.planes), axis=2) if colour else mask_float
    variance_patch = cv2.matchTemplate(planes.squares, kernel, cv2.TM_CCORR)  # 各通道平方和之和
    for plane in planes.planes:
        sums = cv2.matchTemplate(plane, mask_float, cv2.TM_CCORR)
        variance_patch -= (sums * sums) / np.float32(count)
    flat = variance_patch <= np.float32(FLAT_WINDOW_VARIANCE_PER_PIXEL * count)
    scores = np.zeros(result_shape, np.float32)
    np.divide(
        numerator,
        np.sqrt(np.maximum(variance_patch, np.float32(1e-30)) * np.float32(variance_template)),
        out=scores,
        where=~flat,
    )
    # float32 的舍入偶尔会把 1.0 顶成 1.0000001
    return np.clip(scores, -1.0, 1.0, out=scores)


def _match_template(
    frame: np.ndarray,
    template: np.ndarray,
    category_id: str,
    template_id: str,
    threshold: float,
    mask: np.ndarray | None = None,
    planes: _FloatPlanes | None = None,
) -> tuple[list[Candidate], float]:
    """单张模板的匹配：返回 (过阈值的局部峰值候选, 全图最高分)。

    mask 为 None 时用 OpenCV 原生方法；给出时只比较掩膜内的像素（planes 是同一帧的浮点平面，由调用方给出）。
    """
    frame_h, frame_w = frame.shape[:2]
    template_h, template_w = template.shape[:2]
    if template_h <= 0 or template_w <= 0 or template_h > frame_h or template_w > frame_w:
        return [], float("-inf")

    if mask is None:
        scores = cv2.matchTemplate(frame, template, METHOD)
    else:
        scores = masked_scores(planes, template, mask)
    best = float(np.max(scores)) if scores.size else float("-inf")
    has_non_finite = not math.isfinite(best)
    if has_non_finite:
        # OpenCV 的 TM_CCOEFF_NORMED 实际不会返回 NaN/inf；万一出现，统计信息只在有限值中取最高分。
        finite_scores = scores[np.isfinite(scores)]
        best = float(np.max(finite_scores)) if finite_scores.size else float("-inf")

    # minMaxLoc 只给出全图唯一最佳点，会漏掉同类多个实例；这里取 3x3 邻域内的局部峰值。
    # 正常画面里过阈值的点通常只有个位数，所以先做一次阈值筛选，再只对这些点
    # 判断局部峰值；对整幅响应图做膨胀和掩码要多花几毫秒。过阈值的点太多时
    # （低纹理模板常见）逐点判定反而更慢，这时退回整图膨胀的写法。
    above = np.flatnonzero(scores >= threshold)  # NaN 与任何值比较都为假，自然被排除
    if above.size == 0:
        return [], best
    map_h, map_w = scores.shape
    if above.size > _GATHER_LIMIT:
        # cv2.dilate 对 NaN 的传播与方向有关；把 NaN 换成 +inf，使邻居为 NaN 的点
        # 在两条路径下都被判为不可信，结果与下面的逐点判定一致。
        source = np.where(np.isnan(scores), np.inf, scores) if has_non_finite else scores
        local_max = cv2.dilate(source, _LOCAL_MAX_KERNEL)
        mask = np.isfinite(scores) & (scores >= threshold) & (scores >= local_max - 1e-6)
        ys, xs = np.where(mask)
        values = scores[ys, xs]
    else:
        ys, xs = np.divmod(above, map_w)
        values = scores[ys, xs]
        # 越界方向的邻居按边界复制，等价于只和响应图内真实存在的邻居比较。
        rows = np.clip(ys[:, None] + _NEIGHBOUR_ROWS, 0, map_h - 1)
        cols = np.clip(xs[:, None] + _NEIGHBOUR_COLS, 0, map_w - 1)
        # 用 max 而不是 fmax：邻居里有 NaN 时该点同样不可信，与上面的膨胀路径保持一致。
        neighbourhood_max = scores[rows, cols].max(axis=1)
        is_peak = np.isfinite(values) & (values >= neighbourhood_max - 1e-6)
        ys, xs, values = ys[is_peak], xs[is_peak], values[is_peak]

    # 上限只作用于峰值：低纹理模板可能产生成片的峰值，全部送去 NMS 会拖垮耗时。
    if values.size > MAX_CANDIDATES_PER_TEMPLATE:
        keep = np.argpartition(-values, MAX_CANDIDATES_PER_TEMPLATE - 1)
        keep = keep[:MAX_CANDIDATES_PER_TEMPLATE]
        ys, xs, values = ys[keep], xs[keep], values[keep]
    candidates = [
        {
            "category_id": category_id,
            "template_id": template_id,
            "score": float(value),
            "bbox": (int(x), int(y), int(template_w), int(template_h)),
        }
        for x, y, value in zip(xs, ys, values)
    ]
    candidates.sort(key=_sort_key)
    return candidates, best


def template_candidates(
    frame: np.ndarray,
    template: np.ndarray,
    category_id: str,
    template_id: str,
    threshold: float,
    mask: np.ndarray | None = None,
) -> list[Candidate]:
    """在 frame 中找出 template 的全部局部峰值中不低于 threshold 的候选。

    候选是字典：{category_id, template_id, score, bbox}，bbox 为 (x, y, width, height)。
    模板比画面大时返回空列表。给出 mask 时只比较掩膜内的像素。
    """
    planes = None if mask is None else _FloatPlanes(frame)
    candidates, _best = _match_template(frame, template, category_id, template_id, threshold, mask, planes)
    return candidates


def _iou_against(box: Bbox, boxes: np.ndarray) -> np.ndarray:
    """一个框对一组框的 IoU（向量化）。boxes 形状为 (N, 4)。"""
    left = np.maximum(box[0], boxes[:, 0])
    top = np.maximum(box[1], boxes[:, 1])
    right = np.minimum(box[0] + box[2], boxes[:, 0] + boxes[:, 2])
    bottom = np.minimum(box[1] + box[3], boxes[:, 1] + boxes[:, 3])
    inter = np.clip(right - left, 0, None) * np.clip(bottom - top, 0, None)
    union = box[2] * box[3] + boxes[:, 2] * boxes[:, 3] - inter
    return np.divide(inter, union, out=np.zeros_like(inter), where=union > 0)


def nms(candidates: Sequence[Candidate], iou_threshold: float) -> list[Candidate]:
    """类内 NMS：同一类别的候选按分数降序保留，删掉与已保留框 IoU 超过门槛的候选。

    不同类别之间互不抑制，避免把重叠的不同类别对象合并成一个。
    结果按分数降序返回。
    """
    by_category: dict[str, list[Candidate]] = {}
    for item in candidates:
        by_category.setdefault(item["category_id"], []).append(item)

    kept: list[Candidate] = []
    for category_id in sorted(by_category):
        group = by_category[category_id]
        group.sort(key=_sort_key)
        boxes = np.array([item["bbox"] for item in group], dtype=np.float64)
        alive = np.ones(len(group), dtype=bool)
        for index in range(len(group)):
            if not alive[index]:
                continue
            alive[index] = False
            kept.append(group[index])
            remaining = np.flatnonzero(alive)
            if remaining.size:
                overlapping = _iou_against(group[index]["bbox"], boxes[remaining]) > iou_threshold
                alive[remaining[overlapping]] = False
    return sorted(kept, key=_sort_key)


class Matcher:
    """持有一组模板，对输入图像执行多模板匹配、阈值筛选和类内 NMS。"""

    def __init__(
        self,
        templates: Sequence[Template],
        *,
        nms_iou_threshold: float = 0.35,
        preserve_color: bool = True,
    ) -> None:
        if not 0 < nms_iou_threshold <= 1:
            raise ValueError(f"nms_iou_threshold 必须在 (0, 1] 内，实际 {nms_iou_threshold!r}")
        self.nms_iou_threshold = float(nms_iou_threshold)
        self.preserve_color = bool(preserve_color)

        prepared: list[Template] = []
        self.skipped_templates: dict[str, str] = {}  # template_id -> 不参与匹配的原因
        category_settings: dict[str, tuple[float, str]] = {}  # category_id -> (阈值, 显示名)
        for template in templates:
            validate_image(template.image, what=f"模板 {template.template_id}")
            if not 0 <= template.threshold <= 1:
                raise ValueError(
                    f"模板 {template.template_id} 的阈值必须在 [0, 1] 内，实际 {template.threshold!r}"
                )
            # 阈值和显示名都是类别级别的属性；同一类别的模板不一致时结果无法解释。
            settings = category_settings.setdefault(
                template.category_id, (template.threshold, template.category_name)
            )
            if settings[0] != template.threshold:
                raise ValueError(f"类别 {template.category_id} 的模板必须使用同一阈值")
            if settings[1] != template.category_name:
                raise ValueError(f"类别 {template.category_id} 的模板必须使用同一显示名")
            mask = None
            if template.mask is not None:
                mask = validate_mask(template.mask, template.image, what=f"模板 {template.template_id} 的掩膜")
                mask = np.ascontiguousarray(mask)
            # 带掩膜的模板只看对象像素：背景再花也不影响“是不是纯色”的判断
            visible = template.image if mask is None else template.image[mask]
            if float(visible.std()) < FLAT_TEMPLATE_STD:
                self.skipped_templates[template.template_id] = "近似纯色，响应不稳定"
                logger.warning("模板 %s 近似纯色，不参与匹配", template.template_id)
                continue
            image = template.image
            if not self.preserve_color:
                image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            prepared.append(
                Template(
                    template.template_id,
                    template.category_id,
                    template.category_name,
                    np.ascontiguousarray(image),
                    float(template.threshold),
                    mask,
                )
            )
        self.templates: tuple[Template, ...] = tuple(prepared)
        self._warned_oversized: set[str] = set()

    @property
    def category_names(self) -> dict[str, str]:
        return {template.category_id: template.category_name for template in self.templates}

    def match(self, image: np.ndarray, *, threshold: float | None = None) -> list[Detection]:
        """对一帧执行匹配，返回按分数降序排列的检测；无命中返回空列表。

        threshold 用于校准：给出时所有类别临时改用这个阈值，不影响匹配器自身的设置。
        """
        candidates, _stats = self._run(image, threshold)
        return self._to_detections(candidates)

    def detect(self, frame: Frame) -> RecognitionResult:
        """识别一帧，带上帧序号、尺寸和耗时，组装成结构化结果。"""
        started = time.monotonic()
        candidates, stats = self._run(frame.image)
        finished = time.monotonic()
        detections = self._to_detections(candidates)
        height, width = frame.image.shape[:2]
        return RecognitionResult(
            frame_sequence=frame.sequence,
            captured_at_monotonic=frame.captured_at,
            processed_at_monotonic=finished,
            image_size=(int(width), int(height)),
            processing_ms=(finished - started) * 1000.0,
            detections=tuple(detections),
            category_stats=stats,
        )

    def _run(self, image: np.ndarray, threshold: float | None = None) -> tuple[list[Candidate], dict[str, CategoryStat]]:
        validate_image(image, what="帧")
        frame = image if self.preserve_color else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        frame_h, frame_w = image.shape[:2]

        candidates: list[Candidate] = []
        best_scores: dict[str, float] = {}
        candidate_counts: dict[str, int] = {}
        planes: _FloatPlanes | None = None  # 带掩膜的模板共用同一帧的浮点平面
        for template in self.templates:
            template_h, template_w = template.image.shape[:2]
            if template_h > frame_h or template_w > frame_w:
                if template.template_id not in self._warned_oversized:
                    self._warned_oversized.add(template.template_id)
                    logger.warning(
                        "模板 %s (%dx%d) 比画面 (%dx%d) 大，已跳过",
                        template.template_id, template_w, template_h, frame_w, frame_h,
                    )
                continue
            effective = template.threshold if threshold is None else threshold
            if template.mask is not None and planes is None:
                planes = _FloatPlanes(frame)
            found, best = _match_template(
                frame, template.image, template.category_id, template.template_id, effective, template.mask, planes
            )
            candidates.extend(found)
            category_id = template.category_id
            candidate_counts[category_id] = candidate_counts.get(category_id, 0) + len(found)
            best_scores[category_id] = max(best_scores.get(category_id, float("-inf")), best)

        kept = nms(candidates, self.nms_iou_threshold)
        kept_counts: dict[str, int] = {}
        for item in kept:
            kept_counts[item["category_id"]] = kept_counts.get(item["category_id"], 0) + 1

        stats: dict[str, CategoryStat] = {}
        for template in self.templates:
            category_id = template.category_id
            if category_id not in stats:
                stats[category_id] = CategoryStat(
                    category_id=category_id,
                    threshold=template.threshold if threshold is None else threshold,
                    candidates=candidate_counts.get(category_id, 0),
                    kept=kept_counts.get(category_id, 0),
                    best_score=best_scores.get(category_id, float("-inf")),
                )
        return kept, stats

    def _to_detections(self, candidates: Iterable[Candidate]) -> list[Detection]:
        names = self.category_names
        return [
            Detection(
                category_id=item["category_id"],
                category_name=names[item["category_id"]],
                score=item["score"],
                bbox=item["bbox"],
                template_id=item["template_id"],
            )
            for item in candidates
        ]
