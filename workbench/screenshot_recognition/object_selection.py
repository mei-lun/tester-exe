"""对象选择：在截图上点一下（或粗略框一下）分出整个对象，得到不含背景的模板掩膜。

只消费内存中的图像，不读窗口、不操作界面、不写文件。

做法：
1. 画面按加粗后的轮廓线（Canny）分成一块块封闭区域；
2. 从点击的那块区域出发，隔着轮廓线把相邻的封闭区域一层层并进来。只是沿着很短一段边界碰到对象的
   区域（紧贴着的另一件东西、平台露出的一角）不算，两个对象之间缝里的细条也不算。默认选到
   “再往外是一圈衬底、范围一下子大出很多、或者大半伸到了对象外面”的那一层为止，
   选内一层/选外一层可以手动调整；
3. 包住这些区域的轮廓网填充后是对象的骨架；在骨架周围不大的范围里用 GrabCut 按颜色把细的边、
   对比度低的边缘补齐；
4. 去掉被对象围住、又和背景同色的透空部分。

分不清的情况：一个对象压在另一个上面，或者两个同色的对象贴死（中间没有留缝）时，点选可能把两个都选上；
对象上只在很窄一段边上连着主体的部分（伸出去的武器、天线）默认不算。这些用点一下去掉/按住 Shift 补上、
选内一层/选外一层，或者拖一个粗略的框来修正。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import cv2
import numpy as np

from .models import validate_image

CANNY_LOW, CANNY_HIGH = 24, 72
BACKGROUND_COLORS = 6  # 背景颜色用这么多个中心表示：渐变、带纹理的背景一个中心不够
# 区域的平均颜色（Lab，大致就是色差 ΔE）离背景中心这么近就算背景
BACKGROUND_COLOR_DISTANCE = 12.0
MIN_COLOR_SHARE = 0.02  # 颜色中心代表的样本少于这个比例时不算数
MAX_BARRIER_CROSS = 10  # 相邻区域之间隔着的轮廓线最多这么厚（细环和环间的缝会叠成一条厚带）
MIN_CONTACT_SHARE = 0.18  # 并进来的区域要沿着自己至少这么长一段边界贴着已选中的区域
MIN_CONTACT_AREA = 24  # 更小的算碎块：不算对象的一块
OPEN_AREA_FRACTION = 0.2  # 延伸到画面边缘、或者大过画面这么多的区域是外面的背景
MAX_LEVELS = 8
BIG_JUMP_AREA = 4000  # 向外一层一下子多出这么多像素，说明选到外面的东西上了
MIN_OBJECT_AREA = 150  # 区域总面积不到这么多时只是对象上的细节，还可以继续往外并
LINING_WIDTH = 6  # 围着对象的边比这更窄时算对象自己的边框（英雄的橙色边带），不算衬底
LINING_SHARE = 0.5  # 衬底把两圈外接框之间的地方填到这么满
HUG_MARGIN = 12  # 轮廓网比区域的外接框最多大出这么多（大对象按一半算）
HUG_BAND = 4  # 相邻的区域离对象（或者包住它的轮廓）这么近以内，算贴着对象
FOREIGN_SHARE = 0.5  # 相邻的区域有这么大一部分伸到对象的范围以外，算别的对象
LEAVING_AREA = 80  # 这么小的区域不算“伸到外面去”：它们多半是对象自己的小块
LEAVING_SHARE = 0.2  # 或者不到已有区域面积的这么多
OUTSIDE_SHARE = 0.1  # 包住对象的轮廓网可以漏掉这组区域这么多（贴着对象的另一件东西连进来的一角）
MAX_OBJECT_FRACTION = 0.25  # 对象大过画面的这么多，说明选到外面去了
MIN_HOLE_AREA = 4
GRABCUT_ITERATIONS = 5
GRABCUT_SEED = 0  # GrabCut 内部用 OpenCV 的全局随机数发生器，每次调用前重置成固定的值
GROWTH_RATIO = 0.3  # 骨架向外这么多比例的范围内交给 GrabCut 按颜色补全
MIN_GROWTH = 6
MIN_BOX_SIDE = 4
MIN_COMPONENT_AREA = 8  # 粗略框里小于这个面积的前景碎块当成噪声
SEED_RADIUS = 3  # 补上/去掉点击时，以点击点为中心多大的圆作为确定的种子

_KERNEL = np.ones((3, 3), np.uint8)


class SelectionError(ValueError):
    """没能分出对象，附带给用户看的原因。"""


@dataclass(frozen=True)
class Selection:
    """选出的对象：外接框 (x0, y0, x1, y1)（右下不含）和框内的掩膜，True 表示对象像素。"""

    bbox: tuple[int, int, int, int]
    mask: np.ndarray  # bool，形状 (y1 - y0, x1 - x0)

    @property
    def width(self) -> int:
        return self.bbox[2] - self.bbox[0]

    @property
    def height(self) -> int:
        return self.bbox[3] - self.bbox[1]

    @property
    def area(self) -> int:
        return int(self.mask.sum())

    def crop(self, image: np.ndarray) -> np.ndarray:
        """从来源画面里裁出外接框内的图像。"""
        x0, y0, x1, y1 = self.bbox
        return image[y0:y1, x0:x1]

    def full_mask(self, shape: tuple[int, ...]) -> np.ndarray:
        """放回整幅画面大小的掩膜。"""
        x0, y0, x1, y1 = self.bbox
        full = np.zeros(tuple(shape[:2]), bool)
        full[y0:y1, x0:x1] = self.mask
        return full

    def contains(self, point: tuple[int, int]) -> bool:
        """某个点是不是落在选中的对象像素上。"""
        x, y = int(point[0]), int(point[1])
        x0, y0, x1, y1 = self.bbox
        return x0 <= x < x1 and y0 <= y < y1 and bool(self.mask[y - y0, x - x0])


def _mask_bbox(mask: np.ndarray) -> tuple[int, int, int, int]:
    """掩膜里 True 像素的外接框 (x0, y0, x1, y1)，右下不含；掩膜为空时抛 SelectionError。"""
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        raise SelectionError("没有分出对象：换一个位置点，或者拖一个框把对象框住")
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _dilate(mask: np.ndarray) -> np.ndarray:
    return cv2.dilate(mask.astype(np.uint8), _KERNEL) > 0


def _erode(mask: np.ndarray, iterations: int = 1) -> np.ndarray:
    return cv2.erode(mask.astype(np.uint8), _KERNEL, iterations=iterations) > 0


def _color_centers(samples: np.ndarray, count: int) -> np.ndarray:
    """一组 Lab 颜色的中心（k-means）。初值按亮度分位取，同样的输入一定得到同样的结果。"""
    if len(samples) > 600:
        samples = samples[:: len(samples) // 600 + 1]
    samples = np.ascontiguousarray(samples, dtype=np.float32)
    count = min(count, len(samples))
    if count <= 1:
        return samples[:1]
    ordered = samples[np.argsort(samples[:, 0], kind="stable")]
    centers = ordered[((np.arange(count) + 1) * len(ordered)) // (count + 1)].copy()
    labels = np.argmin(((samples[:, None, :] - centers[None, :, :]) ** 2).sum(axis=2), axis=1).astype(np.int32)
    _compactness, labels, centers = cv2.kmeans(
        samples,
        count,
        labels,
        (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 0.5),
        1,
        cv2.KMEANS_USE_INITIAL_LABELS,
        centers,
    )
    # 只占很小比例的簇是混进来的个别像素（轮廓有缺口时对象的像素会连到背景上），不代表背景色
    share = np.bincount(labels, minlength=count) / len(labels)
    return centers[share >= MIN_COLOR_SHARE] if (share >= MIN_COLOR_SHARE).any() else centers


def _distance_to(colors: np.ndarray, centers: np.ndarray) -> np.ndarray:
    """每种颜色离最近一个中心多远。"""
    colors, centers = np.asarray(colors, np.float32), np.asarray(centers, np.float32)
    return np.sqrt(((colors[:, None, :] - centers[None, :, :]) ** 2).sum(axis=2)).min(axis=1)


class FrameOutlines:
    """整幅画面按加粗后的轮廓线划分出的封闭区域、轮廓网，以及每块区域的平均颜色。

    一张来源画面建一次，之后每次点击复用。
    """

    def __init__(self, image: np.ndarray) -> None:
        validate_image(image, what="来源画面")
        gray = cv2.GaussianBlur(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), (3, 3), 0)
        self.edges = cv2.Canny(gray, CANNY_LOW, CANNY_HIGH) > 0
        self.outline = _dilate(self.edges)
        self.height, self.width = self.outline.shape
        _count, self.regions, self.region_stats, self.region_centroids = cv2.connectedComponentsWithStats(
            (~self.outline).astype(np.uint8), connectivity=4
        )
        # 轮廓网按没有加粗的边连通来分：加粗会让挨得很近的两条线（对象的外框和底座的边）连成一张网
        _count, self.edge_labels, self.edge_stats, _centroids = cv2.connectedComponentsWithStats(
            self.edges.astype(np.uint8), connectivity=8
        )
        # 浮点输入的 Lab 换算给出 0..100 的 L 和 -127..127 的 a、b，颜色之间的距离大致就是色差 ΔE。
        self.lab = cv2.cvtColor(image.astype(np.float32) / 255.0, cv2.COLOR_BGR2LAB)
        flat = self.regions.ravel()
        counts = np.bincount(flat, minlength=len(self.region_stats))
        sums = np.stack(
            [np.bincount(flat, weights=self.lab[..., channel].ravel(), minlength=len(counts)) for channel in range(3)],
            axis=1,
        )
        self.region_colors = sums / np.maximum(counts, 1)[:, None]
        stats = self.region_stats[1:]
        self.open_regions = np.zeros(len(counts), bool)  # 每块区域是否算外面的背景
        self.open_regions[1:] = (
            (stats[:, cv2.CC_STAT_LEFT] == 0)
            | (stats[:, cv2.CC_STAT_TOP] == 0)
            | (stats[:, cv2.CC_STAT_LEFT] + stats[:, cv2.CC_STAT_WIDTH] == self.width)
            | (stats[:, cv2.CC_STAT_TOP] + stats[:, cv2.CC_STAT_HEIGHT] == self.height)
            | (stats[:, cv2.CC_STAT_AREA] > OPEN_AREA_FRACTION * self.width * self.height)
        )
        self.open_labels = [label for label in range(1, len(counts)) if self.open_regions[label]]
        if self.open_labels:
            background = self.lab[self.region_mask(self.open_labels)]
        else:
            # 画面被界面完全围住、没有连到边缘的区域时，拿最外面一圈像素当背景。
            border = np.zeros((self.height, self.width), bool)
            border[:8] = border[-8:] = True
            border[:, :8] = border[:, -8:] = True
            background = self.lab[border]
        self.background = _color_centers(background, BACKGROUND_COLORS)
        background_regions = np.zeros(len(counts), bool)
        background_regions[1:] = _distance_to(self.region_colors[1:], self.background) < BACKGROUND_COLOR_DISTANCE
        self.background_regions = background_regions  # 每块区域是否和背景同色
        self._fills: dict[frozenset[int], np.ndarray | None] = {}  # 层级 -> 外包轮廓填充后的掩膜

    def region_mask(self, labels: Iterable[int]) -> np.ndarray:
        """一组区域占的像素。"""
        labels = [int(label) for label in labels]
        if not labels:
            return np.zeros((self.height, self.width), bool)
        table = np.zeros(len(self.region_stats), bool)
        table[labels] = True
        return table[self.regions]

    @property
    def background_pixels(self) -> np.ndarray:
        """所有和背景同色的区域占的像素。"""
        return self.background_regions[self.regions]

    def area(self, labels: Iterable[int]) -> int:
        return sum(int(self.region_stats[int(label), cv2.CC_STAT_AREA]) for label in labels)

    def bbox_of(self, labels: Sequence[int]) -> tuple[int, int, int, int]:
        """一组区域的外接框 (x0, y0, x1, y1)，右下不含。"""
        stats = self.region_stats[np.asarray(sorted(int(label) for label in labels), dtype=np.int64)]
        return (
            int(stats[:, cv2.CC_STAT_LEFT].min()),
            int(stats[:, cv2.CC_STAT_TOP].min()),
            int((stats[:, cv2.CC_STAT_LEFT] + stats[:, cv2.CC_STAT_WIDTH]).max()),
            int((stats[:, cv2.CC_STAT_TOP] + stats[:, cv2.CC_STAT_HEIGHT]).max()),
        )

    def is_open(self, label: int) -> bool:
        """区域一直延伸到画面边缘，或者大得不像一个对象：视为外面的背景。"""
        return bool(self.open_regions[int(label)])

    def is_background(self, label: int) -> bool:
        """区域的平均颜色和背景很接近：多半是背景，不是对象的一部分。"""
        return bool(self.background_regions[int(label)])

    def region_at(self, point: tuple[int, int]) -> int:
        """点击点所在的封闭区域；点落在轮廓线上时取附近最近的封闭区域（跳过和背景同色的）。没有则返回 0。"""
        x, y = min(max(int(point[0]), 0), self.width - 1), min(max(int(point[1]), 0), self.height - 1)
        label = int(self.regions[y, x])
        if label and not self.is_open(label):
            return label
        radius = 24
        y0, y1 = max(0, y - radius), min(self.height, y + radius + 1)
        x0, x1 = max(0, x - radius), min(self.width, x + radius + 1)
        window = self.regions[y0:y1, x0:x1]
        ys, xs = np.nonzero(window)
        if len(xs) == 0:
            return 0
        candidates = window[ys, xs]
        keep = ~self.open_regions[candidates] & ~self.background_regions[candidates]
        if not keep.any():
            return 0
        ys, xs, candidates = ys[keep], xs[keep], candidates[keep]
        # 轮廓线把画面切出很多一两个像素的碎块，离得近但不是用户想点的对象：优先取有一定面积的。
        substantial = self.region_stats[candidates, cv2.CC_STAT_AREA] >= 50
        if substantial.any():
            ys, xs, candidates = ys[substantial], xs[substantial], candidates[substantial]
        index = int(np.argmin((xs + x0 - x) ** 2 + (ys + y0 - y) ** 2))
        return int(candidates[index])

    def across(self, labels: Iterable[int]) -> np.ndarray:
        """紧挨着一组区域的轮廓线像素，以及从那里连出去的轮廓线（最多穿过 MAX_BARRIER_CROSS 像素厚）。

        几条挨得很近的边线之间没有留下区域（传送门的细环和环间的缝），要整条带走完才算到了对面的区域。
        """
        labels = [int(label) for label in labels]
        if not labels:
            return np.zeros((self.height, self.width), bool)
        pad = MAX_BARRIER_CROSS + 2
        box = self.bbox_of(labels)
        x0, y0 = max(0, box[0] - pad), max(0, box[1] - pad)
        x1, y1 = min(self.width, box[2] + pad), min(self.height, box[3] + pad)
        window = self.outline[y0:y1, x0:x1]
        if len(labels) == 1:
            own = self.regions[y0:y1, x0:x1] == labels[0]
        else:
            own = np.isin(self.regions[y0:y1, x0:x1], labels)
        reached = _dilate(own) & window
        frontier = reached
        for _ in range(MAX_BARRIER_CROSS):
            frontier = _dilate(frontier) & window
            fresh = frontier & ~reached
            if not fresh.any():
                break
            reached |= fresh
        full = np.zeros((self.height, self.width), bool)
        full[y0:y1, x0:x1] = reached
        return full

    def outlines_touching(self, labels: Iterable[int]) -> list[int]:
        """紧挨着一组区域（或者和它们只隔着一条厚轮廓带）的轮廓网编号。"""
        ring = self.across(labels)
        ring &= self.edges
        return sorted(int(value) for value in np.unique(self.edge_labels[ring]) if value != 0)

    def contact_share(self, reached: np.ndarray, label: int) -> float:
        """一块区域沿着自己多长的一段边界贴着 reached（从已选区域出发够得着的轮廓线）。

        只碰到一个角的东西这个比例很低；对象自己的部件（身体的下一截、外面的边框）总有一整条边贴着。
        """
        left, top = (int(value) for value in self.region_stats[int(label), :2])
        x0, y0 = max(0, left - 2), max(0, top - 2)
        x1 = min(self.width, left + int(self.region_stats[int(label), cv2.CC_STAT_WIDTH]) + 2)
        y1 = min(self.height, top + int(self.region_stats[int(label), cv2.CC_STAT_HEIGHT]) + 2)
        region = self.regions[y0:y1, x0:x1] == int(label)
        side = int((region & ~_erode(region)).sum())
        if side == 0:
            return 1.0
        return int((region & _dilate(reached[y0:y1, x0:x1])).sum()) / side

    def attached(self, labels: Iterable[int]) -> list[int]:
        """隔着轮廓线和这组区域相邻的区域里，贴着它们的那些（不含自身和外面的背景）。

        紧贴着对象的另一个东西（背景里的色块、挨着的图标、旁边露出一角的平台）和对象之间只隔着很短一段边界：
        沿着自己不够长一段边界贴着已选区域的，不算对象的一部分。
        每并进来一块，就从它出发再够一轮轮廓线：细长的边、斜着的下一截要先等旁边那块并进来才量得准。
        细条和碎块（反锯齿留下的细边、被轮廓线切碎的细节）只有在包住当前区域的轮廓以内才算对象的一部分：
        两个对象之间缝里的那一条落在外面，它同时贴着两边的轮廓，并进来就会把贴着对象的另一件东西带进来，
        也会让包住对象的轮廓找不到。
        每并进来一块，就从它出发再够一轮轮廓线：细长的边、斜着的下一截要先等旁边那块并进来才量得准。
        """
        group = {int(label) for label in labels}
        reached = self.across(group)
        inside = self.fill_of(group)
        pending = []
        for label in self._neighbours(reached):
            if label in group or self.is_open(label):
                continue
            if self.has_core(label) or self.lies_inside(label, inside):
                pending.append(label)
        attached: list[int] = []
        while pending:
            shares = {label: self.contact_share(reached, label) for label in pending}
            admissible = [label for label in pending if shares[label] >= MIN_CONTACT_SHARE or not self.has_core(label)]
            if not admissible:
                break
            best = max(admissible, key=shares.get)
            attached.append(best)
            pending.remove(best)
            if self.has_core(best):
                reached |= self.across([best])
        return attached

    def has_core(self, label: int) -> bool:
        """区域够大、并且有内部像素（不是一条细边）。"""
        if self.area([label]) < MIN_CONTACT_AREA:
            return False
        left, top = (int(value) for value in self.region_stats[int(label), :2])
        x0, y0 = max(0, left - 1), max(0, top - 1)
        x1 = min(self.width, left + int(self.region_stats[int(label), cv2.CC_STAT_WIDTH]) + 1)
        y1 = min(self.height, top + int(self.region_stats[int(label), cv2.CC_STAT_HEIGHT]) + 1)
        return bool(_erode(self.regions[y0:y1, x0:x1] == int(label)).any())

    def lies_inside(self, label: int, inside: np.ndarray | None) -> bool:
        """区域是不是整块落在 inside（包住当前区域的那张轮廓网）里；没有这样的轮廓网时不算。"""
        if inside is None:
            return False
        left, top = (int(value) for value in self.region_stats[int(label), :2])
        x0, y0 = max(0, left - 1), max(0, top - 1)
        x1 = min(self.width, left + int(self.region_stats[int(label), cv2.CC_STAT_WIDTH]) + 1)
        y1 = min(self.height, top + int(self.region_stats[int(label), cv2.CC_STAT_HEIGHT]) + 1)
        region = self.regions[y0:y1, x0:x1] == int(label)
        return bool(region.any()) and bool(inside[y0:y1, x0:x1][region].all())

    def around(self, labels: Iterable[int]) -> list[int]:
        """隔着轮廓线与这组区域相邻的区域（不含自身），不管贴了多少。"""
        group = {int(label) for label in labels}
        return [label for label in self._neighbours(self.across(group)) if label not in group]

    def _neighbours(self, reached: np.ndarray) -> list[int]:
        ring = _dilate(reached)
        ring &= ~self.outline
        return sorted(int(value) for value in np.unique(self.regions[ring]) if value != 0)

    def is_enclosed(self, label: int, inside: Iterable[int] | np.ndarray) -> bool:
        """一块区域隔着轮廓线相邻的区域是否全在 inside 里（它被这些区域围在中间，没有连到外面的背景）。

        inside 可以是一组区域编号，也可以是一幅“里面”的掩膜。
        """
        label = int(label)
        if isinstance(inside, np.ndarray):
            if not inside[self.regions == label].all():
                return False
            group = {int(item) for item in np.unique(self.regions[inside & ~self.outline])}
        else:
            group = {int(item) for item in inside}
        return all(item in group for item in self.around([label]))

    def inside_boxes(self, label: int, outer: Iterable[int]) -> bool:
        """一块区域是不是整块落在某几块区域的外接框（向外放宽两像素）里。"""
        x0, y0, x1, y1 = self.bbox_of([int(label)])
        for other in outer:
            ax0, ay0, ax1, ay1 = self.bbox_of([int(other)])
            if x0 >= ax0 - 2 and y0 >= ay0 - 2 and x1 <= ax1 + 2 and y1 <= ay1 + 2:
                return True
        return False

    def levels_from(self, start: int) -> list[frozenset[int]]:
        """由内向外逐层：每一层的区域集合，第 0 层只有点击的那块区域。"""
        levels: list[frozenset[int]] = [frozenset([start])]
        current = levels[0]
        for _ in range(MAX_LEVELS):
            added = self.attached(current)
            if not added:
                break
            current = current | frozenset(added)
            levels.append(current)
        return levels

    def is_lining(self, inner: Sequence[int], added: Sequence[int]) -> bool:
        """要并进来的区域是不是围着对象的一圈衬底（按钮四周的面板底色、头像四周的边框）。

        衬底把已有区域整个围住、比它们宽出一大截，并且把两圈外接框之间的地方填得很满；
        贴着对象的窄边（英雄的橙色边带）宽度不够，不算衬底。
        """
        x0, y0, x1, y1 = self.bbox_of(inner)
        ax0, ay0, ax1, ay1 = self.bbox_of(added)
        if ax0 > x0 + 1 or ay0 > y0 + 1 or ax1 < x1 - 1 or ay1 < y1 - 1:
            return False  # 没有把这组区域围住
        if max(x0 - ax0, y0 - ay0, ax1 - x1, ay1 - y1) <= LINING_WIDTH:
            return False
        ring = (ax1 - ax0) * (ay1 - ay0) - (x1 - x0) * (y1 - y0)
        return self.area(added) >= LINING_SHARE * ring

    def default_level(self, levels: Sequence[frozenset[int]]) -> int:
        """默认选到最外层，但对象已经有一定大小时，再往外是一圈衬底、范围一下子大出很多、或者伸到了
        外包轮廓以外很远的地方，就停在这里。

        这里不按颜色停：对象上的深色细线、深色边框都可能和背景颜色接近，按颜色停会把对象截在半截。
        和背景同色的大块区域（对象围出来的透空）留到最后再排除。
        """
        index = 0
        while index + 1 < len(levels):
            inner, added = levels[index], levels[index + 1] - levels[index]
            inner_area, added_area = self.area(inner), self.area(added)
            if inner_area >= MIN_OBJECT_AREA:
                if self.is_lining(inner, added):
                    break
                if added_area > max(3 * inner_area, BIG_JUMP_AREA):
                    break
                # 点在对象围出来的透空里时（传送门环的中心），里面这层本身是背景色：对象当然在它的轮廓之外
                distinct = self.area([label for label in inner if not self.is_background(label)])
                if distinct >= MIN_OBJECT_AREA and not self.wraps(inner, added) and self.leaves_outline(inner, added):
                    break
            index += 1
        return index

    def wraps(self, inner: Sequence[int], added: Sequence[int]) -> bool:
        """要并进来的区域是不是把已有的区域四面围住（眼睛四周的脸、透空四周的环、字周围的按钮面）。

        这样的区域一定是对象的一部分：它们贴着已有区域的整圈轮廓，谈不上“伸到外面去”。
        """
        x0, y0, x1, y1 = self.bbox_of(inner)
        ax0, ay0, ax1, ay1 = self.bbox_of(added)
        return ax0 < x0 - 1 and ay0 < y0 - 1 and ax1 > x1 + 1 and ay1 > y1 + 1

    def hugging_band(self, labels: Iterable[int]) -> np.ndarray:
        """这组区域占的像素，加上紧挨着它们的轮廓线（对象内部各部分之间隔着的那道描边）。"""
        own = self.region_mask(labels)
        return own | (_dilate(_dilate(own)) & self.outline)

    def leaves_outline(self, inner: Sequence[int], added: Sequence[int]) -> bool:
        """要并进来的区域是不是大半伸到了对象的范围以外很远的地方。

        英雄外框这种贴着轮廓的窄边只超出两三个像素；紧贴着对象的另一个东西（背景里的色块、挨着的图标、
        底座露出的一角）会伸出去一大截，它不是这个对象的一部分。
        对象的范围先看包住它的轮廓网（环形的另一半在像素上离得很远，但在环的范围内）；
        对象的轮廓并不总是闭合的（深色底上的深色边），包不住时改用它自己的像素加上紧挨着的那圈描边。
        """
        fill = self.fill_of(inner)
        base = fill if fill is not None else self.hugging_band(inner)
        near = cv2.dilate(base.astype(np.uint8), _KERNEL, iterations=HUG_BAND) > 0
        # 对象上的小块（身体上面的顶盖、边角上的小片）隔着一条粗轮廓带，够不着外包轮廓也算是贴着对象；
        # 只有一定大小的区域大半伸到外面，才是紧贴着的另一个东西
        least = max(LEAVING_AREA, int(LEAVING_SHARE * self.area(inner)))
        for label in added:
            if self.area([label]) < least:
                continue
            region = self.regions == int(label)
            if int((region & ~near).sum()) > FOREIGN_SHARE * int(region.sum()):
                return True
        return False

    def fill_of(self, labels: Iterable[int]) -> np.ndarray | None:
        """一组区域的外包轮廓填充后的掩膜（没有包住它们的轮廓网时为 None）。同一个层级只算一次。"""
        key = frozenset(int(label) for label in labels)
        if key not in self._fills:
            self._fills[key] = self.enclosing_outline(labels)
        return self._fills[key]

    def enclosing_outline(self, labels: Sequence[int]) -> np.ndarray | None:
        """包住这组区域、并且紧贴着它们的最大一张轮廓网填充后的掩膜；找不到时返回 None。"""
        touching = self.outlines_touching(labels)
        if not touching:
            return None
        x0, y0, x1, y1 = self.bbox_of(labels)
        margin = max(HUG_MARGIN, max(x1 - x0, y1 - y0) // 2)
        own = self.region_mask(labels)
        own_area = int(own.sum())
        members = np.asarray(sorted(int(label) for label in labels), dtype=np.int64)
        weights = self.region_stats[members, cv2.CC_STAT_AREA]
        centre = (self.region_centroids[members] * weights[:, None]).sum(axis=0) / max(float(weights.sum()), 1.0)
        best: tuple[int, np.ndarray] | None = None
        for component in touching:
            left, top = (int(value) for value in self.edge_stats[component, :2])
            cx, cy = max(0, left - 1), max(0, top - 1)
            cw = min(self.width, left + int(self.edge_stats[component, cv2.CC_STAT_WIDTH]) + 1) - cx
            ch = min(self.height, top + int(self.edge_stats[component, cv2.CC_STAT_HEIGHT]) + 1) - cy
            local = _dilate(self.edge_labels[cy:cy + ch, cx:cx + cw] == component).astype(np.uint8)
            # 外圈和内圈都看：环的外沿和旁边贴着的东西连成一张网时，外圈包着两个东西（太大，下面会排除），
            # 内圈仍然只是这个环围住的范围
            contours, _hierarchy = cv2.findContours(local, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
            for contour in contours:
                if cv2.pointPolygonTest(contour, (float(centre[0] - cx), float(centre[1] - cy)), False) < 0:
                    continue
                filled = np.zeros(local.shape, np.uint8)
                cv2.drawContours(filled, [contour], -1, 255, -1)
                area = int(np.count_nonzero(filled))
                if area == 0 or area > MAX_OBJECT_FRACTION * self.width * self.height:
                    continue
                fx, fy, fw, fh = cv2.boundingRect(contour)
                # 这张网比区域大得多：是包在外面的别的东西
                if fx < x0 - cx - margin or fy < y0 - cy - margin or fx + fw > x1 - cx + margin or fy + fh > y1 - cy + margin:
                    continue
                full = np.zeros((self.height, self.width), bool)
                full[cy:cy + ch, cx:cx + cw] = filled > 0
                # 这组区域最多只有一小部分在这张网之外：它没有把对象整个包住。
                # 允许一小部分，是因为两个对象贴死时对象边上那一块会和对方的轮廓连成一块
                if int((own & ~full).sum()) > OUTSIDE_SHARE * own_area:
                    continue
                if best is None or area > best[0]:
                    best = (area, full)
        return None if best is None else best[1]

    def looks_like_background(self, inside: np.ndarray, keep: Iterable[int]) -> np.ndarray:
        """inside 里被它围住、不属于 keep 这些区域、平均颜色又和背景很接近的区域占的像素。"""
        keep = {int(label) for label in keep}
        labels = [
            int(label) for label in np.unique(self.regions[inside & ~self.outline])
            if label and label not in keep and self.is_background(int(label)) and self.is_enclosed(int(label), inside)
        ]
        if not labels:
            return np.zeros((self.height, self.width), bool)
        close = np.ones(len(labels), bool)
        return self.region_mask([label for label, hit in zip(labels, close) if hit])

    def drop_background(self, mask: np.ndarray, centers: np.ndarray) -> np.ndarray:
        """掩膜内部被对象围住、又和背景（或周围的底色）同色的区域是透空的部分：从掩膜里去掉。"""
        if mask.shape[0] < 2 or mask.shape[1] < 2:
            return mask
        count, labels, stats, _centroids = cv2.connectedComponentsWithStats((~mask).astype(np.uint8), connectivity=4)
        edge = np.concatenate([labels[0].ravel(), labels[-1].ravel(), labels[:, 0].ravel(), labels[:, -1].ravel()])
        outside = set(int(value) for value in np.unique(edge))
        result = mask.copy()
        for label in range(1, count):
            if label in outside or stats[label, cv2.CC_STAT_AREA] < MIN_HOLE_AREA:
                continue
            mean = self.lab[labels == label].mean(axis=0, keepdims=True)
            if float(_distance_to(mean, centers)[0]) < BACKGROUND_COLOR_DISTANCE:
                result[labels == label] = False
        return result


def _run_grabcut(image: np.ndarray, state: np.ndarray) -> np.ndarray:
    """按 GrabCut 的初值 state（cv2.GC_*）在 image 上分割，返回前景掩膜。

    范围里没有背景可学、或者 GrabCut 本身出错时，原样返回初值里的前景。
    """
    initial = (state == cv2.GC_FGD) | (state == cv2.GC_PR_FGD)
    if min(image.shape[:2]) < MIN_BOX_SIDE or not (state == cv2.GC_BGD).any() or not initial.any():
        return initial
    state = state.copy()
    # OpenCV 的 GrabCut 用的是全局随机数发生器：不固定种子的话同样的输入每次分出来的结果都不一样
    cv2.setRNGSeed(GRABCUT_SEED)
    background_model, foreground_model = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
    try:
        cv2.grabCut(
            np.ascontiguousarray(image), state, None, background_model, foreground_model,
            GRABCUT_ITERATIONS, cv2.GC_INIT_WITH_MASK,
        )
    except cv2.error:
        return initial
    return (state == cv2.GC_FGD) | (state == cv2.GC_PR_FGD)


def _grabcut_around(box: tuple[int, int, int, int], reach: int, size: tuple[int, int]) -> tuple[tuple[int, int, int, int], np.ndarray]:
    """准备一次 GrabCut：返回 (裁剪范围 left, top, right, bottom, 初值)。

    box 是对象的外接框（右下不含）。box 向外 reach 像素以内是“可能是对象”，再外面留一圈确定的背景
    给 GrabCut 学习背景颜色。
    """
    x0, y0, x1, y1 = box
    outer = max(8, (x1 - x0 + y1 - y0) // 5)
    left, top = max(0, x0 - reach - outer), max(0, y0 - reach - outer)
    right, bottom = min(size[1], x1 + reach + outer), min(size[0], y1 + reach + outer)
    state = np.zeros((bottom - top, right - left), np.uint8)  # GC_BGD 就是 0
    inner_x0, inner_y0 = max(0, x0 - reach - left), max(0, y0 - reach - top)
    inner_x1, inner_y1 = max(0, x1 + reach - left), max(0, y1 + reach - top)
    state[inner_y0:inner_y1, inner_x0:inner_x1] = cv2.GC_PR_FGD
    return (left, top, right, bottom), state


def _nearby_background(outlines: FrameOutlines, mask: np.ndarray, inner: int = 2, outer: int = 8) -> np.ndarray:
    """判断透空部分时用的背景颜色中心：对象紧邻的外围一圈（离 mask inner 到 outer 像素）的颜色的中心，
    加上整幅画面的背景中心。

    对象常常放在和自己颜色不同的底座或面板上，只看画面边缘的背景会漏掉这些透空；
    画面里带纹理时，对象围出来的那一小块背景也未必和画面边缘的背景算得上同色。
    """
    dense = mask.astype(np.uint8)
    ring = cv2.dilate(dense, _KERNEL, iterations=outer) > 0
    ring &= ~cv2.dilate(dense, _KERNEL, iterations=inner).astype(bool)
    if int(ring.sum()) < 50:
        return outlines.background
    return np.vstack([outlines.background, _color_centers(outlines.lab[ring], BACKGROUND_COLORS)])


def _keep_seeded_components(mask: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """只保留与 seeds 重叠的前景块，其余的是噪声或别的对象。"""
    count, labels = cv2.connectedComponents(mask.astype(np.uint8), connectivity=8)
    if count <= 2:
        return mask
    keep = np.zeros(count, bool)
    keep[np.unique(labels[seeds & mask])] = True
    keep[0] = False
    return keep[labels]


def _to_selection(mask: np.ndarray) -> Selection:
    x0, y0, x1, y1 = _mask_bbox(mask)
    return Selection((x0, y0, x1, y1), np.ascontiguousarray(mask[y0:y1, x0:x1]))


def _clamp_point(point: tuple[int, int], width: int, height: int) -> tuple[int, int]:
    return min(max(int(point[0]), 0), width - 1), min(max(int(point[1]), 0), height - 1)


def _disc(shape: tuple[int, ...], point: tuple[int, int], radius: int) -> np.ndarray:
    disc = np.zeros(tuple(shape[:2]), np.uint8)
    cv2.circle(disc, _clamp_point(point, shape[1], shape[0]), radius, 255, -1)
    return disc > 0


def select_by_click(
    image: np.ndarray, point: tuple[int, int], *, level: int = 0, outlines: FrameOutlines | None = None
) -> Selection:
    """点一下选出整个对象。

    level 是相对默认层的偏移：负数往里（选内一层），正数往外（选外一层），超出范围时停在最内/最外层。
    outlines 给出时复用（同一张画面多次点击），否则按 image 新建一个。
    """
    outlines = FrameOutlines(image) if outlines is None else outlines
    x, y = _clamp_point(point, outlines.width, outlines.height)
    start = outlines.region_at((x, y))
    if not start:
        raise SelectionError("点击的位置在背景上：请点在对象里面，或者拖一个框把对象框住")
    levels = outlines.levels_from(start)
    default = outlines.default_level(levels)
    index = min(len(levels) - 1, max(0, default + int(level)))
    picked = levels[index]
    skeleton = outlines.fill_of(picked)
    if skeleton is None:
        # 没有包住它的轮廓网：区域加上紧挨着的轮廓线就是骨架
        skeleton = outlines.region_mask(picked) | (_dilate(outlines.region_mask(picked)) & outlines.outline)
    # 对象围出来的透空（传送门环的中心）和背景同色、又有一定大小：不算对象。必须是被选中的区域围在中间的
    # 才算：对象自己的深色边框、白色的眼睛都可能碰巧和背景颜色接近，它们总有一面挨着外面的背景；
    # 小块的同色区域多半是对象上的深色线条，留给最后一步按“被围住的透空”判断。
    # “和背景同色”除了看画面边缘的背景，也看对象紧邻的外围：带纹理的画面里，透空露出来的那一小块背景
    # 未必和画面边缘的颜色算得上一样
    surroundings = _nearby_background(outlines, skeleton, inner=4, outer=10)

    def shows_background(label: int) -> bool:
        return outlines.is_background(label) or float(
            _distance_to(outlines.region_colors[label : label + 1], surroundings)[0]
        ) < BACKGROUND_COLOR_DISTANCE

    see_through = [
        label for label in picked
        if shows_background(label)
        and (outlines.area([label]) >= MIN_OBJECT_AREA or (label == start and len(picked) > 1))
        and outlines.is_enclosed(label, picked)
    ]
    if see_through:
        # 透空里被噪声切碎的小块（整块落在透空的范围里、和透空挨着）也是透空；围着透空的细环不算
        see_through += [
            label for label in picked
            if label not in see_through and outlines.inside_boxes(label, see_through)
            and any(hole in outlines.around([label]) for hole in see_through)
        ]
    object_regions = [label for label in picked if label not in see_through] or list(picked)
    seeds = outlines.region_mask(object_regions)
    # 轮廓网填充时会把它围住的东西一起填进来。不属于对象、颜色又像背景（或者像紧邻的底色）的区域是透空：
    # 明确告诉 GrabCut 那里是背景，否则它会按“连贯”把那里填成对象
    not_object = outlines.looks_like_background(skeleton, object_regions)
    not_object |= outlines.region_mask([label for label in picked if label not in object_regions])
    # 种子向里收一像素，边界交给 GrabCut 按颜色定（加粗过的轮廓线最外面那一圈其实已经在对象外面）
    core = _erode(seeds)
    seeds = core if core.any() else seeds
    box = _mask_bbox(skeleton)
    reach = max(MIN_GROWTH, int(GROWTH_RATIO * max(box[2] - box[0], box[3] - box[1])))
    if index < default:
        reach = 0  # 选内一层：只取这一层的轮廓，不再按颜色向外长
    elif index == default and level > 0:
        reach *= 1 + int(level)  # 已经是最外层：再让 GrabCut 向外多看一些
    (left, top, right, bottom), state = _grabcut_around(box, reach, (outlines.height, outlines.width))
    allowed = _dilate(state == cv2.GC_PR_FGD)  # 按颜色往外长只在这个范围里
    state[not_object[top:bottom, left:right]] = cv2.GC_BGD
    state[seeds[top:bottom, left:right]] = cv2.GC_FGD
    grown = np.zeros((outlines.height, outlines.width), bool)
    grown[top:bottom, left:right] = _run_grabcut(image[top:bottom, left:right], state) & allowed
    mask = grown | seeds
    mask = cv2.morphologyEx(mask.astype(np.uint8), cv2.MORPH_CLOSE, _KERNEL) > 0
    mask = _keep_seeded_components(mask, seeds)
    # GrabCut 倾向于把被围住的地方填满：不在对象区域里、被对象围住、又和背景同色的区域照样去掉
    enclosed = outlines.looks_like_background(mask, object_regions)
    if int(enclosed.sum()) < 0.8 * int(mask.sum()):
        mask &= ~enclosed
    mask = outlines.drop_background(mask, _nearby_background(outlines, mask))
    return _to_selection(mask)


def select_by_box(image: np.ndarray, rect: tuple[int, int, int, int]) -> Selection:
    """粗略框一下：框里按颜色分出对象（GrabCut），贴着框边的背景不保留。

    rect 是 (x0, y0, x1, y1)，右下不含。
    """
    height, width = image.shape[:2]
    x0, y0 = max(0, min(int(rect[0]), int(rect[2]))), max(0, min(int(rect[1]), int(rect[3])))
    x1, y1 = min(width, max(int(rect[0]), int(rect[2]))), min(height, max(int(rect[1]), int(rect[3])))
    if x1 - x0 < MIN_BOX_SIDE or y1 - y0 < MIN_BOX_SIDE:
        raise SelectionError(f"框太小（{x1 - x0}x{y1 - y0}）：请把对象整个框在里面")
    outlines = FrameOutlines(image)
    margin = max(8, (x1 - x0 + y1 - y0) // 5)
    left, top = max(0, x0 - margin), max(0, y0 - margin)
    right, bottom = min(width, x1 + margin), min(height, y1 + margin)
    state = np.zeros((bottom - top, right - left), np.uint8)
    state[y0 - top:y1 - top, x0 - left:x1 - left] = cv2.GC_PR_FGD
    foreground = np.zeros((height, width), bool)
    foreground[top:bottom, left:right] = _run_grabcut(image[top:bottom, left:right], state)
    # 框边上被当成前景的背景碎块：基本不在框里的、太小的，都去掉
    count, labels, stats, _centroids = cv2.connectedComponentsWithStats(foreground.astype(np.uint8), connectivity=8)
    keep = np.zeros(count, bool)
    for label in range(1, count):
        lx, ly, lw, lh, area = (int(value) for value in stats[label])
        if area < MIN_COMPONENT_AREA:
            continue
        inside = max(0, min(x1, lx + lw) - max(x0, lx)) * max(0, min(y1, ly + lh) - max(y0, ly))
        keep[label] = inside >= 0.6 * area
    seeds = keep[labels] if count > 1 else foreground
    mask = cv2.morphologyEx(seeds.astype(np.uint8), cv2.MORPH_CLOSE, _KERNEL) > 0
    seeds &= mask
    mask = _keep_seeded_components(mask, seeds)
    # GrabCut 倾向于把被围住的地方填满（环形图标中间露出的底色）：被前景围住、又和背景同色的区域照样去掉
    enclosed = outlines.looks_like_background(mask, ())
    if int(enclosed.sum()) < 0.8 * int(mask.sum()):
        mask &= ~enclosed
    mask = outlines.drop_background(mask, _nearby_background(outlines, mask))
    return _to_selection(mask)


def refine_selection(
    image: np.ndarray,
    selection: Selection,
    *,
    add: Sequence[tuple[int, int]] = (),
    remove: Sequence[tuple[int, int]] = (),
    outlines: FrameOutlines | None = None,
) -> Selection:
    """在已有选区上修正：add 里的点补进对象，remove 里的点从对象里去掉（周围同色的部分跟着变）。"""
    if not add and not remove:
        return selection
    outlines = FrameOutlines(image) if outlines is None else outlines
    shape = (outlines.height, outlines.width)
    current = selection.full_mask(shape)
    seeds = _erode(current)
    if not seeds.any():
        seeds = current
    removed = np.zeros(shape, bool)
    for point in remove:
        # 去掉的是点中的那一块（眼睛、挂件），不是只有指尖那么大的一圈
        label = outlines.region_at(point)
        removed |= outlines.region_mask([label]) if label else np.zeros(shape, bool)
        removed |= _disc(shape, point, SEED_RADIUS)
    for point in add:
        seeds |= _disc(shape, point, SEED_RADIUS)
    seeds &= ~removed
    box = _mask_bbox(seeds | current)
    reach = max(MIN_GROWTH, int(GROWTH_RATIO * max(box[2] - box[0], box[3] - box[1])))
    (left, top, right, bottom), state = _grabcut_around(box, reach, shape)
    allowed = _dilate(state == cv2.GC_PR_FGD)  # 按颜色往外长只在这个范围里
    state[removed[top:bottom, left:right]] = cv2.GC_BGD
    state[seeds[top:bottom, left:right]] = cv2.GC_FGD
    foreground = np.zeros(shape, bool)
    foreground[top:bottom, left:right] = _run_grabcut(image[top:bottom, left:right], state) & allowed
    mask = foreground & ~removed
    if remove and not add:
        mask &= current  # 去掉只是在原有选区里做减法，不能顺手把别的地方加回来
    elif add and not remove:
        mask |= current  # 补上只是在原有选区里做加法
    mask = cv2.morphologyEx(mask.astype(np.uint8), cv2.MORPH_CLOSE, _KERNEL) > 0
    mask = _keep_seeded_components(mask, seeds)
    if not add:
        # 用户明确补上的部分不再按透空规则去掉
        mask = outlines.drop_background(mask, _nearby_background(outlines, mask))
    return _to_selection(mask)