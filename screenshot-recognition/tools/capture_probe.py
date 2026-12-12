"""截图后端探针：在真实目标程序上验证三种截图后端，确定哪些后端可用。

哪种后端能对目标程序产生尺寸正确、内容可用的画面，必须在目标电脑上实测，程序不会替你决定。
这个工具对每个“后端/区域”组合连续截图若干次并做对比，把最后一次成功的截图存成 PNG 供人检查。
截图只写入 --out 目录，不上传。

用法（项目根目录下）::

    .venv\\Scripts\\python.exe tools\\capture_probe.py --pid 12345
    .venv\\Scripts\\python.exe tools\\capture_probe.py --name Game.exe --title "My Game"
    .venv\\Scripts\\python.exe tools\\capture_probe.py --pid 12345 --hwnd 5678 --rounds 10 --out data\\capture-probe

没有游戏客户端时，可以先用合成目标窗口练习::

    .venv\\Scripts\\python.exe tools\\synthetic_target.py --static
    .venv\\Scripts\\python.exe tools\\capture_probe.py --name python.exe --title 合成目标

退出码：0 = 至少一个组合成功；1 = 没有任何组合返回有效画面；2 = 参数错误或没找到唯一的候选窗口。
"""
from __future__ import annotations

import argparse
import platform
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
from PIL import __version__ as PIL_VERSION

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "src"))

from target_lookup import TargetLookupError, add_target_arguments, describe, find_target, process_name_of  # noqa: E402
from screenshot_recognition import __version__  # noqa: E402
from screenshot_recognition.capture_scheduler import is_blank  # noqa: E402
from screenshot_recognition.dpi import current_dpi_awareness, system_dpi  # noqa: E402
from screenshot_recognition.process_picker import WindowLostError  # noqa: E402
from screenshot_recognition.window_capture import (  # noqa: E402
    CaptureError,
    capture,
    capture_rect,
    desktop_rect,
    rect_is_on_desktop,
)

# (标签, 后端, 区域, PrintWindow 是否带 PW_RENDERFULLCONTENT)。None 表示该参数不适用。
VARIANTS: tuple[tuple[str, str, str, bool | None], ...] = (
    ("pillow_window/client", "pillow_window", "client", None),
    ("print_window/client/full", "print_window", "client", True),
    ("print_window/client/basic", "print_window", "client", False),
    ("print_window/window/full", "print_window", "window", True),
    ("print_window/window/basic", "print_window", "window", False),
    ("screen_region/client", "screen_region", "client", None),
    ("screen_region/window", "screen_region", "window", None),
)

# 超过这个差值才算像素不同；系统给窗口圆角做抗锯齿会让边缘个别像素有 1–2 级的差别。
PIXEL_TOLERANCE = 8


@dataclass
class VariantResult:
    label: str
    backend: str
    area: str
    full_content: bool | None
    images: list[np.ndarray] = field(default_factory=list)
    times_ms: list[float] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return bool(self.images)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="在真实目标窗口上验证三种截图后端，确定哪些后端可用。",
        epilog="退出码：0 至少一个组合成功；1 没有任何组合返回有效画面；2 参数错误或候选窗口不唯一。",
    )
    add_target_arguments(parser)
    parser.add_argument(
        "--out", type=Path, default=Path("data") / "capture-probe", help="截图 PNG 的保存目录（默认 data/capture-probe）"
    )
    return parser.parse_args(argv)


def run_variant(
    hwnd: int, pid: int, label: str, backend: str, area: str, full_content: bool | None, rounds: int
) -> VariantResult:
    """连续截图 rounds 次；第一次失败就停止，记录错误。"""
    result = VariantResult(label, backend, area, full_content)
    for _ in range(rounds):
        started = time.perf_counter()
        try:
            image = capture(
                hwnd, backend, area, expected_pid=pid,
                full_content=True if full_content is None else full_content,
            )
        except (CaptureError, WindowLostError) as exc:
            result.error = f"{type(exc).__name__}: {exc}"
            break
        result.times_ms.append((time.perf_counter() - started) * 1000.0)
        result.images.append(image)
        time.sleep(0.05)
    return result


def image_summary(image: np.ndarray) -> str:
    height, width = image.shape[:2]
    text = f"{width}x{height}，平均亮度 {image.mean():.0f}，标准差 {image.std():.0f}"
    if is_blank(image):
        text += "；疑似黑屏或空帧（整幅只有一个颜色）"
    return text


def max_change_between_frames(images: list[np.ndarray]) -> int:
    """连续两张截图之间最大的单通道像素变化。0 表示画面静止，或者截图拿到的是冻结的画面。"""
    if len(images) < 2:
        return 0
    return max(int(np.abs(a.astype(np.int16) - b.astype(np.int16)).max()) for a, b in zip(images, images[1:]))


def difference(reference: np.ndarray, image: np.ndarray) -> str:
    """两张图的差异描述；尺寸不同时直接说明。"""
    if reference.shape != image.shape:
        return (
            f"尺寸不同（参考 {reference.shape[1]}x{reference.shape[0]}，"
            f"本图 {image.shape[1]}x{image.shape[0]}）"
        )
    changed = np.abs(reference.astype(np.int16) - image.astype(np.int16)).max(axis=2) > PIXEL_TOLERANCE
    count = int(changed.sum())
    if count == 0:
        return "逐像素一致"
    ys, xs = np.nonzero(changed)
    return (
        f"{count} 个像素不同（占 {count / changed.size * 100:.1f}%），"
        f"范围 x {xs.min()}–{xs.max()}，y {ys.min()}–{ys.max()}"
    )


def write_png(path: Path, image: np.ndarray) -> None:
    """用 imencode 写文件：cv2.imwrite 在非 ASCII 路径上会失败。"""
    ok, buffer = cv2.imencode(".png", image)
    if not ok:
        raise RuntimeError(f"PNG 编码失败: {path.name}")
    path.write_bytes(buffer.tobytes())


def print_environment(window) -> None:
    print(f"截图模板识别 {__version__} 的截图探针")
    print(f"  系统: {platform.system()} {platform.release()} build {platform.version()}，Python {platform.python_version()}")
    print(f"  组件: Pillow {PIL_VERSION}，OpenCV {cv2.__version__}，NumPy {np.__version__}")
    print(f"  DPI: 进程感知 {current_dpi_awareness()}，系统缩放 {system_dpi() / 96 * 100:.0f}%")
    left, top, right, bottom = desktop_rect()
    print(f"  桌面范围（所有显示器，物理像素）: ({left}, {top}) – ({right}, {bottom})")
    print("目标窗口:")
    print(describe(window))
    print(f"  进程: {process_name_of(window.pid)}")
    window_rect = capture_rect(window.hwnd, "window")
    client_rect = capture_rect(window.hwnd, "client")
    print(
        f"  外框矩形（屏幕坐标）: {window_rect}，"
        f"尺寸 {window_rect[2] - window_rect[0]}x{window_rect[3] - window_rect[1]}"
    )
    print(
        f"  客户区矩形（屏幕坐标）: {client_rect}，"
        f"尺寸 {client_rect[2] - client_rect[0]}x{client_rect[3] - client_rect[1]}"
    )
    for name, rect in (("外框", window_rect), ("客户区", client_rect)):
        if not rect_is_on_desktop(rect):
            print(
                f"  注意: {name}没有完整落在桌面范围内。Pillow 和屏幕区域后端会拒绝截图，"
                "这时只有 PrintWindow 能用。"
            )


def _timing(result: VariantResult) -> str:
    return f"{result.label}（{min(result.times_ms):.1f}–{max(result.times_ms):.1f} ms）"


def usable_client_results(results: list[VariantResult]) -> list[VariantResult]:
    """成功、且最后一张不是黑屏或空帧的客户区截图方式。"""
    return [result for result in results if result.ok and result.area == "client" and not is_blank(result.images[-1])]


def _differs_a_lot(reference: np.ndarray, image: np.ndarray, fraction: float = 0.10) -> bool:
    """两张尺寸相同的图是否有超过 fraction 的像素不同。"""
    if reference.shape != image.shape:
        return True
    changed = np.abs(reference.astype(np.int16) - image.astype(np.int16)).max(axis=2) > PIXEL_TOLERANCE
    return float(changed.mean()) > fraction


def conclude(results: list[VariantResult], reference: VariantResult | None) -> tuple[int, list[str]]:
    """根据各组合的结果给出结论和建议，返回 (退出码, 要打印的行)。"""
    lines: list[str] = ["", "== 结论"]
    client_ok = [result for result in results if result.ok and result.area == "client"]
    if not client_ok:
        lines.append("没有一种方式能截到客户区画面。先看上面每种的失败原因。")
        lines.append(
            "常见原因: 窗口已最小化；窗口有一部分在桌面范围之外（这时只有 PrintWindow 能用）；"
            "目标程序以更高权限运行。"
        )
        return 1, lines
    blanks = [result.label for result in client_ok if is_blank(result.images[-1])]
    if blanks:
        lines.append(f"返回疑似黑屏或空帧的方式: {'，'.join(blanks)}。这些方式的画面不可用。")
    usable = usable_client_results(results)
    if not usable:
        lines.append(
            "没有一种方式返回有效画面。请打开 --out 目录里的 PNG 确认，"
            "并检查目标程序的渲染方式（GPU 加速、独占全屏）。"
        )
        return 1, lines
    lines.append("可用的客户区截图方式: " + "，".join(_timing(result) for result in usable))

    if reference is not None:
        agreeing = [
            result for result in usable
            if result is not reference and difference(reference.images[-1], result.images[-1]) == "逐像素一致"
        ]
        disagreeing = [result for result in usable if result is not reference and result not in agreeing]
        same = ", ".join(result.label for result in agreeing)
        lines.append(f"与 {reference.label} 逐像素一致的方式: {same or '无'}")
        if disagreeing:
            lines.append(f"与 {reference.label} 画面不同的方式: {', '.join(result.label for result in disagreeing)}")
            lines.append(
                "画面不同不一定是错的，但请打开 --out 目录里的 PNG 逐个核对后再决定用哪个。"
            )
            occluded = [
                result.label for result in disagreeing
                if result.backend == "screen_region"
                and _differs_a_lot(reference.images[-1], result.images[-1])
            ]
            if occluded:
                lines.append(
                    f"{', '.join(occluded)} 与参考的大部分像素不同: 这通常是目标窗口此刻被别的窗口挡住了。"
                    "屏幕区域后端只能截到桌面上实际显示出来的内容；要验证它，请让目标窗口位于最前面再运行一次。"
                )
        else:
            lines.append("所有可用方式的画面一致：在后端之间切换不会改变画面内容和坐标约定。")

    default = next((result for result in usable if result.backend == "pillow_window"), None)
    if default is not None:
        lines.append("默认后端 pillow_window 可用。仍请打开 --out 目录里的 PNG，用眼睛确认画面内容正确。")
    else:
        failed = next((result for result in results if result.backend == "pillow_window"), None)
        reason = f"（{failed.error}）" if failed is not None and failed.error else ""
        best = usable[0]
        area_label = "客户区" if best.area == "client" else "整个窗口"
        lines.append(
            f"默认后端 pillow_window 不可用{reason}。"
            f"请在主界面的“截图后端”里改用 {best.backend}，区域选“{area_label}”。"
        )

    frozen = [
        result.label for result in usable
        if len(result.images) > 1 and max_change_between_frames(result.images) == 0
    ]
    if frozen:
        lines.append(
            f"连续多张截图完全不变的方式: {', '.join(frozen)}。"
            "目标画面如果在动，说明这些方式拿到的是冻结的画面，不要用。"
        )
    return 0, lines


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        window = find_target(args)
    except TargetLookupError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    if args.rounds < 1:
        print("错误: --rounds 必须至少为 1", file=sys.stderr)
        return 2
    print_environment(window)

    args.out.mkdir(parents=True, exist_ok=True)
    window_rect = capture_rect(window.hwnd, "window")
    client_rect = capture_rect(window.hwnd, "client")
    # 客户区左上角在整窗口截图里的位置，用来核对两种区域的坐标约定。
    offset_x = client_rect[0] - window_rect[0]
    offset_y = client_rect[1] - window_rect[1]

    print()
    print(f"每种方式连续截图 {args.rounds} 次:")
    results: list[VariantResult] = []
    reference: VariantResult | None = None
    for label, backend, area, full_content in VARIANTS:
        result = run_variant(window.hwnd, window.pid, label, backend, area, full_content, args.rounds)
        results.append(result)
        print(f"\n[{label}]")
        if not result.ok:
            print(f"  失败: {result.error}")
            continue
        low, high, mean = min(result.times_ms), max(result.times_ms), float(np.mean(result.times_ms))
        print(f"  成功 {len(result.images)} 次，耗时 {low:.1f}–{high:.1f} ms（平均 {mean:.1f} ms）")
        last = result.images[-1]
        print(f"  画面: {image_summary(last)}")
        print(f"  连续截图之间的最大像素变化: {max_change_between_frames(result.images)}")
        if reference is None and area == "client":
            reference = result  # 第一个成功的客户区截图作为参考
        if area == "client" and reference is not None:
            print(f"  与参考 {reference.label} 对比: {difference(reference.images[-1], last)}")
        elif area == "window" and reference is not None:
            height, width = last.shape[:2]
            ref_height, ref_width = reference.images[-1].shape[:2]
            inside = 0 <= offset_x and 0 <= offset_y and offset_x + ref_width <= width and offset_y + ref_height <= height
            if inside:
                crop = last[offset_y : offset_y + ref_height, offset_x : offset_x + ref_width]
                print(
                    f"  客户区在整窗口图中的位置: 左上角 ({offset_x}, {offset_y})；"
                    f"这一块与参考 {reference.label} 对比: {difference(reference.images[-1], crop)}"
                )
            else:
                print(f"  客户区偏移 ({offset_x}, {offset_y}) 超出整窗口截图 {width}x{height}，无法与参考对比")
        saved = args.out / f"{label.replace('/', '_')}.png"
        write_png(saved, last)
        print(f"  已保存: {saved}")

    code, lines = conclude(results, reference)
    print("\n".join(lines))
    print(f"\n截图已保存到 {args.out}（只保存在本机）。")
    return code


if __name__ == "__main__":
    sys.exit(main())
