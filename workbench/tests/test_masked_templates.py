"""带掩膜的模板：只比较对象像素的匹配，以及模板库里带透明通道的存储。"""
from __future__ import annotations

import json
import math

import cv2
import numpy as np
import pytest
from synthetic_scene import CATEGORIES, Placement, compose, make_sprite

from screenshot_recognition import matcher as M
from screenshot_recognition.matcher import Matcher, Template, template_candidates
from screenshot_recognition.models import Frame
from screenshot_recognition.template_store import TemplateStore, TemplateStoreError, template_quality
from test_matcher import NAMES, SIZE, SOURCE, SOURCE_PLACEMENTS, assert_scene_detected, crop, target_scene


# ---------- 匹配 ----------


def masked_template_for(name: str, *, threshold: float = 0.86) -> Template:
    """从来源画面上按精灵真实占的像素裁出的模板（相当于点一下选出了整个对象）。"""
    sprite = make_sprite(name)
    return Template(
        f"tpl-{name}", CATEGORIES[name], CATEGORIES[name], crop(SOURCE, SOURCE_PLACEMENTS[name]), threshold, sprite.mask > 0
    )


def test_a_full_mask_gives_exactly_the_native_scores():
    template = crop(SOURCE, SOURCE_PLACEMENTS["hero"])
    native = cv2.matchTemplate(SOURCE, template, cv2.TM_CCOEFF_NORMED)
    masked = M.masked_scores(M._FloatPlanes(SOURCE), template, np.ones(template.shape[:2], bool))
    assert np.abs(native - masked).max() < 1e-4


def test_masked_scores_match_a_direct_computation():
    """带洞的掩膜：和逐个位置按公式直接算出来的结果一致。"""
    rng = np.random.default_rng(5)
    frame = rng.integers(0, 256, (36, 44, 3), dtype=np.uint8)
    template = frame[8:20, 10:27].astype(np.float64)
    mask = rng.random(template.shape[:2]) > 0.35
    mask[0, :] = True
    scores = M.masked_scores(M._FloatPlanes(frame), frame[8:20, 10:27], mask)
    for y, x in ((0, 0), (9, 6), (15, 17)):
        patch = frame[y : y + 12, x : x + 17].astype(np.float64)
        numerator = var_patch = var_template = 0.0
        for channel in range(3):
            values, reference = patch[..., channel][mask], template[..., channel][mask]
            values, reference = values - values.mean(), reference - reference.mean()
            numerator += float((values * reference).sum())
            var_patch += float((values * values).sum())
            var_template += float((reference * reference).sum())
        assert scores[y, x] == pytest.approx(numerator / math.sqrt(var_patch * var_template), abs=1e-5)
    assert float(np.abs(scores).max()) <= 1.0


def test_flat_windows_score_zero_instead_of_exploding():
    template = crop(SOURCE, SOURCE_PLACEMENTS["enemy"])
    mask = make_sprite("enemy").mask > 0
    flat = np.full((120, 160, 3), 200, np.uint8)
    assert float(np.abs(M.masked_scores(M._FloatPlanes(flat), template, mask)).max()) == 0.0


def test_a_masked_template_ignores_a_changed_background():
    placement = Placement("enemy", 120, 150)
    source, _truths = compose(*SIZE, [placement], seed=3)
    x, y = placement.x, placement.y
    rectangle = source[y : y + 44, x : x + 44]
    mask = make_sprite("enemy").mask > 0
    flat = compose(*SIZE, [placement], background=np.full((SIZE[1], SIZE[0], 3), (30, 90, 200), np.uint8))[0]

    def best(candidates):
        return max(candidate["score"] for candidate in candidates if candidate["bbox"][:2] == (x, y))

    # 矩形模板带着原来背景的四角，换了背景分数明显下降；带掩膜的模板只比较敌人本身，分数不变
    assert best(template_candidates(flat, rectangle, "enemy", "masked", 0.0, mask)) > 0.99
    assert best(template_candidates(flat, rectangle, "enemy", "rect", 0.0)) < best(
        template_candidates(flat, rectangle, "enemy", "masked", 0.0, mask)
    ) - 0.05


def test_masked_templates_detect_the_whole_scene():
    image, boxes = target_scene()
    matcher = Matcher([masked_template_for(name) for name in NAMES])
    assert matcher.skipped_templates == {}
    assert_scene_detected(matcher, image, boxes, NAMES)


def test_masked_templates_work_in_grey_mode_and_with_perturbations():
    names = ["hero", "item", "portal"]
    image, _boxes = target_scene(names, noise=4, brightness=8)
    matcher = Matcher([masked_template_for(name) for name in names], preserve_color=False)
    result = matcher.detect(Frame.create(1, image))
    assert {detection.template_id for detection in result.detections} == {f"tpl-{name}" for name in names}
    assert all(detection.score > 0.9 for detection in result.detections)


def test_object_pixels_decide_whether_a_masked_template_is_flat():
    flat_object = np.full((12, 12, 3), 200, np.uint8)
    noisy_background = np.random.default_rng(1).integers(0, 255, (12, 12, 3)).astype(np.uint8)
    object_mask = np.zeros((12, 12), bool)
    object_mask[3:9, 3:9] = True
    noisy_background[object_mask] = 200
    flat = Matcher([Template("tpl-flat", "cat", "纯色对象", noisy_background, 0.8, object_mask)])
    assert "tpl-flat" in flat.skipped_templates  # 对象本身是纯色：背景再花也不参与匹配
    textured = Matcher([Template("tpl-ok", "cat", "有纹理的对象", noisy_background, 0.8, ~object_mask)])
    assert textured.skipped_templates == {}


@pytest.mark.parametrize(
    "mask",
    [
        np.zeros((44, 44), bool),  # 没有对象像素
        np.ones((43, 44), bool),  # 尺寸和模板不一致
        np.ones((44, 44, 1), bool),  # 不是二维的
        "全选",
    ],
)
def test_invalid_masks_are_rejected(mask):
    template = crop(SOURCE, SOURCE_PLACEMENTS["enemy"])
    with pytest.raises(ValueError):
        Matcher([Template("tpl", "enemy", "敌人", template, 0.8, mask)])


# ---------- 存储 ----------


def flat_crop(value: int = 200, width: int = 12, height: int = 10) -> np.ndarray:
    image = np.full((height, width, 3), value, dtype=np.uint8)
    image[:, :, 1] = np.arange(width, dtype=np.uint8) * 3  # 加一点纹理
    return image


@pytest.fixture
def store(tmp_path) -> TemplateStore:
    TemplateStore(tmp_path / "templates").create_category("敌人", category_id="enemy")
    return TemplateStore(tmp_path / "templates")


def add_masked(store: TemplateStore, image: np.ndarray, mask: np.ndarray) -> object:
    height, width = image.shape[:2]
    return store.add_template(image, "enemy", source_size=(80, 60), bbox=(5, 6, width, height), mask=mask)


def object_mask(shape: tuple[int, ...]) -> np.ndarray:
    mask = np.zeros(shape[:2], bool)
    mask[2:-2, 3:-3] = True
    return mask


def channels_of(path) -> int:
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_UNCHANGED).shape[2]


def test_masked_template_is_saved_with_alpha_and_reloaded(store):
    image, mask = flat_crop(), object_mask(flat_crop().shape)
    record = add_masked(store, image, mask)
    assert record.masked is True and record.to_dict()["masked"] is True
    loaded, loaded_mask = store.load_masked_image(record)
    assert np.array_equal(loaded, image) and np.array_equal(loaded_mask, mask)
    assert np.array_equal(store.load_image(record), image)  # 只取图像的读法照常可用
    assert channels_of(record.image_path) == 4
    library = store.load(default_threshold=0.8)
    assert library.ok and len(library.templates) == 1
    assert np.array_equal(library.templates[0].mask, mask)
    assert library.records[0].masked is True


def test_rectangular_templates_stay_rectangular(store):
    image = flat_crop()
    plain = store.add_template(image, "enemy", source_size=(80, 60), bbox=(5, 6, 12, 10))
    assert plain.masked is False
    assert store.load_masked_image(plain)[1] is None
    assert channels_of(plain.image_path) == 3
    library = store.load(default_threshold=0.8)
    assert len(library.templates) == 1 and library.templates[0].mask is None


def test_a_selection_that_is_almost_entirely_object_keeps_its_mask(store):
    """实心的矩形按钮点选后几乎铺满整张图：哪些像素属于对象仍然以选区为准，照样带透明通道保存。"""
    big = flat_crop(width=40, height=40)
    almost_full = np.ones(big.shape[:2], bool)
    almost_full[0, 0] = False
    record = add_masked(store, big, almost_full)
    assert record.masked is True and channels_of(record.image_path) == 4
    loaded, loaded_mask = store.load_masked_image(record)
    assert np.array_equal(loaded, big) and np.array_equal(loaded_mask, almost_full)


@pytest.mark.parametrize(
    "mask",
    [
        np.zeros((10, 12), bool),  # 没有对象像素
        np.ones((9, 12), bool),  # 尺寸和裁剪不一致
        np.ones((10, 12, 1), bool),  # 不是二维的
    ],
)
def test_bad_masks_are_rejected_without_writing_anything(store, mask):
    with pytest.raises(TemplateStoreError):
        add_masked(store, flat_crop(), mask)
    assert store.list_templates() == []


def test_metadata_must_agree_with_the_alpha_channel(store):
    image = flat_crop()
    record = add_masked(store, image, object_mask(image.shape))
    meta_path = record.directory / f"{record.template_id}.json"
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    data["masked"] = False
    meta_path.write_text(json.dumps(data), encoding="utf-8")
    library = store.load(default_threshold=0.8)
    assert not library.ok and not library.templates
    assert "不一致" in library.problems[0].reason


def test_quality_only_looks_at_object_pixels():
    image = np.full((10, 12, 3), 90, np.uint8)
    object_pixels = np.zeros((10, 12), bool)
    object_pixels[2:8, 2:10] = True
    assert template_quality(image) == ["近似纯色，不会有有效的匹配结果"]
    image[object_pixels] = np.arange(48 * 3, dtype=np.uint8).reshape(48, 3) * 5
    assert template_quality(image, object_pixels) == []  # 只看对象像素时并不纯色
