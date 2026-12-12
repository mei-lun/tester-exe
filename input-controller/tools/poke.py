"""手动试探：对屏幕上指定的位置发一次移动、点击、文字或按键，用来确认目标程序接受注入的输入。

这不是自动化测试：屏幕坐标由你给出，点到哪里由你负责。脚本先倒计时，留出把目标窗口切到前台的时间；
倒计时期间按 Ctrl+C 取消，不会发出任何输入。输入只会进入倒计时结束时在前台的那个窗口。

用法（在 input-controller 目录下）：
    .venv\\Scripts\\python.exe tools\\poke.py --move 960 540                  只把光标移过去
    .venv\\Scripts\\python.exe tools\\poke.py --click 960 540 --text hello    移动、单击，然后输入文字
    .venv\\Scripts\\python.exe tools\\poke.py --key enter                     敲一个键
    .venv\\Scripts\\python.exe tools\\poke.py --key s --modifier ctrl         组合键
    .venv\\Scripts\\python.exe tools\\poke.py --click 960 540 --dry-run       只打印要做的操作

动作按 移动 → 点击 → 文字 → 按键 的顺序各执行一次。前台窗口以管理员运行时，这个脚本也要用管理员身份运行。
退出码：0 全部完成；1 已取消或有动作没有完成；2 参数错误。
"""
from __future__ import annotations

import argparse
import dataclasses
import sys
import time
from pathlib import Path
from typing import Callable

COMPONENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COMPONENT / "src"))

from input_controller import ControllerConfig, InputController, SyncInputController  # noqa: E402
from input_controller.config import CoordinateConfig  # noqa: E402
from input_controller.exceptions import ActionError, InputControllerError  # noqa: E402

Step = tuple[str, Callable[[SyncInputController], object]]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="对屏幕上指定的位置发一次输入，确认目标程序接受注入的输入。")
    parser.add_argument("--move", nargs=2, type=int, metavar=("X", "Y"), help="把光标移到这个屏幕坐标（物理像素）")
    parser.add_argument("--click", nargs="*", type=int, metavar="N", help="单击左键；写成 --click X Y 时先移到那里")
    parser.add_argument("--text", metavar="TEXT", help="输入一段文字（可打印 ASCII）")
    parser.add_argument("--key", metavar="KEY", help="敲一个键，例如 enter、esc、f5、a")
    parser.add_argument("--modifier", action="append", default=[], metavar="KEY",
                        help="--key 的修饰键，可以重复：ctrl、shift、alt")
    parser.add_argument("--wait", type=float, default=5.0, metavar="SECONDS",
                        help="倒计时秒数，留出把目标窗口切到前台的时间（默认 5）")
    parser.add_argument("--dry-run", action="store_true", help="只打印要做的操作，不启动 bridge、不发输入")
    args = parser.parse_args(argv)
    if not (args.move or args.click is not None or args.text is not None or args.key is not None):
        parser.error("至少要给出 --move、--click、--text、--key 中的一项")
    if args.click is not None and len(args.click) not in (0, 2):
        parser.error("--click 后面要么不带坐标，要么同时给出 X 和 Y")
    if args.modifier and args.key is None:
        parser.error("--modifier 只能和 --key 一起用")
    if args.wait < 0:
        parser.error("--wait 不能是负数")
    return args


def plan(args: argparse.Namespace) -> list[Step]:
    """把命令行参数变成要执行的动作列表：每项是 (说明, 执行函数)。"""
    steps: list[Step] = []
    if args.move:
        x, y = args.move
        steps.append((f"移动光标到 ({x}, {y})", lambda sync: sync.move_to(x, y)))
    if args.click is not None:
        if args.click:
            x, y = args.click
            steps.append((f"单击 ({x}, {y})", lambda sync: sync.click("left", x, y)))
        else:
            steps.append(("在当前位置单击", lambda sync: sync.click("left")))
    if args.text is not None:
        steps.append((f"输入文字 {args.text!r}", lambda sync: sync.type_text(args.text)))
    if args.key is not None:
        modifiers = tuple(args.modifier)
        label = "+".join([*modifiers, args.key])
        steps.append((f"按键 {label}", lambda sync: sync.key_tap(args.key, modifiers)))
    return steps


def count_down(seconds: float) -> bool:
    """倒计时；被 Ctrl+C 打断时返回 false。"""
    deadline = time.monotonic() + seconds
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            print(f"  {int(remaining) + 1} …", flush=True)
            time.sleep(min(1.0, remaining))
    except KeyboardInterrupt:
        return False


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # 固定 UTF-8 输出：被其他程序读取时不依赖系统代码页
        stream.reconfigure(encoding="utf-8")

    args = parse_args()
    steps = plan(args)
    print("要做的操作：")
    for label, _ in steps:
        print(f"  {label}")
    if args.dry_run:
        print("试运行：没有启动 bridge，也没有发出任何输入。")
        return 0
    print(f"{args.wait:g} 秒后执行，现在把目标窗口切到前台。按 Ctrl+C 可以取消。")
    if not count_down(args.wait):
        print("已取消，没有发出任何输入。")
        return 1

    config = dataclasses.replace(ControllerConfig(), coordinate=CoordinateConfig(mode="desktop"))
    controller = InputController(config)
    try:
        controller.start()
        controller.arm()
        sync = SyncInputController(controller, timeout=30)
        for label, run in steps:
            run(sync)  # 没有完成时会抛异常
            print(f"[完成] {label}")
        return 0
    except ActionError as error:
        print(f"[未完成] {error}")
        print("输入被系统拒绝的常见原因：前台窗口的权限高于本脚本，需要用管理员身份重试。")
        return 1
    except InputControllerError as error:
        print(f"没有发出输入：{error}")
        return 1
    except KeyboardInterrupt:
        print("已中断。")
        return 1
    finally:
        controller.close()


if __name__ == "__main__":
    sys.exit(main())
