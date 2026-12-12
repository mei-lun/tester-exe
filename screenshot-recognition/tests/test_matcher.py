"""匹配器：多目标、多姿态、阈值、类内 NMS、输入校验，以及与文档参考写法的等价性。"""
from __future__ import annotations

import math
import random
import time

import cv2
import numpy as np
import pytest
from synthetic_scene import CATEGORIES, Placement, compose, make_background, make_sprite, perturb

from screenshot_recognition import matcher as M
from screenshot_recognition.matcher import (
    MAX_CANDIDATES_PER_TEMPLATE,
    Matcher,
    Template,
    box_iou,
    nms,
    template_candidates,
)
from screenshot_recognition.models import Frame, InvalidImageError

SIZE = (800, 480)
# enemy 与 enemy_attack 是同一类别 "enemy" 的两种姿态，其余精灵各成一个类别。
NAMES = ["enemy", "enemy_attack", "hero", "confirm_button", "cancel_button", "item", "portal"]
CATEGORIES_IN_SCENE = {CATEGORIES[name] for name in NAMES}
SOURCE_POSITIONS = {
    "enemy": (60, 60),
    "enemy_attack": (200, 60),
    "hero": (340, 60),
    "portal": (460, 60),
    "confirm_button": (60, 260),
    "cancel_button": (240, 260),
    "item": (420, 260),
}


def placements_at(offset=(0, 0), names=NAMES):
    return [Placement(name, SOURCE_POSITIONS[name][0] + offset[0], SOURCE_POSITIONS[name][1] + offset[1]) for name in names]


def crop(scene, placement, margin=0):
    """从画面上按“用户框选”的方式裁出模板；margin 是框四周多带的背景像素。"""
    sprite = make_sprite(placement.sprite)
    x, y = placement.x - margin, placement.y - margin
    width, height = sprite.width + 2 * margin, sprite.height + 2 * margin
    return scene[y : y + height, x : x + width].copy()


SOURCE, _ = compose(*SIZE, placements_at(), seed=11)
SOURCE_PLACEMENTS = {placement.sprite: placement for placement in placements_at()}


def template_for(name, *, threshold=0.86, margin=0, category=None, display_name=None):
    crop_image = crop(SOURCE, SOURCE_PLACEMENTS[name], margin)
    category_id = category or CATEGORIES[name]
    return Template(f"tpl-{name}", category_id, display_name or category_id, crop_image, threshold)


def build_matcher(names=NAMES, **kwargs):
    return Matcher([template_for(name, threshold=kwargs.pop("threshold", 0.86)) for name in names], **kwargs)


def target_scene(names=NAMES, **perturb_kwargs):
    """与模板来源不同的背景，对象整体平移过的目标画面。

    返回 (画面, {精灵名: 真值框})；真值框按精灵而不是类别记录，
    因为同一类别可以有多个对象。
    """
    image, truths = compose(*SIZE, placements_at((7, 5), names), seed=22)
    if perturb_kwargs:
        image = perturb(image, **perturb_kwargs)
    placements = {placement.sprite: placement for placement in placements_at((7, 5), names)}
    boxes = {name: (p.x, p.y, make_sprite(name).width, make_sprite(name).height) for name, p in placements.items()}
    assert [box for _, box in truths] == [boxes[name] for name in names]
    return image, boxes


def by_category(result):
    grouped: dict[str, list] = {}
    for detection in result.detections:
        grouped.setdefault(detection.category_id, []).append(detection)
    return grouped


def assert_scene_detected(matcher, image, boxes, names):
    """每个对象恰好产生一个框，位置与真值一致，且没有额外的误检。"""
    grouped = by_category(matcher.detect(Frame.create(1, image)))
    for name in names:
        # 同一类别可以有多个对象（例如敌人的两种姿态），按命中的模板逐个核对。
        detections = [d for d in grouped.get(CATEGORIES[name], []) if d.template_id == f"tpl-{name}"]
        assert len(detections) == 1, f"{name} 应恰好检出一次，实际 {[(d.bbox, round(d.score, 4)) for d in detections]}"
        assert detections[0].bbox == boxes[name]
    assert sum(len(items) for items in grouped.values()) == len(names), "不应有额外的误检"


def test_detects_every_object_at_its_position_with_metadata():
    image, boxes = target_scene()
    result = build_matcher().detect(Frame.create(42, image))
    grouped = by_category(result)
    assert set(grouped) == CATEGORIES_IN_SCENE
    for name, box in boxes.items():
        category = CATEGORIES[name]
        (detection,) = [d for d in grouped[category] if d.template_id == f"tpl-{name}"]
        assert detection.bbox == box, f"{name} 的框应与粘贴位置一致"
        assert detection.category_name == category
        assert detection.score > 0.9
        assert detection.center == (box[0] + box[2] // 2, box[1] + box[3] // 2)


def test_identical_pixels_score_one():
    image, _ = compose(*SIZE, placements_at((300, 150), ["hero"]), seed=11)  # 同一背景
    result = build_matcher(["hero"]).detect(Frame.create(1, image))
    assert [d.bbox for d in result.detections] == [(640, 210, 44, 44)]
    assert result.detections[0].score == pytest.approx(1.0, abs=1e-5)


def test_multiple_instances_of_one_category_are_all_returned():
    placements = [Placement("enemy", 40, 40), Placement("enemy", 400, 90), Placement("enemy", 700, 400)]
    image, _ = compose(*SIZE, placements, seed=3)
    detections = build_matcher(["enemy"]).detect(Frame.create(1, image)).detections
    assert sorted(d.bbox for d in detections) == sorted((p.x, p.y, 44, 44) for p in placements)


def test_no_hit_returns_empty_detections_but_reports_best_score():
    image = make_background(*SIZE, seed=77)
    result = build_matcher().detect(Frame.create(9, image))
    assert result.detections == ()
    assert result.to_dict()["detections"] == []
    assert set(result.category_stats) == CATEGORIES_IN_SCENE
    for stat in result.category_stats.values():
        assert math.isfinite(stat.best_score) and stat.best_score < stat.threshold
        assert stat.kept == 0 and stat.candidates == 0


def test_threshold_decides_whether_a_weak_match_counts():
    image, _ = target_scene(["portal"])  # 传送门带透明中心，换背景后分数最低
    low = build_matcher(["portal"]).detect(Frame.create(1, image)).detections
    high = build_matcher(["portal"], threshold=0.9999).detect(Frame.create(1, image)).detections
    assert len(low) == 1 and 0.86 <= low[0].score < 0.9999
    assert high == ()


def test_new_pose_is_missed_until_its_template_is_added():
    image, boxes = target_scene(["enemy_attack"])
    without = build_matcher(["enemy"]).detect(Frame.create(1, image))
    assert without.detections == ()
    assert 0.5 < without.category_stats["enemy"].best_score < 0.86, "另一个姿态相似但不达标"
    both = Matcher(
        [template_for("enemy", category="enemy"), template_for("enemy_attack", category="enemy")]
    ).detect(Frame.create(1, image))
    assert [(d.bbox, d.template_id) for d in both.detections] == [(boxes["enemy_attack"], "tpl-enemy_attack")]


def test_same_object_hit_by_two_pose_templates_is_reported_once():
    image, boxes = target_scene(["enemy"])
    matcher = Matcher([template_for("enemy", category="enemy"), template_for("enemy_attack", category="enemy")])
    result = matcher.detect(Frame.create(1, image))
    assert [(d.bbox, d.template_id) for d in result.detections] == [(boxes["enemy"], "tpl-enemy")]


def test_overlapping_boxes_of_different_categories_are_both_returned():
    # 两个对象的框有重叠，但可见像素互不遮挡。
    placements = [Placement("enemy", 300, 200), Placement("item", 340, 240)]
    assert box_iou((300, 200, 44, 44), (340, 240, 28, 28)) > 0
    image, _ = compose(*SIZE, placements, seed=8)
    grouped = by_category(build_matcher(["enemy", "item"]).detect(Frame.create(1, image)))
    assert {category: [d.bbox for d in items] for category, items in grouped.items()} == {
        "enemy": [(300, 200, 44, 44)],
        "item": [(340, 240, 28, 28)],
    }


def test_results_are_sorted_by_score_and_stay_inside_the_frame():
    image, _ = target_scene()
    result = build_matcher().detect(Frame.create(1, image))
    scores = [d.score for d in result.detections]
    assert scores == sorted(scores, reverse=True)
    for detection in result.detections:
        x, y, width, height = detection.bbox
        assert 0 <= x and 0 <= y and x + width <= SIZE[0] and y + height <= SIZE[1]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"noise": 10, "seed": 1},
        {"brightness": 40},
        {"blur": 3},
        {"noise": 4, "blur": 3, "brightness": 20, "seed": 2},
    ],
)
def test_tolerates_capture_noise_brightness_and_blur(kwargs):
    image, boxes = target_scene(**kwargs)
    assert_scene_detected(build_matcher(), image, boxes, NAMES)


def test_template_cropped_with_background_margin_still_matches():
    image, boxes = target_scene()
    matcher = Matcher([template_for(name, margin=3) for name in NAMES])
    grouped = by_category(matcher.detect(Frame.create(1, image)))
    for name, box in boxes.items():
        (detection,) = [d for d in grouped[CATEGORIES[name]] if d.template_id == f"tpl-{name}"]
        assert detection.bbox == (box[0] - 3, box[1] - 3, box[2] + 6, box[3] + 6)
        assert detection.score > 0.9


def test_color_keeps_same_shape_different_color_buttons_apart():
    # 确认/取消按钮形状完全相同，只有颜色不同：保留颜色时混淆分明显更低。
    scene, _ = compose(*SIZE, [Placement("confirm_button", 300, 200)], seed=5)
    with_color = build_matcher(["cancel_button"]).detect(Frame.create(1, scene)).category_stats["cancel_button"]
    in_gray = build_matcher(["cancel_button"], preserve_color=False).detect(Frame.create(1, scene)).category_stats["cancel_button"]
    assert 0.5 < with_color.best_score < 0.7
    assert in_gray.best_score > with_color.best_score + 0.1
    assert with_color.kept == in_gray.kept == 0


def test_grayscale_mode_still_finds_textured_objects():
    names = ["enemy", "hero", "item"]
    image, boxes = target_scene(names)
    assert_scene_detected(build_matcher(names, preserve_color=False), image, boxes, names)


def test_invalid_frame_raises():
    matcher = build_matcher(["hero"])
    for bad in (np.zeros((10, 10), np.uint8), np.zeros((10, 10, 3), np.float32), np.zeros((0, 10, 3), np.uint8), "not an array"):
        with pytest.raises(InvalidImageError):
            matcher.match(bad)


def test_template_larger_than_frame_is_skipped_without_breaking_others():
    big = Template("tpl-big", "hero", "hero", SOURCE[0:400, 0:600].copy(), 0.86)
    image, boxes = target_scene(["hero"])
    matcher = Matcher([big, template_for("hero")])
    result = matcher.detect(Frame.create(1, image))
    assert [d.bbox for d in result.detections] == [boxes["hero"]]


def test_flat_template_is_refused():
    flat = Template("tpl-flat", "hero", "hero", np.full((20, 20, 3), 90, np.uint8), 0.86)
    matcher = Matcher([flat, template_for("hero")])
    assert matcher.skipped_templates == {"tpl-flat": "近似纯色，响应不稳定"}
    assert [t.template_id for t in matcher.templates] == ["tpl-hero"]


def test_candidate_cap_bounds_the_response_of_a_flat_template():
    # 纯色模板贴到纯色区域上，每个位置的相似度都是 1.0；候选数必须有界。
    frame = np.full((200, 300, 3), 90, np.uint8)
    template = np.full((20, 20, 3), 90, np.uint8)
    candidates = template_candidates(frame, template, "c", "t", 0.86)
    assert len(candidates) == MAX_CANDIDATES_PER_TEMPLATE
    assert all(c["score"] == 1.0 for c in candidates)
    assert len({c["bbox"] for c in candidates}) == MAX_CANDIDATES_PER_TEMPLATE


def test_constructor_rejects_bad_arguments():
    with pytest.raises(ValueError):
        Matcher([], nms_iou_threshold=0)
    with pytest.raises(ValueError):
        Matcher([], nms_iou_threshold=1.5)
    with pytest.raises(ValueError):
        Matcher([template_for("hero", threshold=1.2)])
    with pytest.raises(ValueError):
        Matcher([template_for("hero", threshold=0.8), template_for("enemy", threshold=0.9, category="hero")])
    with pytest.raises(ValueError):
        Matcher([template_for("hero"), template_for("enemy", category="hero", display_name="英雄")])


def test_category_name_comes_from_the_category_not_from_the_template():
    matcher = Matcher([template_for("hero", display_name="英雄")])
    (detection,) = matcher.match(SOURCE)
    assert (detection.category_id, detection.category_name) == ("hero", "英雄")


def test_detect_builds_structured_result_with_timing_and_stats():
    image, _ = target_scene(["hero", "enemy"])
    captured_at = time.monotonic()
    result = build_matcher(["hero", "enemy"]).detect(Frame.create(1042, image, captured_at=captured_at))
    assert result.frame_sequence == 1042
    assert result.image_size == SIZE
    assert result.processing_ms > 0
    assert result.captured_at_monotonic == captured_at
    assert result.processed_at_monotonic >= result.captured_at_monotonic
    assert result.frame_age_ms >= result.processing_ms - 1e-6
    assert set(result.category_stats) == {"hero", "enemy"}
    assert all(stat.kept == 1 and stat.candidates >= 1 for stat in result.category_stats.values())
    assert "category_stats" not in result.to_dict()


def test_empty_matcher_matches_nothing():
    assert Matcher([]).detect(Frame.create(1, SOURCE)).detections == ()


class TestNms:
    def candidate(self, category, score, box, template="t"):
        return {"category_id": category, "template_id": template, "score": score, "bbox": box}

    def test_keeps_highest_scoring_and_drops_overlapping_lower_one(self):
        best = self.candidate("enemy", 0.95, (10, 10, 40, 40))
        worse = self.candidate("enemy", 0.90, (20, 12, 40, 40))
        far = self.candidate("enemy", 0.88, (300, 300, 40, 40))
        assert nms([worse, far, best], 0.35) == [best, far]

    def test_does_not_suppress_across_categories(self):
        a = self.candidate("enemy", 0.95, (10, 10, 40, 40))
        b = self.candidate("hero", 0.70, (12, 11, 40, 40))
        assert nms([a, b], 0.35) == [a, b]

    def test_keeps_two_touching_instances(self):
        left = self.candidate("enemy", 0.95, (10, 10, 40, 40))
        right = self.candidate("enemy", 0.93, (50, 10, 40, 40))
        assert nms([left, right], 0.35) == [left, right]

    def test_suppression_uses_the_configured_iou_threshold(self):
        a = self.candidate("enemy", 0.95, (10, 10, 40, 40))
        b = self.candidate("enemy", 0.93, (34, 10, 40, 40))  # IoU = 6/74 ≈ 0.081
        assert nms([a, b], 0.05) == [a]
        assert nms([a, b], 0.35) == [a, b]

    def test_a_suppressed_box_no_longer_suppresses_others(self):
        # 贪心 NMS：b 被 a 压制后就退出比较，所以 c 只和 a 比较（IoU 低于门槛，保留）。
        a = self.candidate("enemy", 0.99, (0, 0, 40, 40))
        b = self.candidate("enemy", 0.97, (6, 0, 40, 40))
        c = self.candidate("enemy", 0.96, (12, 0, 40, 40))
        kept = nms([c, b, a], 0.6)
        assert [(x["score"], x["bbox"]) for x in kept] == [(0.99, (0, 0, 40, 40)), (0.96, (12, 0, 40, 40))]

    def test_iou_threshold_decides_how_far_suppression_reaches(self):
        # a 与 c 的 IoU = 1120/2080 ≈ 0.538。
        a = self.candidate("enemy", 0.99, (0, 0, 40, 40))
        c = self.candidate("enemy", 0.96, (12, 0, 40, 40))
        assert [x["score"] for x in nms([c, a], 0.5)] == [0.99]
        assert [x["score"] for x in nms([c, a], 0.55)] == [0.99, 0.96]

    def test_input_order_does_not_change_the_result(self):
        rng = random.Random(4)
        candidates = []
        for index in range(120):
            category = rng.choice(["a", "b", "c"])
            x, y = rng.randrange(0, 300), rng.randrange(0, 300)
            candidates.append(self.candidate(category, rng.random(), (x, y, 50, 50), f"t{index % 7}"))
        shuffled = candidates[:]
        rng.shuffle(shuffled)
        assert nms(shuffled, 0.35) == nms(candidates, 0.35)

    def test_matches_the_reference_implementation(self):
        def reference_nms(items, iou_threshold):
            kept = []
            for category_id in {item["category_id"] for item in items}:
                pending = sorted(
                    (x for x in items if x["category_id"] == category_id),
                    key=lambda x: x["score"],
                    reverse=True,
                )
                while pending:
                    best = pending.pop(0)
                    kept.append(best)
                    pending = [x for x in pending if box_iou(best["bbox"], x["bbox"]) <= iou_threshold]
            return sorted(kept, key=lambda x: x["score"], reverse=True)

        rng = random.Random(11)
        for trial in range(40):
            items = []
            for _ in range(rng.randrange(0, 90)):
                x, y = rng.randrange(0, 200), rng.randrange(0, 200)
                score = round(rng.random(), 6) + trial + 1  # 全局唯一，避免并列带来的顺序歧义
                items.append(self.candidate(rng.choice(["a", "b"]), score, (x, y, rng.randrange(10, 60), rng.randrange(10, 60)), "t"))
            assert nms(items, 0.35) == reference_nms(items, 0.35)

    def test_empty_input(self):
        assert nms([], 0.35) == []


def test_box_iou_values():
    assert box_iou((0, 0, 10, 10), (0, 0, 10, 10)) == pytest.approx(1.0)
    assert box_iou((0, 0, 10, 10), (20, 20, 10, 10)) == 0.0
    assert box_iou((0, 0, 10, 10), (5, 0, 10, 10)) == pytest.approx(50 / 150)
    assert box_iou((0, 0, 0, 0), (0, 0, 0, 0)) == 0.0


def _reference_peaks(scores: np.ndarray, threshold: float) -> list[tuple[int, int]]:
    """文档里的写法：3x3 膨胀后取局部最大值。"""
    local_max = cv2.dilate(scores, np.ones((3, 3), dtype=np.uint8))
    mask = np.isfinite(scores) & (scores >= threshold) & (scores >= local_max - 1e-6)
    ys, xs = np.where(mask)
    return sorted((int(x), int(y)) for x, y in zip(xs, ys))


def _run_on_scores(monkeypatch, scores, threshold):
    monkeypatch.setattr(M.cv2, "matchTemplate", lambda frame, template, method: scores)
    got, best = M._match_template(np.zeros((4, 4, 3), np.uint8), np.zeros((4, 4, 3), np.uint8), "c", "t", threshold)
    return got, best


def _random_maps(seed: int, count: int):
    rng = np.random.default_rng(seed)
    for trial in range(count):
        height, width = int(rng.integers(5, 140)), int(rng.integers(5, 180))
        kind = trial % 5
        if kind == 0:
            scores = rng.normal(0.5, 0.1, (height, width))
        elif kind == 1:
            scores = np.round(rng.normal(0.5, 0.1, (height, width)), 1)  # 大量并列，形成平台
        elif kind == 2:
            scores = rng.normal(0.5, 0.005, (height, width))
            for _ in range(3):
                scores[int(rng.integers(0, height)), int(rng.integers(0, width))] = 0.95
        elif kind == 3:
            scores = np.full((height, width), 0.6)
            for _ in range(int(rng.integers(1, 6))):
                scores[int(rng.integers(0, height)), int(rng.integers(0, width))] = 0.95
        else:
            scores = rng.integers(0, 2, (height, width)) * 1.0
        yield scores.astype(np.float32), float(rng.choice([0.5, 0.7, 0.9]))


def test_peak_extraction_matches_the_dilate_formulation(monkeypatch):
    """OpenCV 的 TM_CCOEFF_NORMED 只产生有限值；在有限响应图上必须与文档写法逐点一致。"""
    compared = capped = 0
    for scores, threshold in _random_maps(seed=20261206, count=600):
        got, best = _run_on_scores(monkeypatch, scores, threshold)
        assert best == pytest.approx(float(np.max(scores)))
        # 阈值比较按 float32 进行（与实现一致）：恰好等于阈值的分数算通过。
        threshold32 = float(np.float32(threshold))
        assert all(c["score"] == scores[c["bbox"][1], c["bbox"][0]] and c["score"] >= threshold32 for c in got)
        reference = _reference_peaks(scores, threshold)
        if len(reference) <= MAX_CANDIDATES_PER_TEMPLATE:
            compared += 1
            assert sorted((c["bbox"][0], c["bbox"][1]) for c in got) == reference
        else:
            # 峰值太多时只保留分数最高的一批：必须是参考结果的子集，且恰好是前 N 名的分数。
            capped += 1
            points = {(c["bbox"][0], c["bbox"][1]) for c in got}
            assert len(got) == MAX_CANDIDATES_PER_TEMPLATE and points <= set(reference)
            top = sorted((float(scores[y, x]) for x, y in reference), reverse=True)
            assert min(c["score"] for c in got) >= top[MAX_CANDIDATES_PER_TEMPLATE - 1]
    assert compared > 100 and capped > 20, "测试数据应同时覆盖普通情况和触发上限的情况"


def test_peak_extraction_takes_the_same_result_on_both_paths(monkeypatch):
    """过阈值点少时逐点判定，多时整图膨胀：两条路径对同一响应图必须给出同样的峰值。"""
    rng = np.random.default_rng(99)
    for trial in range(120):
        height, width = int(rng.integers(6, 90)), int(rng.integers(6, 120))
        scores = rng.normal(0.5, 0.2, (height, width)).astype(np.float32)
        if trial % 3 == 0:
            scores[scores > 0.6] = 0.6  # 平台
        threshold = 0.45 if trial % 2 else 0.7
        monkeypatch.setattr(M, "_GATHER_LIMIT", 10**9)
        gathered, _ = _run_on_scores(monkeypatch, scores, threshold)
        monkeypatch.setattr(M, "_GATHER_LIMIT", 0)
        dilated, _ = _run_on_scores(monkeypatch, scores, threshold)
        assert gathered == dilated


def test_non_finite_scores_are_handled_the_same_way_on_both_paths(monkeypatch):
    rng = np.random.default_rng(7)
    for trial in range(40):
        height, width = int(rng.integers(6, 80)), int(rng.integers(6, 100))
        scores = rng.normal(0.5, 0.2, (height, width)).astype(np.float32)
        scores[rng.random(scores.shape) < 0.06] = np.nan
        scores[rng.random(scores.shape) < 0.02] = np.inf
        scores[3, 3] = 0.95
        monkeypatch.setattr(M, "_GATHER_LIMIT", 10**9)
        gathered, best_gathered = _run_on_scores(monkeypatch, scores, 0.5)
        monkeypatch.setattr(M, "_GATHER_LIMIT", 0)
        dilated, best_dilated = _run_on_scores(monkeypatch, scores, 0.5)
        assert gathered == dilated
        finite = scores[np.isfinite(scores)]
        assert best_gathered == best_dilated == float(np.max(finite))
        assert all(math.isfinite(c["score"]) for c in gathered)


def test_all_non_finite_scores_give_no_candidates_and_minus_inf_best(monkeypatch):
    scores = np.full((10, 10), np.nan, np.float32)
    got, best = _run_on_scores(monkeypatch, scores, 0.5)
    assert got == [] and best == float("-inf")


def test_oversized_template_yields_no_candidates():
    template = np.zeros((50, 50, 3), np.uint8)
    assert template_candidates(np.zeros((40, 40, 3), np.uint8), template, "c", "t", 0.5) == []
