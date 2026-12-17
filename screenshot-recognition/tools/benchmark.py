"""耗时基准：单帧识别耗时随模板数量和画面尺寸的变化；可选测真实窗口的截图耗时。

识别（离线，不需要目标窗口）。用合成场景生成画面和模板，画面里确实有这些目标，
所以每张模板都会走完整的匹配流程::

    .venv\\Scripts\\python.exe tools\\benchmark.py
    .venv\\Scripts\\python.exe tools\\benchmark.py --sizes 960x540,1920x1080 --counts 1,4,8,16 --repeat 5
    .venv\\Scripts\\python.exe tools\\benchmark.py --gray          # 对比“不保留颜色”时的耗时
    .venv\\Scripts\\python.exe tools\\benchmark.py --json data\\benchmark.json

截图（对真实窗口）。每个后端连续截图若干次，只记录耗时，不保存截图内容::

    .venv\\Scripts\\python.exe tools\\benchmark.py --pid 12345 --capture-only

结果是这台电脑、这些参数下的实测值；换电脑、换 OpenCV 版本或换模板后需要重新测量。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from pathlib import Path

import cv2
import numpy as np

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "src"))

import synthetic_scene as ss  # noqa: E402
from cli_format import print_table  # noqa: E402
from target_lookup import TargetLookupError, add_target_arguments, find_target  # noqa: E402
from screenshot_recognition.matcher import MIN_MASK_PIXELS, Matcher, Template  # noqa: E402
from screenshot_recognition.process_picker import WindowLostError  # noqa: E402
from screenshot_recognition.window_capture import SUPPORTED_AREAS, CaptureError, capture  # noqa: E402

DEFAULT_SIZES = "640x360,960x540,1280x720,1920x1080"
DEFAULT_COUNTS = "1,2,4,8,16"
# 每个精灵按几种不同的内缩各裁一张：它们互不相同，但都来自同一个目标。
INSETS = (0, 2, 4, 6)
SPRITES = ("enemy", "enemy_attack", "hero", "item", "portal", "cancel_button", "confirm_button")
CATEGORY_NAMES = {
    "enemy": "敌人", "hero": "英雄", "item": "道具", "portal": "传送门",
    "cancel_button": "取消按钮", "confirm_button": "确认按钮",
}


def parse_size(text: str) -> tuple[int, int]:
    width, _, height = text.lower().partition("x")
    try:
        size = (int(width), int(height))
    except ValueError:
        raise SystemExit(f"--sizes 里有无法识别的尺寸: {text!r}（应形如 960x540）") from None
    if size[0] < 640 or size[1] < 360:
        raise SystemExit(f"画面尺寸太小: {text!r}（至少 640x360，否则放不下全部精灵）")
    return size


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="测量单帧识别耗时随模板数量和画面尺寸的变化，以及真实窗口的截图耗时。",
        epilog="不带目标窗口参数时只做离线的识别耗时测量。",
    )
    parser.add_argument("--sizes", default=DEFAULT_SIZES, help=f"逗号分隔的画面尺寸（默认 {DEFAULT_SIZES}）")
    parser.add_argument("--counts", default=DEFAULT_COUNTS, help=f"逗号分隔的模板数量（默认 {DEFAULT_COUNTS}）")
    parser.add_argument("--repeat", type=int, default=5, help="每个组合重复测量的次数，取平均（默认 5）")
    parser.add_argument("--gray", action="store_true", help="匹配时不保留颜色（对比用）")
    parser.add_argument("--masked", action="store_true", help="模板只含对象像素（带掩膜），用来和矩形模板对比耗时")
    parser.add_argument("--json", type=Path, help="把测量结果另存为 JSON")
    parser.add_argument("--capture-only", action="store_true", help="只测真实窗口的截图耗时，跳过识别耗时")
    add_target_arguments(parser)
    return parser.parse_args(argv)


def build_templates(size: tuple[int, int], *, masked: bool = False) -> tuple[np.ndarray, list[Template]]:
    """一幅含有全部精灵的画面，以及从这幅画面上裁出来的模板。

    模板按精灵轮流排列，“模板数量”增加时各类别大致均匀增加。enemy 和 enemy_attack
    属于同一个类别的两种姿态，所以模板 ID 用精灵名而不是类别名区分。

    这里的内缩模板只是为了凑数量、测耗时，不是推荐的做法：同一类别里一张模板只框目标的
    一小块时，它和整张模板会在同一个目标上各出一个框。真实的模板应当框住整个目标。

    masked=True 时每张模板带上精灵真实占的像素作为掩膜（只比较对象像素），用来和矩形模板对比耗时。
    """
    width, height = size
    placements = []
    x = y = 10
    for name in SPRITES:
        sprite = ss.make_sprite(name)
        if x + sprite.width > width - 10:
            x = 10
            y += 70
        placements.append(ss.Placement(name, x, y))
        x += sprite.width + 12
    frame, truths = ss.compose(width, height, placements, seed=101)
    templates: list[Template] = []
    for placement, (category, (tx, ty, tw, th)) in zip(placements, truths):
        for inset in INSETS:
            if tw - 2 * inset < 8 or th - 2 * inset < 8:
                continue
            crop = frame[ty + inset : ty + th - inset, tx + inset : tx + tw - inset]
            mask = None
            if masked:
                mask = np.ascontiguousarray(ss.make_sprite(placement.sprite).mask[inset : th - inset, inset : tw - inset] > 0)
                if int(mask.sum()) < MIN_MASK_PIXELS:
                    continue
            templates.append(
                Template(
                    template_id=f"{placement.sprite}-{inset}",
                    category_id=category,
                    category_name=CATEGORY_NAMES[category],
                    image=np.ascontiguousarray(crop),
                    threshold=0.86,
                    mask=mask,
                )
            )
    return frame, templates


def covered_objects(templates: list[Template]) -> int:
    """这些模板覆盖了画面里的几个目标（同一精灵的多张内缩模板算一个）。"""
    return len({template.template_id.rsplit("-", 1)[0] for template in templates})


def benchmark_recognition(frame: np.ndarray, templates: list[Template], count: int, repeat: int, *, gray: bool) -> dict:
    chosen = templates[:count]
    matcher = Matcher(chosen, preserve_color=not gray)
    detections = len(matcher.match(frame))  # 第一遍同时当作预热
    times = []
    for _ in range(repeat):
        started = time.perf_counter()
        matcher.match(frame)
        times.append((time.perf_counter() - started) * 1000.0)
    mean = float(np.mean(times))
    return {
        "size": f"{frame.shape[1]}x{frame.shape[0]}",
        "templates": len(matcher.templates),
        "mean_ms": mean,
        "min_ms": float(min(times)),
        "max_ms": float(max(times)),
        "per_template_ms": mean / max(1, len(matcher.templates)),
        "expected_detections": covered_objects(chosen),
        "detections": detections,
    }


def print_recognition_table(rows: list[dict], sizes: list[tuple[int, int]], counts: list[int], repeat: int, preserve_color: bool) -> None:
    headers = ["画面尺寸"] + [f"{count} 张模板" for count in counts]
    table = []
    for size in sizes:
        label = f"{size[0]}x{size[1]}"
        cells = [label]
        for count in counts:
            row = next((item for item in rows if item["size"] == label and item["templates"] == count), None)
            cells.append(f"{row['mean_ms']:.1f}" if row else "-")
        table.append(cells)
    print_table(
        f"== 单帧识别耗时（毫秒；每个组合测 {repeat} 次取平均；保留颜色={'是' if preserve_color else '否'}）",
        headers, table,
    )
    largest = rows[-1] if rows else None
    if largest is not None:
        print(
            f"\n最大组合（{largest['size']}，{largest['templates']} 张模板）折合每张模板约 "
            f"{largest['per_template_ms']:.1f} ms；耗时主要取决于画面尺寸，模板自身大小影响很小。"
        )
        print(
            "采样间隔应大于 单帧识别耗时 + 截图耗时，否则识别跟不上采集，待处理帧会被更新的帧替换，"
            "界面上的“丢弃帧”计数会持续增长。"
        )
    # 检测数量可能多于目标数：同一精灵的内缩模板和整张模板在同一个目标上都得高分，
    # 两个框的 IoU 低于去重门槛时各留一个。这是去重算法的正常表现，所以这里只把漏检当作异常。
    missed = [row for row in rows if row["detections"] < row["expected_detections"]]
    if missed:
        print(f"\n注意: 有 {len(missed)} 个组合出现了漏检，详见 JSON（detections / expected_detections）。")


def benchmark_capture(window, rounds: int) -> list[dict]:
    rows: list[dict] = []
    for backend, areas in SUPPORTED_AREAS.items():
        for area in areas:
            times: list[float] = []
            error: str | None = None
            for _ in range(rounds):
                started = time.perf_counter()
                try:
                    capture(window.hwnd, backend, area, expected_pid=window.pid)
                except (CaptureError, WindowLostError) as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    break
                times.append((time.perf_counter() - started) * 1000.0)
                time.sleep(0.05)
            row = {"backend": backend, "area": area, "ok": bool(times), "error": error}
            if times:
                row.update(
                    times_ms=times,
                    mean_ms=float(np.mean(times)),
                    min_ms=float(min(times)),
                    max_ms=float(max(times)),
                    p95_ms=float(np.percentile(times, 95)),
                )
            rows.append(row)
    return rows


def print_capture_table(rows: list[dict]) -> None:
    table = []
    for row in rows:
        label = f"{row['backend']}/{row['area']}"
        if row["ok"]:
            table.append(
                [label, str(len(row["times_ms"])), f"{row['mean_ms']:.1f}", f"{row['min_ms']:.1f}", f"{row['p95_ms']:.1f}", f"{row['max_ms']:.1f}"]
            )
        else:
            table.append([label, "失败", "", "", "", row["error"] or ""])
    print_table("== 真实窗口截图耗时（毫秒）", ["后端/区域", "次数", "平均", "最小", "P95", "最大"], table)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.repeat < 1:
        raise SystemExit("--repeat 必须至少为 1")
    sizes = [parse_size(text) for text in args.sizes.split(",") if text.strip()]
    try:
        counts = sorted({int(text) for text in args.counts.split(",") if text.strip()})
    except ValueError:
        raise SystemExit("--counts 里只能写整数") from None
    if not sizes or not counts or min(counts) < 1:
        raise SystemExit("--sizes 和 --counts 不能为空，模板数量必须至少为 1")

    wants_target = args.pid is not None or bool(args.name) or args.hwnd is not None
    window = None
    if wants_target:
        try:
            window = find_target(args)
        except TargetLookupError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2

    report: dict = {
        "platform": f"{platform.system()} {platform.release()} build {platform.version()}",
        "python": platform.python_version(),
        "opencv": cv2.__version__,
        "numpy": np.__version__,
        "cpu_count": os.cpu_count() or 0,
        "preserve_color": not args.gray,
        "masked": args.masked,
        "repeat": args.repeat,
        "recognition": [],
        "capture": [],
    }

    if not args.capture_only:
        print(
            f"识别耗时测量: 画面尺寸 {[f'{s[0]}x{s[1]}' for s in sizes]}，模板数量 {counts}，"
            f"每个组合 {args.repeat} 次，保留颜色={not args.gray}" + ("，模板只含对象像素（带掩膜）" if args.masked else "")
        )
        for size in sizes:
            frame, templates = build_templates(size, masked=args.masked)
            for count in counts:
                if count > len(templates):
                    print(f"  跳过 {size[0]}x{size[1]} / {count} 张模板: 这幅画面最多能裁出 {len(templates)} 张互不相同的模板")
                    continue
                row = benchmark_recognition(frame, templates, count, args.repeat, gray=args.gray)
                report["recognition"].append(row)
                print(
                    f"  {row['size']} / {row['templates']} 张模板: 平均 {row['mean_ms']:.1f} ms"
                    f"（最小 {row['min_ms']:.1f}，最大 {row['max_ms']:.1f}），检测 {row['detections']} 个"
                )
        print_recognition_table(report["recognition"], sizes, counts, args.repeat, not args.gray)

    if window is not None:
        report["capture"] = benchmark_capture(window, args.rounds)
        print_capture_table(report["capture"])

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入 {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
