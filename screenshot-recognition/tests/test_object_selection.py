"""对象选择：点一下、粗略框一下分出整个对象，以及在已有选区上补上/去掉。"""
from __future__ import annotations

import cv2
import numpy as np
import pytest

import synthetic_scene as ss
from screenshot_recognition import object_selection as osel
from screenshot_recognition.models import InvalidImageError

HEIGHT, WIDTH = 540, 960
# 精灵 -> 左上角。按钮放在一块面板上，其余对象直接放在背景上。
LAYOUT = {
    "enemy": (60, 80),
    "enemy_attack": (160, 300),
    "hero": (270, 120),
    "confirm_button": (720, 440),
    "item": (430, 330),
    "portal": (520, 90),
}
CENTRE = {  # 每种精灵点在正中间附近
    "enemy": (22, 22), "enemy_attack": (22, 22), "hero": (22, 22), "confirm_button": (60, 18),
    "item": (14, 14), "portal": (30, 5),
}
TRICKY = {  # 点在对象的边上、角落或者内部细节上
    "enemy": (2, 22), "enemy_attack": (22, 2), "hero": (1, 1), "confirm_button": (1, 18),
    "item": (7, 7), "portal": (30, 30),
}


def flat_scene(colour: tuple[int, int, int]) -> np.ndarray:
    image = np.full((HEIGHT, WIDTH, 3), colour, np.uint8)
    cv2.rectangle(image, (700, 400), (940, 520), (46, 58, 70), -1)
    cv2.rectangle(image, (700, 400), (940, 520), (190, 190, 170), 2)
    for name, (x, y) in LAYOUT.items():
        sprite = ss.make_sprite(name)
        occupied = sprite.mask > 0
        region = image[y : y + sprite.height, x : x + sprite.width]
        region[occupied] = sprite.image[occupied]
    return image


def noisy_scene() -> np.ndarray:
    placements = [ss.Placement(name, x, y) for name, (x, y) in LAYOUT.items()]
    image, _truths = ss.compose(WIDTH, HEIGHT, placements, seed=31)
    return image


def truth_of(name: str) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """精灵在画面里实际占的像素，以及它的外接框 (x0, y0, x1, y1)。"""
    sprite = ss.make_sprite(name)
    x, y = LAYOUT[name]
    truth = np.zeros((HEIGHT, WIDTH), bool)
    truth[y : y + sprite.height, x : x + sprite.width] = sprite.mask > 0
    return truth, (x, y, x + sprite.width, y + sprite.height)


def iou(mask: np.ndarray, truth: np.ndarray) -> float:
    union = np.logical_or(mask, truth).sum()
    return float(np.logical_and(mask, truth).sum() / union) if union else 0.0


def click(image: np.ndarray, name: str, local: tuple[int, int], **kwargs) -> osel.Selection:
    x, y = LAYOUT[name]
    return osel.select_by_click(image, (x + local[0], y + local[1]), **kwargs)


# ---------- 点一下选整个对象 ----------


@pytest.mark.parametrize("scene", ["light", "dark", "noisy"])
def test_one_click_selects_the_whole_object(request, scene):
    image = request.getfixturevalue(scene)
    outlines = osel.FrameOutlines(image)
    for name, local in CENTRE.items():
        selection = click(image, name, local, outlines=outlines)
        truth, bbox = truth_of(name)
        value = iou(selection.full_mask((HEIGHT, WIDTH)), truth)
        # 传送门是两个细环，环之间 3 像素宽的缝会被算进来；其余对象要求选得很准
        assert value >= (0.8 if name == "portal" else 0.9), f"{name} 只选对了 {value:.2f}"
        if name != "portal":  # 传送门两个细环的外沿有 1 像素的反锯齿过渡
            assert selection.bbox == bbox, name


@pytest.mark.parametrize("scene", ["light", "dark"])
def test_clicking_an_edge_a_corner_or_a_detail_still_selects_the_whole_object(request, scene):
    image = request.getfixturevalue(scene)
    outlines = osel.FrameOutlines(image)
    for name, local in TRICKY.items():
        selection = click(image, name, local, outlines=outlines)
        truth, _bbox = truth_of(name)
        value = iou(selection.full_mask((HEIGHT, WIDTH)), truth)
        assert value >= 0.8, f"{name} 点在 {local} 只选对了 {value:.2f}"


def decorated_scene() -> np.ndarray:
    """带网格线和装饰色块的合成场景（验收用的那一帧）：道具的左角贴着一块平台，传送门压在一个方块上。"""
    return ss.frame_for_tick(0, (WIDTH, HEIGHT))[0]


def test_things_touching_the_object_are_not_picked_up():
    """对象旁边紧挨着的别的东西（平台、装饰色块）只碰到对象的一个角：不算对象的一部分。"""
    image = decorated_scene()
    outlines = osel.FrameOutlines(image)
    for placement in ss.default_placements(0, (WIDTH, HEIGHT)):
        sprite = ss.make_sprite(placement.sprite)
        truth = np.zeros((HEIGHT, WIDTH), bool)
        truth[placement.y : placement.y + sprite.height, placement.x : placement.x + sprite.width] = sprite.mask > 0
        selection = osel.select_by_click(
            image, (placement.x + sprite.width // 2, placement.y + sprite.height // 2), outlines=outlines
        )
        value = iou(selection.full_mask((HEIGHT, WIDTH)), truth)
        assert selection.bbox == (placement.x, placement.y, placement.x + sprite.width, placement.y + sprite.height), placement.sprite
        assert value >= (0.8 if placement.sprite == "portal" else 0.9), f"{placement.sprite} 只选对了 {value:.2f}"


def test_a_region_that_only_touches_a_corner_is_not_attached():
    """只是碰到一个角的区域不算贴着对象；传送门外环和旁边方块的轮廓连成一张网时，仍然找得到包住它的轮廓。"""
    image = decorated_scene()
    outlines = osel.FrameOutlines(image)
    placements = {placement.sprite: placement for placement in ss.default_placements(0, (WIDTH, HEIGHT))}
    item = placements["item"]
    centre = outlines.region_at((item.x + 14, item.y + 14))
    # 道具左边紧挨着一块几百像素的平台：它不在并进来的区域里（并进来的只有道具内部的碎块）
    assert all(outlines.area([label]) < osel.MIN_CONTACT_AREA for label in outlines.attached([centre]))
    portal = placements["portal"]
    rings = outlines.levels_from(outlines.region_at((portal.x + 30, portal.y + 30)))[1]
    assert outlines.fill_of(rings) is not None
    assert outlines.leaves_outline(rings, outlines.around(rings))


PLAIN = np.full((HEIGHT, WIDTH, 3), (60, 70, 80), np.uint8)
TEXTURED = ss.make_background(WIDTH, HEIGHT, seed=7)


def visible_masks(layers: list[tuple[str, int, int]]) -> list[tuple[str, tuple[int, int], np.ndarray]]:
    """几个精灵按顺序叠放（后放的压在先放的上面）时，每个精灵实际露出来的像素。"""
    visible = []
    covered = np.zeros((HEIGHT, WIDTH), bool)
    for name, x, y in reversed(layers):
        sprite = ss.make_sprite(name)
        mask = np.zeros((HEIGHT, WIDTH), bool)
        mask[y : y + sprite.height, x : x + sprite.width] = sprite.mask > 0
        visible.append((name, (x, y), mask & ~covered))
        covered |= mask
    return visible[::-1]


def stacked(background: np.ndarray, layers: list[tuple[str, int, int]]) -> tuple[np.ndarray, list]:
    """把几个精灵叠放在背景上，返回画面和每个精灵露出来的像素。"""
    image = background.copy()
    drawn = np.zeros((HEIGHT, WIDTH), bool)
    for name, x, y in layers:
        sprite = ss.make_sprite(name)
        window = image[y : y + sprite.height, x : x + sprite.width]
        shown = (sprite.mask > 0) & ~drawn[y : y + sprite.height, x : x + sprite.width]
        window[shown] = sprite.image[shown]
        drawn[y : y + sprite.height, x : x + sprite.width] |= shown
    return image, visible_masks(layers)


def click_each(image: np.ndarray, visible: list, least: float = 0.8) -> None:
    """在画面里每个对象的正中间点一下，选区和它露出来的像素基本一致。"""
    outlines = osel.FrameOutlines(image)
    for name, (x, y), shown in visible:
        sprite = ss.make_sprite(name)
        selection = osel.select_by_click(image, (x + sprite.width // 2, y + sprite.height // 2), outlines=outlines)
        value = iou(selection.full_mask((HEIGHT, WIDTH)), shown)
        assert value >= least, f"{name} 在 {(x, y)} 只选对了 {value:.2f}"


@pytest.mark.parametrize("background", [PLAIN, TEXTURED], ids=["纯色背景", "带纹理的背景"])
@pytest.mark.parametrize("gap", [0, 1, 3])
@pytest.mark.parametrize("layout", ["并排", "对角"])
def test_two_objects_touching_are_still_selected_one_at_a_time(background, gap, layout):
    """两个同类的敌人挨在一起（并排只留 0–3 像素的缝，或者对角只碰到一个角）：点哪个选哪个。"""
    enemy, attack = ss.make_sprite("enemy"), ss.make_sprite("enemy_attack")
    x = 120 + enemy.width + gap
    y = 120 + (enemy.height + gap if layout == "对角" else 0)
    image, visible = stacked(background, [("enemy", 120, 120), ("enemy_attack", x, y)])
    click_each(image, visible)


@pytest.mark.parametrize("gap", [3, 6])
@pytest.mark.parametrize("background", [PLAIN, TEXTURED], ids=["纯色背景", "带纹理的背景"])
def test_a_ring_next_to_another_object_keeps_both_of_its_rings(gap, background):
    """传送门和敌人之间留 3 像素以上的缝：点传送门选中的是它的两个环，不带敌人。"""
    image, visible = stacked(background, [("enemy", 120, 120), ("portal", 120 + 44 + gap, 120)])
    click_each(image, visible)


@pytest.mark.parametrize("where", ["一半在面板里", "压着面板下边", "压着面板的角"])
def test_an_object_straddling_a_panel_edge_is_selected_whole(where):
    """对象一半在面板上、一半在外面：面板不算对象。"""
    image = ss.make_background(WIDTH, HEIGHT, seed=11)
    cv2.rectangle(image, (300, 200), (700, 460), (40, 44, 52), -1, cv2.LINE_AA)
    cv2.rectangle(image, (300, 200), (700, 460), (190, 190, 170), 2, cv2.LINE_AA)
    for name in ("enemy", "item", "portal", "confirm_button"):
        sprite = ss.make_sprite(name)
        if where == "一半在面板里":
            x, y = 700 - sprite.width // 2, 300
        elif where == "压着面板下边":
            x, y = 450, 460 - sprite.height // 2
        else:
            x, y = 700 - sprite.width // 3, 460 - sprite.height // 3
        frame, visible = stacked(image, [(name, x, y)])
        click_each(frame, visible)


@pytest.mark.parametrize("tick", [0, 9, 17, 25, 33, 41])
def test_objects_moving_through_a_decorated_scene_are_selected_whole(tick):
    """合成场景里精灵在网格线和装饰色块之间移动：没有和别的精灵叠在一起的那些帧，点选都和目标基本一致。"""
    placements = [(placement.sprite, placement.x, placement.y) for placement in ss.default_placements(tick, (WIDTH, HEIGHT))]
    image, _truths = ss.frame_for_tick(tick, (WIDTH, HEIGHT))
    click_each(image, visible_masks(placements))


def test_a_ring_keeps_its_see_through_centre_out(light):
    """传送门是两个细环：环中间露出来的背景不算对象。"""
    selection = click(light, "portal", CENTRE["portal"])
    centre = selection.contains((LAYOUT["portal"][0] + 30, LAYOUT["portal"][1] + 30))
    assert not centre
    truth, _bbox = truth_of("portal")
    assert selection.area < 1.2 * int(truth.sum())


def test_clicking_empty_background_is_refused(light):
    with pytest.raises(osel.SelectionError, match="背景"):
        osel.select_by_click(light, (480, 250))


def test_a_frame_without_any_closed_region_is_refused():
    checkerboard = ((np.indices((120, 160)).sum(axis=0) % 2) * 255).astype(np.uint8)
    image = np.repeat(checkerboard[..., None], 3, axis=2)
    with pytest.raises(osel.SelectionError):
        osel.select_by_click(image, (60, 60))
    with pytest.raises(osel.SelectionError):
        osel.select_by_click(np.full((60, 80, 3), 90, np.uint8), (40, 30))


def test_level_buttons_step_in_and_out(light):
    """选内一层得到原选区的一部分，选外一层把原选区包在里面。"""
    inner = click(light, "hero", (22, 22), level=-2)
    default = click(light, "hero", (22, 22))
    outer = click(light, "hero", (22, 22), level=2)
    assert inner.area < default.area
    assert outer.area >= default.area
    inner_mask = inner.full_mask((HEIGHT, WIDTH))
    default_mask = default.full_mask((HEIGHT, WIDTH))
    # 各层的边界由 GrabCut 各自决定，不保证逐像素嵌套，但里层的范围一定落在默认层的范围里
    dx0, dy0, dx1, dy1 = default.bbox
    assert dx0 <= inner.bbox[0] and inner.bbox[2] <= dx1 and dy0 <= inner.bbox[1] and inner.bbox[3] <= dy1


def test_the_same_click_always_gives_the_same_selection(noisy):
    first = click(noisy, "enemy", (22, 22))
    second = click(noisy, "enemy", (22, 22))
    assert first.bbox == second.bbox
    assert np.array_equal(first.mask, second.mask)


def test_non_bgr_input_is_rejected(light):
    with pytest.raises(InvalidImageError):
        osel.FrameOutlines(cv2.cvtColor(light, cv2.COLOR_BGR2GRAY))


# ---------- 粗略框一下 ----------


@pytest.mark.parametrize("scene", ["light", "dark", "noisy"])
def test_a_loose_box_fits_the_object(request, scene):
    image = request.getfixturevalue(scene)
    for name in LAYOUT:
        _truth, (x0, y0, x1, y1) = truth_of(name)
        selection = osel.select_by_box(image, (x0 - 10, y0 - 10, x1 + 10, y1 + 10))
        truth, _bbox = truth_of(name)
        value = iou(selection.full_mask((HEIGHT, WIDTH)), truth)
        # 粗略框不知道用户点的是哪儿，环形的传送门中间容易多留一圈：要求比点选低一些
        assert value >= (0.7 if name == "portal" else 0.85), f"{name} 框选只选对了 {value:.2f}"
        if scene != "noisy":  # 带噪背景里的色块有时会被并进来一点，范围不卡得那么死
            assert x0 - 2 <= selection.bbox[0] and selection.bbox[2] <= x1 + 2, name


def test_a_tiny_or_inverted_box_is_refused(light):
    with pytest.raises(osel.SelectionError, match="太小"):
        osel.select_by_box(light, (100, 100, 102, 102))
    # 起点和终点拖反了也要能用
    _truth, (x0, y0, x1, y1) = truth_of("item")
    selection = osel.select_by_box(light, (x1 + 6, y1 + 6, x0 - 6, y0 - 6))
    assert selection.width <= x1 - x0


# ---------- 补上 / 去掉 ----------


def test_add_clicks_bring_missing_parts_in(light):
    outlines = osel.FrameOutlines(light)
    x, y = LAYOUT["hero"]
    inner = osel.select_by_click(light, (x + 22, y + 22), level=-2, outlines=outlines)
    truth, _bbox = truth_of("hero")
    assert iou(inner.full_mask((HEIGHT, WIDTH)), truth) < 0.8
    grown = osel.refine_selection(
        light, inner, add=[(x + 2, y + 22), (x + 42, y + 22), (x + 22, y + 2), (x + 22, y + 42)], outlines=outlines
    )
    assert iou(grown.full_mask((HEIGHT, WIDTH)), truth) >= 0.9
    assert grown.contains((x + 2, y + 22))


def test_remove_click_takes_the_clicked_part_out(light):
    outlines = osel.FrameOutlines(light)
    x, y = LAYOUT["enemy"]
    whole = osel.select_by_click(light, (x + 22, y + 28), outlines=outlines)
    eye = (x + 27, y + 9)
    assert whole.contains(eye)
    shrunk = osel.refine_selection(light, whole, remove=[eye], outlines=outlines)
    assert not shrunk.contains(eye)
    assert shrunk.area < whole.area
    assert shrunk.contains((x + 22, y + 30))  # 身体还在


def test_refine_without_points_returns_the_same_selection(light):
    selection = click(light, "item", (14, 14))
    assert osel.refine_selection(light, selection) is selection


# ---------- Selection ----------


def test_selection_helpers(light):
    selection = click(light, "item", (14, 14))
    x0, y0, x1, y1 = selection.bbox
    assert (selection.width, selection.height) == (x1 - x0, y1 - y0)
    assert selection.mask.shape == (y1 - y0, x1 - x0)
    assert selection.area == int(selection.mask.sum())
    assert not selection.contains((x1, y0))  # 右下不含
    assert np.array_equal(selection.crop(light), light[y0:y1, x0:x1])
    full = selection.full_mask((HEIGHT, WIDTH, 3))
    assert full.shape == (HEIGHT, WIDTH)
    assert int(full.sum()) == selection.area


@pytest.fixture(scope="module")
def light() -> np.ndarray:
    return flat_scene((225, 232, 240))


@pytest.fixture(scope="module")
def dark() -> np.ndarray:
    return flat_scene((28, 24, 20))


@pytest.fixture(scope="module")
def noisy() -> np.ndarray:
    return noisy_scene()
