"""命令行工具对“只含对象像素的模板”的支持：评估、耗时基准和验收脚本里的对比。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import synthetic_scene as ss

import acceptance_run
import benchmark
import evaluate
from screenshot_recognition.matcher import Matcher
from screenshot_recognition.template_store import TemplateStore

SIZE = (960, 540)  # 合成场景按这个尺寸设计


def test_synthetic_templates_can_leave_the_background_out():
    rectangular = evaluate.synthetic_templates(SIZE)
    masked = evaluate.synthetic_templates(SIZE, masked=True)
    assert all(template.mask is None for template in rectangular)
    assert [template.template_id for template in masked] == [template.template_id for template in rectangular]
    for template in masked:
        assert template.mask.shape == template.image.shape[:2] and template.mask.dtype == bool
        assert template.mask.sum() >= 16
    # 圆形的敌人和环形的传送门外接框里有背景，背景不在掩膜里
    assert not masked[0].mask[0, 0]
    assert masked[0].mask.sum() < masked[0].mask.size


def test_evaluate_runs_with_object_pixels_only(tmp_path, capsys):
    output = tmp_path / "report.json"
    code = evaluate.main(["--synthetic", "--frames", "6", "--sweep-frames", "1", "--masked", "--json", str(output)])
    assert code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["frames"] == 6 and set(report["categories"]) == {"enemy", "hero", "item", "portal", "confirm_button", "cancel_button"}
    assert "只含对象像素" in capsys.readouterr().out


def test_benchmark_templates_can_carry_masks():
    _frame, rectangular = benchmark.build_templates((640, 360))
    _frame, masked = benchmark.build_templates((640, 360), masked=True)
    assert all(template.mask is None for template in rectangular)
    assert [template.template_id for template in masked] == [template.template_id for template in rectangular]
    assert all(template.mask is not None and template.mask.shape == template.image.shape[:2] for template in masked)
    assert Matcher(masked).skipped_templates == {}


def test_benchmark_main_reports_masked_templates(tmp_path):
    output = tmp_path / "benchmark.json"
    code = benchmark.main(["--sizes", "640x360", "--counts", "1", "--repeat", "1", "--masked", "--json", str(output)])
    assert code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["masked"] is True and report["recognition"][0]["templates"] == 1


def _report(tp_score_min: float, fn: int, latency: float) -> dict:
    categories = {}
    for name in ("enemy", "hero", "item", "portal", "confirm_button", "cancel_button"):
        truth = 10
        categories[name] = {
            "templates": 1, "truth": truth, "tp": truth - fn, "fp": 0, "fn": fn,
            "precision": 1.0, "recall": (truth - fn) / truth, "tp_score_min": tp_score_min,
            "tp_score_mean": tp_score_min + 0.05, "fp_score_max": None, "positive_min_best": tp_score_min,
            "negative_max_best": 0.4,
        }
    return {"frames": 10, "threshold": 0.86, "iou_threshold": 0.5, "categories": categories,
            "latency_ms": {"mean": latency, "median": latency, "p95": latency, "max": latency},
            "empty_frames": 0, "empty_frames_with_detections": 0, "visual_frames_saved": 0, "sweep": []}


def test_acceptance_compares_rectangular_and_object_only_templates(tmp_path):
    rectangular, masked = tmp_path / "rect.json", tmp_path / "masked.json"
    rectangular.write_text(json.dumps(_report(0.88, 5, 82.0)), encoding="utf-8")
    masked.write_text(json.dumps(_report(0.95, 3, 178.0)), encoding="utf-8")
    evidence = acceptance_run.Evidence(tmp_path)
    acceptance_run.compare_templates(evidence, rectangular, masked)
    assert [check.criterion for check in evidence.checks] == [13, 13] and evidence.passed
    fact = evidence.facts["masked_templates_vs_rectangular"]
    assert fact["rectangular"]["fn"] == 5 * 6 and fact["object_pixels_only"]["fn"] == 3 * 6  # 每个类别 5 个 / 3 个漏报
    assert fact["object_pixels_only"]["latency_mean_ms"] == 178.0

    # 只含对象像素的模板漏报比矩形模板多，或者命中最低分反而更低时，对比不通过
    for index, (misses, score) in enumerate(((6, 0.95), (5, 0.80))):
        worse = tmp_path / f"worse{index}.json"
        worse.write_text(json.dumps(_report(score, misses, 178.0)), encoding="utf-8")
        evidence = acceptance_run.Evidence(tmp_path)
        acceptance_run.compare_templates(evidence, rectangular, worse)
        assert len(evidence.checks) == 2 and not evidence.passed
        assert not evidence.checks[index].passed and evidence.checks[1 - index].passed


def test_saved_object_only_templates_load_back_into_a_matcher(tmp_path):
    """模板库里的透明通道读回来就是匹配用的掩膜：标注 → 保存 → 重新加载这条链路。"""
    frame, truths = ss.compose(*SIZE, [ss.Placement("enemy", 60, 60), ss.Placement("portal", 400, 200)], seed=5)
    store = TemplateStore(tmp_path / "templates")
    store.create_category("敌人", category_id="enemy")
    store.create_category("传送门", category_id="portal")
    for (category, (x, y, width, height)), name in zip(truths, ("enemy", "portal")):
        mask = np.ascontiguousarray(ss.make_sprite(name).mask > 0)
        store.add_template(frame[y : y + height, x : x + width], category, source_size=SIZE, bbox=(x, y, width, height), mask=mask)
    library = store.load(default_threshold=0.86)
    matcher = Matcher(library.templates)
    assert all(template.mask is not None for template in matcher.templates)
    result = matcher.match(frame)
    assert sorted(detection.bbox for detection in result) == sorted(
        (x, y, width, height) for _category, (x, y, width, height) in truths
    )
    assert all(detection.score > 0.99 for detection in result)
    assert Path(store.list_templates()[0].image_path).suffix == ".png"
