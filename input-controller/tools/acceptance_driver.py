"""真实输入的验收：Python 经 bridge 让输入后端完成移动、单击和按键。

⚠️ 这个脚本会真的移动鼠标、点击和打字，只能在没有人正在使用桌面的会话里运行。

它自己创建一个小窗口作为输入目标，依次检查：绝对移动能到达目标、单击只产生一次按下、文本输入、
按键与组合键、长按到期自动释放、结束时没有遗留的按下状态。前两项之一失败就立即停止并释放。

默认的 SendInput 后端不需要驱动。`--backend hiddriver` 改用 HIDDriver 的虚拟设备，那台机器上必须先装好它的驱动；
驱动不可用时脚本直接以退出码 2 结束，不创建窗口。

用法：python tools/acceptance_driver.py [--backend sendinput|hiddriver]
退出码：0 全部通过；1 有检查失败；2 驱动不可用。
"""
from __future__ import annotations

import argparse
import ctypes
import dataclasses
import sys
import time
import tkinter
from ctypes import wintypes
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[1]
BRIDGE_EXE = COMPONENT / "bin" / "HIDDriverBridge.exe"
sys.path.insert(0, str(COMPONENT / "src"))

from input_controller import ControllerConfig, InputController, SyncInputController  # noqa: E402
from input_controller.config import CoordinateConfig  # noqa: E402
from input_controller.exceptions import DriverStateUnknown, DriverUnavailable  # noqa: E402

# HIDDriver 后端的 moveCursor 在进入目标 3 像素范围内停止；SendInput 后端是精确到位的。
MOVE_TOLERANCE = 3
# 验证看门狗用的最长保持时间；bridge 到期后自动释放。
HOLD_MS = 600
TYPED = "HIDDriver 123!"
user32 = ctypes.windll.user32


class Checks:
    def __init__(self) -> None:
        self.failed = False
        self.count = 0

    def record(self, name: str, ok: bool, detail: str = "") -> bool:
        self.count += 1
        self.failed = self.failed or not ok
        print(f"[{'通过' if ok else '失败'}] {name}" + (f"：{detail}" if detail else ""))
        return ok


def enable_physical_pixels() -> None:
    """让本进程的窗口坐标是物理像素，与 bridge（Per-Monitor V2 感知）处在同一个坐标空间。

    这里用 ctypes 只是为了声明 DPI 感知，不发送任何输入；必须在创建任何窗口之前调用。
    """
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) != 0:
            ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def use_us_keyboard_layout() -> bool:
    """让脚本自己的线程使用美式键盘布局，在测试窗口创建并获得焦点之后调用，并回读确认是否生效。

    type_text 按美式布局映射按键。系统启用中文输入法并处于中文模式时，字母会被输入法收进拼音组词框，
    测试窗口收不到——和手敲键盘时一样。键盘布局是按线程生效的，这里只影响脚本自己创建的窗口，
    不改系统的输入法设置。窗口还不存在时切换不会保留到窗口创建之后，所以必须在建好窗口后调用。
    """
    try:
        user32.LoadKeyboardLayoutW.restype = ctypes.c_void_p
        user32.LoadKeyboardLayoutW.argtypes = [wintypes.LPCWSTR, wintypes.UINT]
        user32.ActivateKeyboardLayout.restype = ctypes.c_void_p
        user32.ActivateKeyboardLayout.argtypes = [ctypes.c_void_p, wintypes.UINT]
        user32.GetKeyboardLayout.restype = ctypes.c_void_p
        user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
        layout = user32.LoadKeyboardLayoutW("00000409", 0)
        if not layout:
            return False
        user32.ActivateKeyboardLayout(layout, 0)
        # 句柄的低 16 位是语言标识符：0x0409 是 en-US，0x0804 是 zh-CN。
        return (user32.GetKeyboardLayout(0) & 0xFFFF) == 0x0409
    except (AttributeError, OSError):
        return False


def cursor_position() -> tuple[int, int]:
    point = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def make_window() -> tuple[tkinter.Tk, tkinter.Entry, list[int]]:
    root = tkinter.Tk()
    root.title("HIDDriver acceptance target")
    root.geometry("640x240+80+80")
    # 测试机上没有人在操作：置顶只为了保证输入一定落在自己的窗口里。
    root.attributes("-topmost", True)
    tkinter.Label(root, text="这是输入控制的验收目标，窗口会自动关闭。", font=("Microsoft YaHei UI", 12)).place(
        relx=0.5, rely=0.25, anchor="center"
    )
    entry = tkinter.Entry(root, font=("Consolas", 16))
    entry.place(relx=0.5, rely=0.6, anchor="center", width=440)
    clicks: list[int] = []
    entry.bind("<Button-1>", lambda _event: clicks.append(1), add="+")
    root.lift()
    root.focus_force()
    entry.focus_set()
    root.update()
    if not use_us_keyboard_layout():
        print("警告：无法切换到美式键盘布局，文本输入的检查可能受系统输入法影响。")
    root.update()
    return root, entry, clicks


def run(controller: InputController, sync: SyncInputController) -> int:
    checks = Checks()
    root, entry, clicks = make_window()
    try:
        # 1. 坐标语义：把光标移到窗口里的几个已知点，bridge 报告的光标位置应与目标吻合。
        left, top = root.winfo_rootx(), root.winfo_rooty()
        width, height = root.winfo_width(), root.winfo_height()
        targets = [(left + 30, top + 30), (left + width - 30, top + 30),
                   (left + 30, top + height - 30), (left + width // 2, top + height - 30)]
        worst = 0
        for target_x, target_y in targets:
            reached = sync.move_to(target_x, target_y).data
            worst = max(worst, abs(reached.get("x", -10**6) - target_x), abs(reached.get("y", -10**6) - target_y))
        if not checks.record("绝对移动到达目标", worst <= MOVE_TOLERANCE,
                             f"{len(targets)} 个已知点，最大偏差 {worst} 像素（容差 {MOVE_TOLERANCE}）"):
            return 1

        # 2. 单击输入框一次：窗口只应收到一次按下。
        center_x = entry.winfo_rootx() + entry.winfo_width() // 2
        center_y = entry.winfo_rooty() + entry.winfo_height() // 2
        before = len(clicks)
        sync.click("left", center_x, center_y)
        root.update()
        received = len(clicks) - before
        if not checks.record("单击只产生一次按下", received == 1, f"输入框收到 {received} 次按下"):
            return 1

        # 3. 文本输入。
        sync.type_text(TYPED)
        root.update()
        checks.record("文本输入", entry.get() == TYPED, f"输入框内容是 {entry.get()!r}，期望 {TYPED!r}")

        # 4. 按键与组合键：删掉最后一个字符、回到行首、用 Shift 打出大写字母。
        sync.key_tap("BACKSPACE")
        sync.key_tap("HOME")
        sync.key_tap("a", ["shift"])
        root.update()
        expected = "A" + TYPED[:-1]
        checks.record("按键与组合键", entry.get() == expected, f"输入框内容是 {entry.get()!r}，期望 {expected!r}")

        # 5. 长按到期：bridge 的看门狗应在 max_key_hold_ms 之后自动释放。
        sync.button_down("left")
        time.sleep(HOLD_MS / 1000 + 0.5)
        status = controller.refresh_status()
        checks.record("长按到期自动释放", status.held_buttons == (), f"仍被按住的鼠标键：{status.held_buttons or '无'}")

        # 6. 收尾：disarm 之后不应有任何按下的键或按钮。
        sync.disarm()
        status = controller.status()
        clean = status.held_keys == () and status.held_buttons == () and status.release_confirmed
        checks.record("结束时没有遗留的按下状态", clean,
                      f"按住的键 {status.held_keys or '无'}，按住的鼠标键 {status.held_buttons or '无'}，"
                      f"释放已确认={status.release_confirmed}")
    finally:
        root.destroy()
    print(f"\n验收结果：{checks.count - int(checks.failed)} 项检查记录，{'有失败项' if checks.failed else '全部通过'}。")
    return 1 if checks.failed else 0


for _stream in (sys.stdout, sys.stderr):  # 固定 UTF-8 输出：被其他程序读取时不依赖系统代码页
    _stream.reconfigure(encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="驱动真实输入，验证输入后端的移动、单击和按键。")
    parser.add_argument("--backend", choices=("sendinput", "hiddriver"), default="sendinput",
                        help="sendinput（默认，不需要驱动）或 hiddriver（需要 HIDDriver 驱动）")
    return parser.parse_args()


def main() -> int:
    if sys.platform != "win32":
        print("验收脚本只支持 Windows。")
        return 1
    args = parse_args()
    print("这个脚本会真的移动鼠标、点击和打字，请确认当前会话没有人正在使用桌面。")
    enable_physical_pixels()
    config = dataclasses.replace(
        ControllerConfig(),
        coordinate=CoordinateConfig(mode="desktop"),
        input=dataclasses.replace(ControllerConfig().input, max_key_hold_ms=HOLD_MS, min_action_interval_ms=0),
    )
    executable = None
    if args.backend == "hiddriver":
        executable = [str(BRIDGE_EXE), "--backend", "hiddriver"]
    controller = InputController(config, executable=executable)
    cursor_before = cursor_position()
    outcome = 1
    close_problem = ""
    try:
        controller.start()
    except Exception as error:
        print(f"无法启动 bridge：{error}")
        return 1
    try:
        try:
            controller.arm()
        except DriverUnavailable as error:
            print(f"输入后端不可用，验收没有开始，也没有发出任何输入：{error}")
            print("HIDDriver 后端需要先按 docs/driver-deployment.md 安装驱动，python tools/driver_preflight.py 可以查看还差什么；"
                  "默认的 SendInput 后端不需要驱动。")
            outcome = 2
        else:
            print("输入后端已连接。3 秒后开始移动鼠标……")
            time.sleep(3)
            outcome = run(controller, SyncInputController(controller, timeout=60))
    finally:
        try:
            controller.close()
        except DriverStateUnknown as error:
            close_problem = str(error)
        # 把光标放回原处：共享的桌面上不留痕迹。
        user32.SetCursorPos(cursor_before[0], cursor_before[1])
    if close_problem:
        print(f"关闭时无法确认释放：{close_problem}")
        return 1
    print("bridge 已关闭。")
    return outcome


if __name__ == "__main__":
    sys.exit(main())
