"""在带标注的验证集上评估识别效果：分类别报告误报（FP）、漏报（FN）和处理时延。

这里不预设准确率目标：模板匹配的准确率取决于你的模板、画面和阈值，必须用自己的数据测量。
数字是哪台电脑、哪套数据、哪个阈值下测出来的，报告里都会写明。

数据来源一：合成验证集（不需要目标窗口）。模板从一幅训练画面上裁下来，验证画面换用不同的
背景并加噪声、明暗变化和模糊；每 7 帧有一帧没有任何目标，用来检查误报::

    .venv\\Scripts\\python.exe tools\\evaluate.py --synthetic
    .venv\\Scripts\\python.exe tools\\evaluate.py --synthetic --frames 300 --noise 8 --brightness 30 --blur 5
    .venv\\Scripts\\python.exe tools\\evaluate.py --synthetic --json data\\evaluate.json --save-visual data\\evaluate-frames

数据来源二：自己的截图（推荐，结论才适用于真实目标）。准备一个数据集目录::

    my-dataset/
      dataset.json
      frames/0001.png ...

dataset.json 列出每张截图里有哪些目标（框为原图像素坐标 [x, y, 宽, 高]；没有目标的帧写空数组）::

    {
      "frames": [
        {"image": "frames/0001.png", "objects": [{"category": "enemy", "bbox": [412, 180, 44, 44]}]},
        {"image": "frames/0002.png", "objects": []}
      ]
    }

category 是模板库里的类别 ID（主界面“模板管理”里能看到）。模板库就是主程序保存的目录::

    .venv\\Scripts\\python.exe tools\\evaluate.py --dataset my-dataset\\dataset.json --templates data\\templates

判定规则：一个检测与同一类别的真值框 IoU 不低于 --iou（默认 0.5）才算命中；每个真值最多配对一个检测，
检测按分数从高到低配对。没配上检测的真值计为漏报（FN），没配上真值的检测计为误报（FP）。

时延：离线评估只能测“处理耗时”（识别一帧的时间，与实时管线里的“识别耗时”是同一口径）。
“结果帧年龄”包含等待识别的时间，必须在实时管线上看（主界面的指标和日志里有）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

import cv2
import numpy as np

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "src"))

import synthetic_scene as ss  # noqa: E402
from cli_format import percent, print_table  # noqa: E402
from screenshot_recognition.matcher import Matcher, Template, box_iou  # noqa: E402
from screenshot_recognition.models import Detection, Frame  # noqa: E402
from screenshot_recognition.template_store import TemplateStore, TemplateStoreError, read_png  # noqa: E402

DEFAULT_THRESHOLD = 0.86
DEFAULT_IOU = 0.5
# 训练画面里各精灵的位置：互不重叠，模板四周会带到训练背景的像素（和真实标注一样）。
TRAINING_PLACEMENTS = (
    ss.Placement("enemy", 60, 60), ss.Placement("enemy_attack", 140, 60), ss.Placement("hero", 220, 60),
    ss.Placement("item", 290, 70), ss.Placement("portal", 340, 50),
    ss.Placement("confirm_button", 430, 60), ss.Placement("cancel_button", 580, 60),
)
CATEGORY_NAMES = {
    "enemy": "敌人", "hero": "英雄", "item": "道具", "portal": "传送门",
    "cancel_button": "取消按钮", "confirm_button": "确认按钮",
}
TRAINING_SEED = 5100
VALIDATION_SEEDS = (9001, 9002, 9003)
EMPTY_FRAME_EVERY = 7


@dataclass
class Sample:
    """一帧验证画面和它的真值。objects 为 (类别 ID, (x, y, 宽, 高))。"""
    name: str
    image: np.ndarray
    objects: list[tuple[str, tuple[int, int, int, int]]]


@dataclass
class CategoryTally:
    templates: int = 0
    truth: int = 0
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tp_scores: list[float] = field(default_factory=list)
    fp_scores: list[float] = field(default_factory=list)
    positive_min_best: float | None = None  # 含有该类别的帧里，该类别最高分的 minimum
    negative_max_best: float | None = None  # 不含该类别的帧里，该类别最高分的 maximum

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="在带标注的验证集上分类别评估误报、漏报和处理时延。",
        epilog="不带 --synthetic 也不带 --dataset 时只打印这段说明。",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--synthetic", action="store_true", help="用合成场景生成验证集")
    source.add_argument("--dataset", type=Path, help="自己的数据集描述文件 dataset.json")
    parser.add_argument("--frames", type=int, default=200, help="合成验证集的帧数（默认 200）")
    parser.add_argument("--size", default="960x540", help="合成验证集的画面尺寸（默认 960x540）")
    parser.add_argument("--noise", type=float, default=6.0, help="合成验证集的高斯噪声标准差（默认 6）")
    parser.add_argument("--brightness", type=float, default=20.0, help="合成验证集每帧的明暗变化幅度 ±（默认 20）")
    parser.add_argument("--blur", type=int, default=3, help="合成验证集的高斯模糊核大小，0 表示不模糊（默认 3）")
    parser.add_argument("--templates", type=Path, default=Path("data") / "templates", help="模板库目录（默认 data/templates）")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help=f"评估用的相似度阈值（默认 {DEFAULT_THRESHOLD}）")
    parser.add_argument("--iou", type=float, default=DEFAULT_IOU, help=f"判定命中的 IoU 门槛（默认 {DEFAULT_IOU}）")
    parser.add_argument("--sweep-frames", type=int, default=60, help="阈值扫描使用验证集的前多少帧（默认 60）")
    parser.add_argument("--json", type=Path, help="把结果另存为 JSON")
    parser.add_argument("--save-visual", type=Path, help="把有误报或漏报的帧（以及前 3 帧）画上框存成 PNG")
    parser.add_argument("--masked", action="store_true", help="模板只含对象像素（相当于在标注界面点选对象），用来和矩形模板对比")
    return parser.parse_args(argv)


# ---------- 数据来源 ----------


def parse_size(text: str) -> tuple[int, int]:
    width, _, height = text.lower().partition("x")
    try:
        size = (int(width), int(height))
    except ValueError:
        raise SystemExit(f"--size 无法识别: {text!r}（应形如 960x540）") from None
    if size[0] < 960 or size[1] < 540:
        raise SystemExit(f"--size 太小: {text!r}（合成场景按 960x540 设计，请使用 960x540 或更大的画面）")
    return size


def synthetic_templates(size: tuple[int, int], *, masked: bool = False) -> list[Template]:
    """从训练画面上裁出模板；训练画面的背景与验证画面不同。

    masked=True 时只把精灵真正占的像素当作模板（相当于在标注界面点一下选中整个对象），
    背景不参与比较；默认是矩形模板，带着训练画面的背景。
    """
    training_frame, truths = ss.compose(size[0], size[1], TRAINING_PLACEMENTS, seed=TRAINING_SEED)
    templates = []
    for placement, (category, (x, y, width, height)) in zip(TRAINING_PLACEMENTS, truths):
        mask = np.ascontiguousarray(ss.make_sprite(placement.sprite).mask > 0) if masked else None
        templates.append(
            Template(
                template_id=f"train-{placement.sprite}",
                category_id=category,
                category_name=CATEGORY_NAMES[category],
                image=np.ascontiguousarray(training_frame[y : y + height, x : x + width]),
                threshold=DEFAULT_THRESHOLD,
                mask=mask,
            )
        )
    return templates


def synthetic_samples(count: int, size: tuple[int, int], *, noise: float, brightness: float, blur: int) -> list[Sample]:
    backgrounds = [ss.make_background(size[0], size[1], seed) for seed in VALIDATION_SEEDS]
    samples = []
    for tick in range(count):
        background = backgrounds[tick % len(backgrounds)]  # 背景轮换，模拟轻微的背景变化
        empty = tick % EMPTY_FRAME_EVERY == EMPTY_FRAME_EVERY - 1
        placements = [] if empty else ss.default_placements(tick, size)
        image, truths = ss.compose(size[0], size[1], placements, background=background)
        shift = ((tick * 37) % 201 - 100) / 100.0 * brightness  # 每帧的明暗变化不同，但可复现
        image = ss.perturb(image, noise=noise, brightness=shift, blur=blur, seed=tick)
        samples.append(Sample(f"synthetic-{tick:04d}" + ("-empty" if empty else ""), image, truths))
    return samples


def library_templates(root: Path, default_threshold: float) -> tuple[list[Template], list[str]]:
    """读取主程序保存的模板库；问题文件不参与评估，原因通过返回值告诉用户。"""
    library = TemplateStore(root).load(default_threshold=default_threshold)
    problems = [f"{problem}" for problem in library.problems]
    for category in library.categories:
        if not category.enabled:
            problems.append(f"类别 {category.name} [{category.id}] 已停用，它的模板不参与匹配")
    return list(library.templates), problems


def dataset_samples(path: Path) -> list[Sample]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"无法读取数据集描述文件 {path}: {exc}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path} 不是合法的 JSON: {exc}")
    if not isinstance(data, dict) or not isinstance(data.get("frames"), list):
        raise SystemExit(f"{path} 里需要有 frames 数组，每项形如 {{\"image\": \"frames/0001.png\", \"objects\": [{{\"category\": \"enemy\", \"bbox\": [x, y, w, h]}}]}}")
    samples = []
    for index, entry in enumerate(data["frames"], start=1):
        try:
            image_path = path.parent / entry["image"]
            image = read_png(image_path)
        except KeyError as exc:
            raise SystemExit(f"{path} 第 {index} 项缺少字段 {exc}") from None
        except TemplateStoreError as exc:
            raise SystemExit(str(exc))
        objects = []
        for item in entry.get("objects", []):
            x, y, width, height = (int(value) for value in item["bbox"])
            if width <= 0 or height <= 0 or x < 0 or y < 0 or x + width > image.shape[1] or y + height > image.shape[0]:
                raise SystemExit(f"{path} 第 {index} 项的真值框 {item['bbox']} 超出画面范围")
            objects.append((str(item["category"]), (x, y, width, height)))
        samples.append(Sample(str(entry["image"]), image, objects))
    return samples


# ---------- 评估 ----------


def assign(
    detections, objects: list[tuple[str, tuple[int, int, int, int]]], iou_threshold: float
) -> tuple[list[tuple[Detection, tuple]], list[Detection], list[tuple]]:
    """检测与真值配对。返回 (配上的对, 误报, 漏报)。"""
    remaining = list(objects)
    pairs: list[tuple[Detection, tuple]] = []
    false_positives: list[Detection] = []
    for detection in sorted(detections, key=lambda item: -item.score):
        best_index = None
        best_iou = iou_threshold
        for index, (category, bbox) in enumerate(remaining):
            if category != detection.category_id:
                continue
            iou = box_iou(detection.bbox, bbox)
            if iou >= best_iou:
                best_index, best_iou = index, iou
        if best_index is None:
            false_positives.append(detection)
        else:
            pairs.append((detection, remaining.pop(best_index)))
    return pairs, false_positives, remaining


def evaluate(
    samples: list[Sample],
    matcher: Matcher,
    *,
    threshold: float | None = None,
    iou_threshold: float = DEFAULT_IOU,
    measure_latency: bool = True,
    visual_dir: Path | None = None,
) -> dict:
    tallies: dict[str, CategoryTally] = {}
    for template in matcher.templates:
        tallies.setdefault(template.category_id, CategoryTally()).templates += 1
    latencies: list[float] = []
    empty_frames = empty_with_detections = 0
    visual_count = 0

    for index, sample in enumerate(samples, start=1):
        if measure_latency:
            result = matcher.detect(Frame.create(index, sample.image))
            detections, stats = result.detections, result.category_stats
            latencies.append(result.processing_ms)
        else:
            detections = matcher.match(sample.image, threshold=threshold)
            stats = {}
        pairs, false_positives, misses = assign(detections, sample.objects, iou_threshold)
        present = {category for category, _ in sample.objects}
        for category, _bbox in sample.objects:
            tallies.setdefault(category, CategoryTally()).truth += 1
        for detection, _bbox in pairs:
            tally = tallies[detection.category_id]
            tally.tp += 1
            tally.tp_scores.append(detection.score)
        for detection in false_positives:
            tally = tallies.setdefault(detection.category_id, CategoryTally())
            tally.fp += 1
            tally.fp_scores.append(detection.score)
        for category, _bbox in misses:
            tallies[category].fn += 1
        for category, stat in stats.items():
            best = stat.best_score
            if not math.isfinite(best):
                continue
            tally = tallies.setdefault(category, CategoryTally())
            if category in present:
                tally.positive_min_best = best if tally.positive_min_best is None else min(tally.positive_min_best, best)
            else:
                tally.negative_max_best = best if tally.negative_max_best is None else max(tally.negative_max_best, best)
        if not sample.objects:
            empty_frames += 1
            empty_with_detections += bool(detections)
        if visual_dir is not None and (false_positives or misses or index <= 3):
            save_visual(visual_dir / f"{index:04d}-{Path(sample.name).stem}.png", sample, pairs, false_positives, misses)
            visual_count += 1

    return {
        "frames": len(samples),
        "threshold": threshold if threshold is not None else _threshold_of(matcher),
        "iou_threshold": iou_threshold,
        "categories": {category: _as_dict(tally) for category, tally in sorted(tallies.items())},
        "latency_ms": _latency_stats(latencies),
        "empty_frames": empty_frames,
        "empty_frames_with_detections": empty_with_detections,
        "visual_frames_saved": visual_count,
    }


def _threshold_of(matcher: Matcher) -> float:
    return matcher.templates[0].threshold if matcher.templates else DEFAULT_THRESHOLD


def _as_dict(tally: CategoryTally) -> dict:
    return {
        "templates": tally.templates,
        "truth": tally.truth,
        "tp": tally.tp,
        "fp": tally.fp,
        "fn": tally.fn,
        "precision": tally.precision,
        "recall": tally.recall,
        "tp_score_min": min(tally.tp_scores) if tally.tp_scores else None,
        "tp_score_mean": float(np.mean(tally.tp_scores)) if tally.tp_scores else None,
        "fp_score_max": max(tally.fp_scores) if tally.fp_scores else None,
        "positive_min_best": tally.positive_min_best,
        "negative_max_best": tally.negative_max_best,
    }


def _latency_stats(values: list[float]) -> dict:
    if not values:
        return {}
    return {
        "mean": float(np.mean(values)),
        "median": float(np.median(values)),
        "p95": float(np.percentile(values, 95)),
        "max": float(max(values)),
    }


def _fmt(value: float | None, digits: int = 3) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def save_visual(path: Path, sample: Sample, pairs, false_positives, misses) -> None:
    """存一帧诊断图：绿色细框是真值，红色粗框是检测；漏掉的真值画黄色，误报画红色并标分数。"""
    image = sample.image.copy()
    for detection, _bbox in pairs:
        x, y, width, height = detection.bbox
        cv2.rectangle(image, (x, y), (x + width, y + height), (0, 200, 0), 1)
    for detection in false_positives:
        x, y, width, height = detection.bbox
        cv2.rectangle(image, (x, y), (x + width, y + height), (0, 0, 255), 2)
        cv2.putText(image, f"FP {detection.category_id} {detection.score:.2f}", (x, max(12, y - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 255), 1, cv2.LINE_AA)
    for category, (x, y, width, height) in misses:
        cv2.rectangle(image, (x, y), (x + width, y + height), (0, 220, 255), 2)
        cv2.putText(image, f"FN {category}", (x, max(12, y - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 220, 255), 1, cv2.LINE_AA)
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buffer = cv2.imencode(".png", image)
    if ok:
        path.write_bytes(buffer.tobytes())


def print_report(report: dict, names: dict[str, str], source: str) -> None:
    print()
    print(f"== 验证结果（{source}）")
    print(
        f"帧数 {report['frames']}，阈值 {report['threshold']:.2f}，命中判定 IoU >= {report['iou_threshold']:.2f}"
    )
    headers = ["类别", "模板", "真值", "TP", "FP", "FN", "精确率", "召回率", "命中最低分", "正例最低分", "负例最高分"]
    rows = []
    total = CategoryTally()
    for category, item in report["categories"].items():
        name = names.get(category)
        label = f"{name} [{category}]" if name and name != category else category
        rows.append(
            [
                label,
                str(item["templates"]),
                str(item["truth"]),
                str(item["tp"]),
                str(item["fp"]),
                str(item["fn"]),
                percent(item["tp"], item["tp"] + item["fp"]),
                percent(item["tp"], item["tp"] + item["fn"]),
                _fmt(item["tp_score_min"]),
                _fmt(item["positive_min_best"]),
                _fmt(item["negative_max_best"]),
            ]
        )
        for key in ("templates", "truth", "tp", "fp", "fn"):
            setattr(total, key, getattr(total, key) + item[key])
    rows.append(
        [
            "合计", str(total.templates), str(total.truth), str(total.tp), str(total.fp), str(total.fn),
            percent(total.tp, total.tp + total.fp), percent(total.tp, total.tp + total.fn), "", "", "",
        ]
    )
    print_table(f"分类别结果（{report['frames']} 帧）", headers, rows)
    print()
    print("说明: 命中最低分 = 配对成功的检测里最低的相似度；正例最低分 = 含有该类别的帧里该类别最高分的 minimum；")
    print("      负例最高分 = 不含该类别的帧里该类别最高分的 maximum。阈值应落在两者之间，否则这个类别无法兼顾误报和漏报。")
    if report["empty_frames"]:
        print(f"没有任何目标的帧: {report['empty_frames']} 帧，其中出现检测（误报）的 {report['empty_frames_with_detections']} 帧。")
    latency = report["latency_ms"]
    if latency:
        print(
            f"处理耗时（毫秒）: 平均 {latency['mean']:.1f}，中位 {latency['median']:.1f}，"
            f"P95 {latency['p95']:.1f}，最大 {latency['max']:.1f}"
        )
    if report.get("visual_frames_saved"):
        print(f"诊断图（绿=真值，红=误报，黄=漏报）已保存 {report['visual_frames_saved']} 帧。")


def sweep(samples: list[Sample], matcher: Matcher, thresholds: list[float], iou_threshold: float) -> list[dict]:
    rows = []
    for threshold in thresholds:
        tp = fp = fn = 0
        for sample in samples:
            detections = matcher.match(sample.image, threshold=threshold)
            pairs, false_positives, misses = assign(detections, sample.objects, iou_threshold)
            tp += len(pairs)
            fp += len(false_positives)
            fn += len(misses)
        rows.append({"threshold": threshold, "tp": tp, "fp": fp, "fn": fn, "errors": fp + fn})
    return rows


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not 0 < args.iou <= 1:
        raise SystemExit("--iou 必须在 (0, 1] 内")
    if not 0 <= args.threshold <= 1:
        raise SystemExit("--threshold 必须在 [0, 1] 内")
    visual_dir = args.save_visual

    if args.synthetic:
        size = parse_size(args.size)
        templates = [replace(template, threshold=args.threshold) for template in synthetic_templates(size, masked=args.masked)]
        samples = synthetic_samples(args.frames, size, noise=args.noise, brightness=args.brightness, blur=args.blur)
        names = {template.category_id: template.category_name for template in templates}
        source = (
            f"合成验证集: {args.frames} 帧 {size[0]}x{size[1]}，噪声 sigma={args.noise:g}，"
            f"明暗变化 ±{args.brightness:g}，模糊核 {args.blur}；模板裁自另一幅训练画面"
            + ("，只含对象像素（带掩膜）" if args.masked else "（矩形，含训练画面的背景）")
        )
        warnings: list[str] = []
    elif args.dataset:
        try:
            library, warnings = library_templates(args.templates, args.threshold)
        except TemplateStoreError as exc:
            raise SystemExit(f"无法读取模板库 {args.templates}: {exc}")
        if not library:
            raise SystemExit(f"模板库 {args.templates} 里没有可用的模板。")
        templates = library
        samples = dataset_samples(args.dataset)
        if not samples:
            raise SystemExit(f"{args.dataset} 里没有帧。")
        names = Matcher(templates).category_names
        source = f"数据集 {args.dataset}，{len(samples)} 帧；模板库 {args.templates}，{len(templates)} 张模板"
    else:
        parse_args(["--help"])  # 打印用法后退出

    matcher = Matcher(templates)
    for template_id, reason in matcher.skipped_templates.items():
        warnings.append(f"模板 {template_id} 不参与匹配: {reason}")
    for warning in warnings:
        print(f"注意: {warning}")
    if visual_dir:
        visual_dir.mkdir(parents=True, exist_ok=True)

    report = evaluate(samples, matcher, threshold=None, iou_threshold=args.iou, visual_dir=visual_dir)
    print_report(report, names, source)

    thresholds = [round(0.70 + 0.02 * step, 2) for step in range(15)]  # 0.70 … 0.98
    sweep_samples = samples[: max(1, args.sweep_frames)]
    sweep_rows = sweep(sweep_samples, matcher, thresholds, args.iou)
    print_table(
        f"阈值扫描（验证集的前 {len(sweep_samples)} 帧；误报 + 漏报最少的地方标了 *）",
        ["阈值", "TP", "FP", "FN", "误报+漏报"],
        [
            [f"{row['threshold']:.2f}" + (" *" if row["errors"] == min(item["errors"] for item in sweep_rows) else ""), str(row["tp"]), str(row["fp"]), str(row["fn"]), str(row["errors"])]
            for row in sweep_rows
        ],
    )
    print("阈值越高误报越少、漏报越多。扫描只在一段阈值上统计总数，各类别的最佳阈值仍要看上面的正例最低分和负例最高分。")
    report["sweep"] = sweep_rows

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入 {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
