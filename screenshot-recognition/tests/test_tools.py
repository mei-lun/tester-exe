"""tools/ 下的命令行工具：表格排版、目标窗口查找、评估的配对规则和各工具的命令行入口。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

import acceptance_run
import benchmark
import capture_probe
import cli_format
import evaluate
import synthetic_scene as ss
import target_lookup
from screenshot_recognition.matcher import Matcher
from screenshot_recognition.models import Detection


# ---------- 表格排版 ----------


def test_display_width_counts_cjk_as_two_columns():
    assert cli_format.display_width("abc") == 3
    assert cli_format.display_width("敌人") == 4
    assert cli_format.display_width("a敌") == 3


def test_pad_aligns_numbers_and_text():
    assert cli_format.pad("7", 4) == "   7"
    assert cli_format.pad("7", 4, left=True) == "7   "
    assert cli_format.pad("敌人", 6) == "  敌人"


def test_print_table_pads_every_column_to_its_widest_cell(capsys):
    cli_format.print_table("标题", ["类别", "TP"], [["敌人 [enemy]", "12"], ["英雄", "3"]], left_columns=(0,))
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "" and lines[1] == "标题"
    assert cli_format.display_width(lines[2]) == cli_format.display_width(lines[3]) == cli_format.display_width(lines[4])
    assert lines[2].startswith("类别")


def test_percent_handles_zero_denominator():
    assert cli_format.percent(1, 4) == "25.0%"
    assert cli_format.percent(0, 0) == "-"


# ---------- 目标窗口查找 ----------


WINDOW = target_lookup.WindowInfo(111, 4242, "Game - Server 1", "UnityWndClass", (0, 0, 1296, 759))
LAUNCHER = target_lookup.WindowInfo(222, 4242, "Launcher", "UnityWndClass", (0, 0, 400, 300))
OTHER = target_lookup.WindowInfo(333, 555, "Game", "UnityWndClass", (0, 0, 400, 300))


def lookup_args(**overrides):
    values = {"pid": None, "name": None, "title": "", "hwnd": None}
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def windows(monkeypatch):
    table = {111: WINDOW, 222: LAUNCHER, 333: OTHER}

    def list_windows(pid):
        return [window for window in table.values() if window.pid == pid]

    monkeypatch.setattr(target_lookup, "list_windows_for_pid", list_windows)
    monkeypatch.setattr(target_lookup, "process_exists", lambda pid: pid in {4242, 555})
    monkeypatch.setattr(target_lookup, "find_pids_by_name", lambda name: [4242, 555] if name.lower().startswith("game") else [])
    return table


class TestFindTarget:
    def test_requires_some_identification(self):
        with pytest.raises(target_lookup.TargetLookupError, match="--pid"):
            target_lookup.find_target(lookup_args())

    def test_single_window_of_a_pid_is_returned(self, windows):
        windows.pop(222)
        assert target_lookup.find_target(lookup_args(pid=4242)) == WINDOW

    def test_several_windows_are_listed_and_never_chosen_automatically(self, windows):
        with pytest.raises(target_lookup.TargetLookupError) as info:
            target_lookup.find_target(lookup_args(pid=4242))
        message = str(info.value)
        assert "2 个候选窗口" in message and "不会自动选择" in message
        assert "hwnd=111" in message and "hwnd=222" in message and "Game - Server 1" in message

    def test_hwnd_selects_one_of_the_candidates(self, windows):
        assert target_lookup.find_target(lookup_args(pid=4242, hwnd=222)) == LAUNCHER

    def test_hwnd_outside_the_candidates_is_rejected(self, windows):
        with pytest.raises(target_lookup.TargetLookupError, match="不在给定条件的候选窗口里"):
            target_lookup.find_target(lookup_args(pid=4242, hwnd=333))

    def test_title_filter_narrows_the_candidates(self, windows):
        assert target_lookup.find_target(lookup_args(pid=4242, title="server")) == WINDOW

    def test_process_name_lists_every_instance_and_asks_for_a_pid(self, windows):
        with pytest.raises(target_lookup.TargetLookupError) as info:
            target_lookup.find_target(lookup_args(name="Game.exe", title="game"))
        message = str(info.value)
        assert "2 个实例" in message and "PID: 4242, 555" in message
        assert "hwnd=111" in message and "hwnd=333" in message

    def test_missing_process_and_missing_window_are_explained(self, windows):
        with pytest.raises(target_lookup.TargetLookupError, match="不存在"):
            target_lookup.find_target(lookup_args(pid=999))
        with pytest.raises(target_lookup.TargetLookupError, match="没有找到符合条件的顶层窗口"):
            target_lookup.find_target(lookup_args(pid=4242, title="no-such-title"))
        with pytest.raises(target_lookup.TargetLookupError, match="没有名为"):
            target_lookup.find_target(lookup_args(name="nothing.exe"))


# ---------- 评估的配对规则 ----------


def detection(category: str, score: float, bbox) -> Detection:
    return Detection(category, "名字" + category, score, bbox, "tpl-x")


def test_assign_matches_same_category_by_iou_and_never_reuses_a_truth():
    objects = [("enemy", (10, 10, 40, 40)), ("enemy", (100, 10, 40, 40)), ("hero", (200, 10, 40, 40))]
    detections = [
        detection("enemy", 0.99, (12, 12, 40, 40)),  # 与第一个敌人 IoU ≈ 0.82
        detection("enemy", 0.95, (104, 10, 40, 40)),  # 与第二个敌人 IoU = 0.82
        detection("enemy", 0.90, (14, 14, 40, 40)),  # 与第一个敌人重叠，但它已经被配走 -> 误报
        detection("hero", 0.88, (300, 10, 40, 40)),  # 同类别但位置不对 -> 误报
        detection("item", 0.99, (205, 10, 40, 40)),  # 类别不同 -> 误报
    ]
    pairs, false_positives, misses = evaluate.assign(detections, objects, 0.5)
    assert [truth for _detection, truth in pairs] == objects[:2]
    assert sorted(item.category_id for item in false_positives) == ["enemy", "hero", "item"]
    assert misses == [("hero", (200, 10, 40, 40))]


def test_assign_prefers_the_best_overlapping_truth_for_each_detection():
    objects = [("enemy", (10, 10, 40, 40)), ("enemy", (30, 10, 40, 40))]
    pairs, false_positives, misses = evaluate.assign([detection("enemy", 0.97, (28, 10, 40, 40))], objects, 0.5)
    # 检测框与两个真值都重叠，配给 IoU 更高的那一个（偏移 2 像素的第二个）。
    assert [truth for _detection, truth in pairs] == [("enemy", (30, 10, 40, 40))]
    assert [category for category, _bbox in misses] == ["enemy"]
    assert false_positives == []


def test_unmatched_truths_are_misses_and_low_iou_is_a_false_positive():
    objects = [("enemy", (10, 10, 40, 40)), ("hero", (100, 100, 40, 40))]
    pairs, false_positives, misses = evaluate.assign([detection("enemy", 0.97, (40, 10, 40, 40))], objects, 0.5)
    assert pairs == []
    assert [item.category_id for item in false_positives] == ["enemy"]
    assert [category for category, _bbox in misses] == ["enemy", "hero"]


# ---------- 合成场景的布局 ----------


def test_placements_stay_inside_frames_smaller_than_the_design_size():
    for size in ((640, 360), (480, 270)):
        for tick in (0, 1, 3, 7, 23):
            placements = ss.default_placements(tick, size)
            assert placements, (size, tick)
            for placement in placements:
                sprite = ss.make_sprite(placement.sprite)
                assert 0 <= placement.x <= size[0] - sprite.width, (size, tick, placement)
                assert 0 <= placement.y <= size[1] - sprite.height, (size, tick, placement)


def test_a_frame_smaller_than_a_sprite_is_rejected_with_a_clear_error():
    with pytest.raises(ValueError, match="放不下精灵"):
        ss.default_placements(0, (40, 24))


# ---------- 评估流程 ----------


SIZE = (960, 540)  # 合成场景按这个尺寸设计


def test_synthetic_templates_come_from_a_frame_with_another_background():
    templates = evaluate.synthetic_templates(SIZE)
    assert [template.template_id for template in templates] == [f"train-{placement.sprite}" for placement in evaluate.TRAINING_PLACEMENTS]
    assert len({template.category_id for template in templates}) == 6  # enemy 和 enemy_attack 同属 enemy
    assert all(template.image.flags.c_contiguous and template.image.ndim == 3 for template in templates)
    assert templates[0].category_name == "敌人"


def test_synthetic_samples_are_deterministic_and_contain_empty_frames():
    first = evaluate.synthetic_samples(21, SIZE, noise=6, brightness=20, blur=3)
    second = evaluate.synthetic_samples(21, SIZE, noise=6, brightness=20, blur=3)
    assert len(first) == 21
    assert np.array_equal(first[5].image, second[5].image)
    empty = [sample for sample in first if not sample.objects]
    assert len(empty) == 3 and all(sample.name.endswith("-empty") for sample in empty)
    # 帧与帧之间画面不同（目标在动，明暗在变）
    assert not np.array_equal(first[0].image, first[1].image)


def test_evaluate_counts_tp_fp_fn_and_saves_only_error_frames(tmp_path):
    templates = evaluate.synthetic_templates(SIZE)
    matcher = Matcher(templates)
    normal, truths = ss.compose(SIZE[0], SIZE[1], ss.default_placements(3, SIZE), seed=9001)
    empty, _ = ss.compose(SIZE[0], SIZE[1], [], seed=9002)
    visual = tmp_path / "visual"
    # 第 1、2 帧正常，第 3 帧没有目标；前 3 帧总会被存成诊断图
    report = evaluate.evaluate(
        [evaluate.Sample("a", normal, truths), evaluate.Sample("b", normal, truths), evaluate.Sample("c", empty, [])],
        matcher, iou_threshold=0.5, visual_dir=visual,
    )
    assert report["frames"] == 3 and report["empty_frames"] == 1
    assert report["empty_frames_with_detections"] == 0
    total_tp = sum(item["tp"] for item in report["categories"].values())
    total_fp = sum(item["fp"] for item in report["categories"].values())
    assert total_tp == 2 * len(truths) and total_fp == 0
    assert report["visual_frames_saved"] == 3
    assert len(list(visual.glob("*.png"))) == 3
    latency = report["latency_ms"]
    assert set(latency) == {"mean", "median", "p95", "max"} and latency["max"] >= latency["mean"] >= 0


def test_visual_frames_are_saved_for_frames_with_errors(tmp_path):
    templates = evaluate.synthetic_templates(SIZE)
    matcher = Matcher(templates)
    # 真值里多写一个画面上不存在的目标 -> 漏报；这一帧即使序号大于 3 也要存诊断图
    image, truths = ss.compose(SIZE[0], SIZE[1], ss.default_placements(3, SIZE), seed=9001)
    hero_count = sum(1 for category, _bbox in truths if category == "hero")
    wrong = truths + [("hero", (500, 500, 44, 44))]
    visual = tmp_path / "visual"
    samples = [evaluate.Sample(f"frame-{index}", image, wrong if index == 4 else truths) for index in range(5)]
    report = evaluate.evaluate(samples, matcher, visual_dir=visual)
    assert report["categories"]["hero"]["fn"] == 1 and report["categories"]["hero"]["tp"] == 5 * hero_count
    saved = sorted(path.name for path in visual.glob("*.png"))
    # 前 3 帧总是保存；第 4 帧没有错误所以不存；第 5 帧有漏报，虽然序号大于 3 也要存。
    assert saved == ["0001-frame-0.png", "0002-frame-1.png", "0003-frame-2.png", "0005-frame-4.png"]


def test_report_distinguishes_positive_and_negative_frames_per_category():
    templates = evaluate.synthetic_templates(SIZE)
    matcher = Matcher(templates)
    only_hero, truths = ss.compose(SIZE[0], SIZE[1], [ss.Placement("hero", 60, 60)], seed=9001)
    report = evaluate.evaluate([evaluate.Sample("hero-only", only_hero, truths)], matcher)
    hero, enemy = report["categories"]["hero"], report["categories"]["enemy"]
    assert hero["truth"] == 1 and hero["tp"] == 1 and hero["fp"] == 0 and hero["fn"] == 0
    assert hero["precision"] == 1 and hero["recall"] == 1
    assert hero["positive_min_best"] is not None and hero["negative_max_best"] is None
    assert enemy["truth"] == 0 and enemy["tp"] == 0 and enemy["fp"] == 0
    assert enemy["negative_max_best"] is not None and enemy["positive_min_best"] is None
    assert enemy["precision"] is None and enemy["recall"] is None


def test_sweep_counts_errors_for_each_threshold():
    templates = evaluate.synthetic_templates(SIZE)
    matcher = Matcher(templates)
    # 敌人是圆形的，模板四角带着训练背景的像素，所以换背景后分数低于 1：阈值足够高时会被漏掉。
    image, truths = ss.compose(SIZE[0], SIZE[1], [ss.Placement("enemy", 60, 60)], seed=9001)
    sample = evaluate.Sample("one-enemy", image, truths)
    rows = evaluate.sweep([sample], matcher, [0.86, 0.999], 0.5)
    assert [(row["threshold"], row["tp"], row["fp"], row["fn"]) for row in rows] == [(0.86, 1, 0, 0), (0.999, 0, 0, 1)]
    assert rows[-1]["errors"] == 1


class TestDatasetSamples:
    def write(self, tmp_path: Path, frames) -> Path:
        (tmp_path / "frames").mkdir()
        for name, image in (("a.png", np.zeros((30, 40, 3), np.uint8)), ("b.png", np.full((30, 40, 3), 90, np.uint8))):
            ok, buffer = cv2.imencode(".png", image)
            (tmp_path / "frames" / name).write_bytes(buffer.tobytes())
        path = tmp_path / "dataset.json"
        path.write_text(json.dumps({"frames": frames}), encoding="utf-8")
        return path

    def test_frames_and_objects_are_loaded(self, tmp_path):
        path = self.write(tmp_path, [
            {"image": "frames/a.png", "objects": [{"category": "enemy", "bbox": [4, 3, 20, 20]}]},
            {"image": "frames/b.png", "objects": []},
        ])
        samples = evaluate.dataset_samples(path)
        assert [sample.name for sample in samples] == ["frames/a.png", "frames/b.png"]
        assert samples[0].objects == [("enemy", (4, 3, 20, 20))] and samples[1].objects == []
        assert samples[0].image.shape == (30, 40, 3) and samples[1].image[0, 0, 0] == 90

    def test_boxes_outside_the_image_are_rejected(self, tmp_path):
        path = self.write(tmp_path, [{"image": "frames/a.png", "objects": [{"category": "enemy", "bbox": [20, 10, 44, 44]}]}])
        with pytest.raises(SystemExit, match="超出画面范围"):
            evaluate.dataset_samples(path)

    def test_missing_image_and_bad_json_are_reported(self, tmp_path):
        path = self.write(tmp_path, [{"image": "frames/missing.png", "objects": []}])
        with pytest.raises(SystemExit, match="不存在"):
            evaluate.dataset_samples(path)
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(SystemExit, match="不是合法的 JSON"):
            evaluate.dataset_samples(path)

    def test_entry_without_image_field_is_reported(self, tmp_path):
        path = self.write(tmp_path, [{"objects": []}])
        with pytest.raises(SystemExit, match="缺少字段"):
            evaluate.dataset_samples(path)


# ---------- 命令行入口 ----------


def test_evaluate_main_writes_a_json_report(tmp_path, capsys):
    output = tmp_path / "report.json"
    code = evaluate.main([
        "--synthetic", "--frames", "7", "--sweep-frames", "1",
        "--json", str(output), "--save-visual", str(tmp_path / "visual"),
    ])
    assert code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["frames"] == 7 and report["empty_frames"] == 1
    assert len(report["sweep"]) == 15 and report["sweep"][0]["threshold"] == 0.7
    assert set(report["categories"]) == {"enemy", "hero", "item", "portal", "confirm_button", "cancel_button"}
    text = capsys.readouterr().out
    assert "分类别结果（7 帧）" in text and "阈值扫描" in text and "处理耗时（毫秒）" in text
    assert "没有任何目标的帧: 1 帧" in text


def test_evaluate_main_rejects_impossible_arguments():
    with pytest.raises(SystemExit, match="--iou"):
        evaluate.main(["--synthetic", "--iou", "0"])
    with pytest.raises(SystemExit, match="--threshold"):
        evaluate.main(["--synthetic", "--threshold", "1.5"])
    with pytest.raises(SystemExit, match="960x540"):
        evaluate.main(["--synthetic", "--size", "640x360"])


def test_evaluate_main_without_a_data_source_prints_usage(capsys):
    with pytest.raises(SystemExit) as info:
        evaluate.main([])
    assert info.value.code == 0
    usage = capsys.readouterr().out
    assert "--synthetic" in usage and "--dataset" in usage


def test_benchmark_main_measures_recognition_time(tmp_path):
    output = tmp_path / "benchmark.json"
    code = benchmark.main(["--sizes", "640x360", "--counts", "1,4", "--repeat", "1", "--json", str(output)])
    assert code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    rows = report["recognition"]
    assert [(row["size"], row["templates"]) for row in rows] == [("640x360", 1), ("640x360", 4)]
    assert all(row["mean_ms"] > 0 and row["detections"] == row["expected_detections"] for row in rows)
    assert rows[1]["mean_ms"] > rows[0]["mean_ms"], "模板越多越慢"
    assert report["capture"] == [] and report["preserve_color"] is True


def test_benchmark_templates_have_unique_ids_and_cover_every_object():
    _frame, templates = benchmark.build_templates((640, 360))
    ids = [template.template_id for template in templates]
    assert len(ids) == len(set(ids)) == len(benchmark.SPRITES) * len(benchmark.INSETS)
    assert benchmark.covered_objects(templates) == len(benchmark.SPRITES)
    assert benchmark.covered_objects(templates[:4]) == 1  # 前 4 张都是同一个精灵的不同内缩
    assert templates[0].template_id.startswith("enemy-") and templates[4].template_id.startswith("enemy_attack-")


def test_benchmark_rejects_bad_arguments():
    with pytest.raises(SystemExit, match="至少为 1"):
        benchmark.main(["--repeat", "0"])
    with pytest.raises(SystemExit, match="无法识别的尺寸"):
        benchmark.main(["--sizes", "big"])
    with pytest.raises(SystemExit, match="太小"):
        benchmark.main(["--sizes", "320x240"])


# ---------- 截图探针 ----------


def test_difference_describes_changed_pixels():
    reference = np.zeros((4, 6, 3), np.uint8)
    assert capture_probe.difference(reference, reference) == "逐像素一致"
    assert capture_probe.difference(reference, np.zeros((3, 6, 3), np.uint8)).startswith("尺寸不同")
    changed = reference.copy()
    changed[1:3, 2:4] = 50
    changed[0, 0] = 3  # 在容差以内，不算不同
    assert capture_probe.difference(reference, changed) == "4 个像素不同（占 16.7%），范围 x 2–3，y 1–2"


def test_max_change_between_frames_detects_frozen_captures():
    a = np.zeros((2, 2, 3), np.uint8)
    assert capture_probe.max_change_between_frames([a]) == 0
    assert capture_probe.max_change_between_frames([a, a, a]) == 0
    b = a.copy()
    b[0, 0] = 200
    assert capture_probe.max_change_between_frames([a, b, a]) == 200


def test_image_summary_flags_single_colour_frames():
    assert "疑似黑屏或空帧" in capture_probe.image_summary(np.zeros((10, 10, 3), np.uint8))
    textured = np.arange(300, dtype=np.uint8).reshape(10, 10, 3)
    summary = capture_probe.image_summary(textured)
    assert "疑似黑屏或空帧" not in summary
    assert summary.startswith("10x10，")  # 按 宽x高 打印


def variant(label, backend, area, images, error=None):
    result = capture_probe.VariantResult(label, backend, area, None, images=list(images), error=error)
    result.times_ms = [1.0] * len(images)
    return result


TEXTURED = np.arange(960 * 540 * 3, dtype=np.uint8).reshape(540, 960, 3) % 251
BLANK = np.zeros((540, 960, 3), np.uint8)


class TestProbeConclusion:
    def test_all_failed(self):
        results = [variant("pillow_window/client", "pillow_window", "client", [], "CaptureError: 已最小化")]
        code, lines = capture_probe.conclude(results, None)
        assert code == 1
        assert any("没有一种方式能截到客户区画面" in line for line in lines)

    def test_blank_frames_are_not_usable(self):
        results = [variant("pillow_window/client", "pillow_window", "client", [BLANK, BLANK])]
        code, lines = capture_probe.conclude(results, results[0])
        assert code == 1
        assert any("疑似黑屏或空帧" in line for line in lines)

    def test_default_backend_usable_and_consistent(self):
        pillow = variant("pillow_window/client", "pillow_window", "client", [TEXTURED, TEXTURED])
        printed = variant("print_window/client/full", "print_window", "client", [TEXTURED])
        code, lines = capture_probe.conclude([pillow, printed], pillow)
        assert code == 0
        assert any("默认后端 pillow_window 可用" in line for line in lines)
        assert any("逐像素一致" in line and "print_window/client/full" in line for line in lines)
        assert any("连续多张截图完全不变" in line for line in lines)

    def test_occluded_screen_region_is_explained(self):
        pillow = variant("pillow_window/client", "pillow_window", "client", [TEXTURED])
        screen = variant("screen_region/client", "screen_region", "client", [TEXTURED[:, ::-1]])
        code, lines = capture_probe.conclude([pillow, screen], pillow)
        assert code == 0
        assert any("被别的窗口挡住" in line for line in lines)

    def test_fallback_is_named_when_the_default_backend_fails(self):
        failed = variant("pillow_window/client", "pillow_window", "client", [], "CaptureError: 失败")
        printed = variant("print_window/client/full", "print_window", "client", [TEXTURED])
        code, lines = capture_probe.conclude([failed, printed], None)
        assert code == 0
        assert any("默认后端 pillow_window 不可用（CaptureError: 失败）" in line and "改用 print_window" in line for line in lines)


# ---------- 验收脚本：屏幕截图与窗口表面的比较 ----------


def test_corner_difference_counts_only_pixels_in_the_window_corners():
    window = np.full((40, 60, 3), 100, np.uint8)
    assert acceptance_run.corner_difference(window.copy(), window) == 0
    screen = window.copy()
    screen[:3, :3] = 0  # 系统绘制的窗口圆角
    assert acceptance_run.corner_difference(screen, window) == 9
    screen[-1, -1] = 0
    assert acceptance_run.corner_difference(screen, window) == 10


def test_corner_difference_rejects_a_difference_inside_the_image_or_in_size():
    window = np.full((40, 60, 3), 100, np.uint8)
    screen = window.copy()
    screen[20, 30] = 0
    assert acceptance_run.corner_difference(screen, window) is None
    assert acceptance_run.corner_difference(window[:-1], window) is None
