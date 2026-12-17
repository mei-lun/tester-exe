"""命令行工具共用：根据命令行参数找到要探测的目标窗口。

和主程序一样，这里不会替用户在多个候选里挑窗口：候选不唯一时列出全部候选并要求用 --hwnd 明确指定。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from screenshot_recognition.dpi import enable_dpi_awareness  # noqa: E402
from screenshot_recognition.process_picker import (  # noqa: E402
    WindowInfo,
    filter_windows_by_title,
    find_pids_by_name,
    get_process_name,
    list_windows_for_pid,
    process_exists,
)


class TargetLookupError(Exception):
    """没有找到唯一的候选窗口，或参数有问题。"""


def add_target_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("目标窗口")
    group.add_argument("--pid", type=int, help="目标进程 PID")
    group.add_argument("--name", help="目标进程的可执行文件名，如 Game.exe 或 python")
    group.add_argument("--title", default="", help="只保留标题包含该文字的窗口（不区分大小写）")
    group.add_argument("--hwnd", type=int, help="直接指定顶层窗口句柄；候选不唯一时用它在列表里选定")
    parser.add_argument("--rounds", type=int, default=5, help="每个后端连续截图的次数（默认 5）")


def describe(window: WindowInfo) -> str:
    return (
        f"  hwnd={window.hwnd:<12} pid={window.pid:<8} {window.class_name:<24} "
        f"{window.width}x{window.height}  {window.display_title}"
    )


def _dedupe(windows: list[WindowInfo]) -> list[WindowInfo]:
    seen: set[int] = set()
    unique: list[WindowInfo] = []
    for window in windows:
        if window.hwnd not in seen:
            seen.add(window.hwnd)
            unique.append(window)
    return unique


def find_target(args) -> WindowInfo:
    """返回唯一的目标窗口；找不到或不唯一时抛 TargetLookupError，消息里说明下一步怎么做。"""
    enable_dpi_awareness()
    if args.hwnd is None and args.pid is None and not args.name:
        raise TargetLookupError("请用 --pid、--name 或 --hwnd 指定目标窗口。")

    windows: list[WindowInfo] = []
    notes: list[str] = []
    if args.name:
        pids = find_pids_by_name(args.name)
        if not pids:
            raise TargetLookupError(f"没有名为“{args.name}”的进程。")
        for pid in pids:
            windows.extend(list_windows_for_pid(pid))
        if len(pids) > 1:
            notes.append(f"“{args.name}”有 {len(pids)} 个实例（PID: {', '.join(map(str, pids))}），同名进程的窗口都列在下面，请按 PID 区分。")
    if args.pid is not None:
        if not process_exists(args.pid):
            raise TargetLookupError(f"PID {args.pid} 的进程不存在。")
        windows.extend(list_windows_for_pid(args.pid))
        windows = _dedupe(windows)
    windows = filter_windows_by_title(windows, args.title)

    listing = "\n".join(describe(window) for window in windows)
    if args.hwnd is not None:
        chosen = next((window for window in windows if window.hwnd == args.hwnd), None)
        if chosen is None:
            # 句柄不在候选里：可能是别的进程的窗口，也可能是输入法之类的辅助窗口。
            raise TargetLookupError(
                f"句柄 {args.hwnd} 不在给定条件的候选窗口里（候选 {len(windows)} 个）。"
                "请从下面的列表里选择；输入法、提示等辅助窗口不能作为目标。"
                + ("\n" + listing if windows else "")
            )
        return chosen
    if not windows:
        raise TargetLookupError(
            "没有找到符合条件的顶层窗口。"
            + (" ".join(notes) if notes else "")
            + " 请确认目标程序已经打开了一个可见窗口，并核对 --pid / --name / --title。"
        )
    if len(windows) > 1:
        raise TargetLookupError(
            f"找到 {len(windows)} 个候选窗口，不会自动选择。请加 --hwnd <句柄> 明确指定其中一个："
            + ("\n" + "\n".join(notes) if notes else "")
            + "\n"
            + listing
        )
    return windows[0]


def process_name_of(pid: int) -> str:
    return get_process_name(pid) or "?"
