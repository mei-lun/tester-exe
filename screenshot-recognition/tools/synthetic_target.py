"""合成目标窗口：没有游戏客户端时，用来验证截图和识别流程。

这是一个独立的 Tk 程序：固定客户区大小，显示 synthetic_scene.py 生成的画面
（带纹理的背景和几个会移动的“精灵”），所以实时窗口里的像素和离线生成的完全一致。

首帧绘制完成后向 stdout 打印一行，方便脚本定位::

    READY pid=<pid> hwnd=<hwnd> width=<w> height=<h>

用法示例（项目根目录下）::

    .venv\\Scripts\\python.exe tools\\synthetic_target.py --size 960x540 --interval 400
"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
import tkinter as tk
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageTk

sys.path.insert(0, str(Path(__file__).resolve().parent))

import synthetic_scene as ss  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from screenshot_recognition.dpi import enable_dpi_awareness  # noqa: E402


class SyntheticTarget:
    """固定客户区大小的目标窗口；每帧由合成场景生成器渲染。"""

    def __init__(
        self,
        root: tk.Tk,
        size: tuple[int, int],
        *,
        interval_ms: int = 400,
        static: bool = False,
        empty: bool = False,
        dark: bool = False,
    ) -> None:
        self.root = root
        self.width, self.height = size
        self.interval_ms = interval_ms
        self.static = static
        self.empty = empty
        self.dark = dark
        self.tick_count = 0
        self.geometry_fixes = 0

        root.title("合成目标窗口 - Synthetic Target")
        # 不用 resizable(False, False)：非缩放窗口被外部最小化再还原后，Tk 会把
        # 尺寸固定成最小化时的值。改为允许缩放，但在尺寸变化后恢复固定大小。
        root.bind("<Configure>", self._on_configure)
        self.canvas = tk.Canvas(root, width=self.width, height=self.height, highlightthickness=0)
        self.canvas.pack()
        self.background = np.zeros((self.height, self.width, 3), dtype=np.uint8) if dark else ss.make_background(self.width, self.height)
        self._photo: ImageTk.PhotoImage | None = None
        self._image_item = self.canvas.create_image(0, 0, anchor="nw")
        self.render(0)

    def frame(self, tick: int) -> np.ndarray:
        """当前 tick 对应的 BGR 画面。"""
        if self.dark:
            return self.background
        if self.empty:
            return self.background.copy()
        size = (self.width, self.height)
        image, _truths = ss.compose(size[0], size[1], ss.default_placements(tick, size), background=self.background)
        return image

    def render(self, tick: int) -> None:
        image = self.frame(tick)
        self._photo = ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)))
        self.canvas.itemconfigure(self._image_item, image=self._photo)

    def _on_configure(self, event) -> None:
        if event.widget is not self.root:
            return
        if (event.width, event.height) == (self.width, self.height):
            self.geometry_fixes = 0
            return
        if self.geometry_fixes < 10:  # 防止恢复失败时无限循环
            self.geometry_fixes += 1
            self.root.after(30, self._restore_geometry)

    def _restore_geometry(self) -> None:
        if self.root.state() == "normal":
            self.root.geometry(f"{self.width}x{self.height}")

    def tick(self) -> None:
        self.tick_count += 1
        if not self.static:
            self.render(self.tick_count)
        self.root.after(self.interval_ms, self.tick)


def parse_size(text: str) -> tuple[int, int]:
    width, height = text.lower().split("x")
    return int(width), int(height)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动一个合成目标窗口")
    parser.add_argument("--size", type=parse_size, default=ss.BASE_SIZE, help="客户区大小，如 960x540")
    parser.add_argument("--title", default="", help="追加到窗口标题的文字")
    parser.add_argument("--position", default="60+60", help="窗口位置，如 60+60")
    parser.add_argument("--interval", type=int, default=400, help="画面刷新间隔（毫秒）")
    parser.add_argument("--static", action="store_true", help="画面保持第一帧不动")
    parser.add_argument("--empty", action="store_true", help="只显示背景，没有精灵")
    parser.add_argument("--dark", action="store_true", help="纯黑画面（模拟黑屏）")
    parser.add_argument(
        "--lifetime", type=float, default=0,
        help="多少秒后自动退出，0 表示不退出。测试会设置它：测试进程被中断、来不及清理时，窗口不会一直留在桌面上",
    )
    parser.add_argument("--topmost", action="store_true", help="窗口置顶（只有验证遮挡时才需要）")
    parser.add_argument(
        "--activate", action="store_true",
        help="显示后保持键盘焦点。默认在显示后立刻把焦点还给之前的前台窗口，不干扰正在使用这台电脑的人",
    )
    args = parser.parse_args(argv)

    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    previous_foreground = user32.GetForegroundWindow()

    enable_dpi_awareness()  # 让客户区尺寸是物理像素
    root = tk.Tk()
    root.geometry(f"{args.size[0]}x{args.size[1]}+{args.position}")
    if args.topmost:
        root.attributes("-topmost", True)
    target = SyntheticTarget(
        root, args.size, interval_ms=args.interval, static=args.static, empty=args.empty, dark=args.dark
    )
    if args.title:
        root.title(root.title() + " - " + args.title)
    if args.lifetime > 0:
        root.after(int(args.lifetime * 1000), root.destroy)
    root.update()

    # winfo_id 返回的是 Tk 内部子窗口，顶层 HWND 是它的父窗口。
    hwnd = user32.GetParent(root.winfo_id())
    if previous_foreground and previous_foreground != hwnd and not args.activate:
        # 新窗口出现时系统可能把键盘焦点交给它；马上还给之前的前台窗口。
        # 本进程此刻就是前台进程，所以有权限把前台让出去。
        user32.SetForegroundWindow(previous_foreground)
    print(
        f"READY pid={os.getpid()} hwnd={hwnd} "
        f"width={root.winfo_width()} height={root.winfo_height()}",
        flush=True,
    )
    root.after(args.interval, target.tick)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
