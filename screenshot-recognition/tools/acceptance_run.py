"""端到端验收：驱动真实的主界面，对真实的合成目标窗口把规格第 11 节的 12 条验收条件各走一遍，
再验证增补的第 13 条：在目标上点一下就选中整个对象，保存的模板只含对象像素。

脚本会在桌面上显示主界面和合成目标窗口（不置顶、不抢键盘焦点），前后大约半分钟；
这段时间里请不要最小化或移动这两个窗口，否则对应的检查会失败。每条检查都记录实测数值，
截图、评估报告和汇总写入 --out 目录，可以直接作为验收证据。

    .venv\\Scripts\\python.exe tools\\acceptance_run.py --out docs\\acceptance
    .venv\\Scripts\\python.exe tools\\acceptance_run.py --skip-offline     # 只验证界面与实时管线，不做离线评估

它验证的是“程序按规格工作”，不是“在你的真实游戏上识别得准不准”。后者需要用真实客户端运行
tools\\capture_probe.py 确认可用的截图后端，并用自己的截图建立验证集后运行 tools\\evaluate.py。

脚本和主界面在同一台机器、同一个进程里运行，会直接调用 AppWindow 的内部方法来操作控件
（比如模拟拖框、选中列表的一行）；这些操作和用户在界面上的操作走的是同一段代码。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import platform
import shutil
import subprocess
import sys
import time
import tkinter as tk
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import win32con
import win32gui
import win32process

_HERE = Path(__file__).resolve().parent
ROOT = _HERE.parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(ROOT / "src"))

import synthetic_scene as ss  # noqa: E402
from cli_format import print_table  # noqa: E402

from screenshot_recognition import __version__  # noqa: E402
from screenshot_recognition import app as app_module  # noqa: E402
from screenshot_recognition.app import AppWindow  # noqa: E402
from screenshot_recognition.capture_scheduler import is_blank  # noqa: E402
from screenshot_recognition.config import load_config, parse_config, save_config  # noqa: E402
from screenshot_recognition.dpi import current_dpi_awareness, enable_dpi_awareness, system_dpi  # noqa: E402
from screenshot_recognition.logging_setup import setup_logging  # noqa: E402
from screenshot_recognition.matcher import Matcher  # noqa: E402
from screenshot_recognition.models import Detection, RecognitionResult  # noqa: E402
from screenshot_recognition.process_picker import WindowLostError, window_target  # noqa: E402
from screenshot_recognition.service import State  # noqa: E402
from screenshot_recognition.window_capture import CaptureError, capture, capture_rect  # noqa: E402

TARGET_TOOL = _HERE / "synthetic_target.py"
TARGET_SIZE = (960, 540)  # 合成目标的客户区尺寸
TARGET_WINDOW = (976, 579)  # 合成目标的外框尺寸（100% 缩放、Win11 默认标题栏下实测）
CATEGORY_NAMES = {
    "enemy": "敌人", "hero": "英雄", "item": "道具",
    "portal": "传送门", "cancel_button": "取消按钮", "confirm_button": "确认按钮",
}
RESULT_KEYS = ("frame_sequence", "captured_at_monotonic", "processed_at_monotonic", "image_size", "processing_ms", "detections")
DETECTION_KEYS = ("category_id", "category_name", "score", "bbox", "center", "template_id")
METRIC_KEYS = ("识别耗时", "采集耗时", "实测间隔", "结果帧年龄", "丢弃帧", "帧序号")
SW_MINIMIZE, SW_SHOWNOACTIVATE = 6, 4
MAIN_SIZE = (1100, 900)    # 验收时主界面的客户区尺寸
MAIN_POSITION = (0, 10)    # 主界面放在左上角，和右下角的目标窗口只重叠一角
CORNER_INSET = 8           # Windows 11 把窗口四角画成圆角：屏幕截图最外圈这些像素与窗口自身表面不同
CORNER_PIXEL_LIMIT = 200
user32 = ctypes.windll.user32


@dataclass
class Check:
    criterion: int
    name: str
    passed: bool
    detail: str


@dataclass
class Target:
    process: subprocess.Popen
    pid: int
    hwnd: int


class Evidence:
    """收集每条检查的结果、实测数值和截图，最后写成 evidence.json。"""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.checks: list[Check] = []
        self.facts: dict = {}
        self.notes: list[str] = []
        self.screenshots: list[str] = []

    def check(self, criterion: int, name: str, passed: bool, detail: str = "") -> bool:
        self.checks.append(Check(criterion, name, bool(passed), detail))
        mark = "通过" if passed else "未通过"
        suffix = f"\n        {detail}" if detail and not passed else ""
        print(f"  [{mark}] {criterion}. {name}{suffix}")
        return bool(passed)

    def fact(self, name: str, value) -> None:
        self.facts[name] = value

    def note(self, text: str) -> None:
        self.notes.append(text)
        print(f"  （备注）{text}")

    def screenshot(self, window, name: str) -> None:
        """用 PrintWindow 截下整个窗口（含标题栏），不受其他窗口遮挡的影响。"""
        window.update()
        hwnd = user32.GetParent(window.winfo_id())
        image = capture(hwnd, "print_window", "window")
        ok, buffer = cv2.imencode(".png", image)
        if ok:
            (self.out / f"{name}.png").write_bytes(buffer.tobytes())
            self.screenshots.append(f"{name}.png")

    def save_image(self, name: str, image: np.ndarray) -> None:
        """保存一幅画面证据。合成场景的噪声很大，PNG 会有 1 MB 左右，所以用 JPEG。"""
        ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if ok:
            (self.out / f"{name}.jpg").write_bytes(buffer.tobytes())

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)

    def summary(self) -> bool:
        criteria = sorted({check.criterion for check in self.checks})
        rows = []
        for criterion in criteria:
            mine = [check for check in self.checks if check.criterion == criterion]
            failed = [check for check in mine if not check.passed]
            result = "通过" if not failed else "未通过: " + "；".join(check.name for check in failed)
            rows.append([str(criterion), f"{len(mine) - len(failed)}/{len(mine)}", result])
        print_table(f"== 验收汇总（{len(self.checks)} 项检查，覆盖 {len(criteria)} 条标准）", ["标准", "通过/检查数", "结果"], rows, left_columns=(0, 1, 2))
        return self.passed

    def save(self) -> None:
        data = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "program_version": __version__,
            "environment": {
                "system": f"{platform.system()} {platform.release()} build {platform.version()}",
                "python": platform.python_version(),
                "opencv": cv2.__version__,
                "dpi_awareness": current_dpi_awareness(),
                "system_scaling_percent": round(system_dpi() / 96 * 100),
            },
            "passed": self.passed,
            "checks": [asdict(check) for check in self.checks],
            "facts": self.facts,
            "notes": self.notes,
            "screenshots": self.screenshots,
        }
        write_json(self.out / "evidence.json", data)


class Targets:
    """管理本脚本启动的合成目标窗口，退出时保证全部结束。"""

    def __init__(self) -> None:
        width, height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        if width < 1900 or height < 1000:
            raise SystemExit(f"验收需要一个至少 1920x1080 的桌面（当前 {width}x{height}），否则主界面和目标窗口放不下。")
        # 目标窗口放在右下角，与主界面只重叠一小部分，并且盖在主界面之上。
        self.position = (width - TARGET_WINDOW[0] - 4, height - TARGET_WINDOW[1] - 110)
        self.processes: list[subprocess.Popen] = []

    def launch(self, *extra: str, position: tuple[int, int] | None = None) -> Target:
        x, y = self.position if position is None else position
        process = subprocess.Popen(
            [sys.executable, str(TARGET_TOOL), "--lifetime", "300", "--position", f"{x}+{y}", *extra],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        self.processes.append(process)
        line = process.stdout.readline()
        if not line.startswith("READY"):
            raise RuntimeError(f"合成目标窗口没有启动: {line}")
        info = dict(item.split("=") for item in line.split()[1:])
        time.sleep(0.6)  # 等第一帧画完
        return Target(process, int(info["pid"]), int(info["hwnd"]))

    def stop(self, target: Target) -> None:
        if target.process.poll() is None:
            target.process.terminate()
        target.process.wait(timeout=5)

    def stop_all(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
        for process in self.processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


class Driver:
    """在屏幕上显示真实的主界面，并把 Tk 事件处理完。对话框被替换成记录，不会阻塞脚本。"""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.config_path = work / "config.json"
        save_config(parse_config({"storage": {"root": str(work / "data")}}), self.config_path)
        self.dialogs: list[tuple[str, str]] = []

        def record(title: str, body: str = "", *_rest, **_options) -> None:
            self.dialogs.append((str(title), str(body)))

        app_module.messagebox.showwarning = record
        app_module.messagebox.showerror = record
        app_module.messagebox.showinfo = record
        self._open()

    def _open(self) -> None:
        self.root = tk.Tk()
        self.app = AppWindow(self.root, load_config(self.config_path), self.config_path)
        self.root.geometry(f"{MAIN_SIZE[0]}x{MAIN_SIZE[1]}+{MAIN_POSITION[0]}+{MAIN_POSITION[1]}")

    def pump(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.root.update()
            time.sleep(0.01)

    def pump_until(self, predicate, timeout: float = 5.0, message: str = "界面在超时内没有到达预期状态") -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.root.update()
            if predicate():
                return True
            time.sleep(0.01)
        print(f"  （等待超时）{message}")
        return False

    def restart(self) -> None:
        """关闭主界面再重新打开：模拟退出程序后再次启动。"""
        self.app.on_close()
        self._open()

    def close(self) -> None:
        try:
            self.app.on_close()
        except tk.TclError:
            pass  # 窗口已经关了


def banner(app: AppWindow) -> str:
    return str(app.banner.cget("text"))


def metric(app: AppWindow, key: str) -> str:
    return str(app.metrics[key].cget("text"))


def select_window(driver: Driver, target: Target) -> None:
    """像用户一样：在查找框里输入 PID、点“查找窗口”、在列表里选中那一行。"""
    app = driver.app
    app.search_entry.delete(0, "end")
    app.search_entry.insert(0, str(target.pid))
    app.search_windows()
    driver.pump(0.2)
    app.windows_tree.selection_set(str(target.hwnd))
    driver.pump(0.2)


def set_interval(driver: Driver, value: int) -> None:
    app = driver.app
    app.interval_entry.delete(0, "end")
    app.interval_entry.insert(0, str(value))
    app.apply_interval()
    driver.pump(0.2)


def enemy_count(result: RecognitionResult) -> int:
    return sum(1 for detection in result.detections if detection.category_id == "enemy")


def sorted_boxes(detections: list[Detection]) -> list[tuple[str, tuple[int, int, int, int]]]:
    return sorted((detection.category_id, detection.bbox) for detection in detections)


class SlowMatcher:
    """给识别人为加上延迟，用来制造“采集快于识别”的局面。"""

    def __init__(self, inner, delay: float) -> None:
        self.inner = inner
        self.delay = delay

    def detect(self, frame):
        time.sleep(self.delay)
        return self.inner.detect(frame)


def drag(ann, x: int, y: int, width: int, height: int) -> None:
    """按原图坐标在标注窗口里拖出一个框。"""
    start = ann.canvas.layout.image_to_canvas(x, y)
    end = ann.canvas.layout.image_to_canvas(x + width, y + height)
    ann._on_press(*start)
    ann._on_drag(*end)
    ann._on_release(*end)


def click(ann, x: int, y: int) -> None:
    """按原图坐标在标注窗口里点一下。"""
    point = ann.canvas.layout.image_to_canvas(x, y)
    ann._on_press(*point)
    ann._on_release(*point)


def selection_signature(ann) -> tuple | None:
    """选区的“指纹”：外接框和对象像素数。缩放只影响显示，同一个目标在不同缩放下点选的指纹应当相同。"""
    if ann.selection is None:
        return None
    mask = ann.current_mask()
    return ann.bbox, None if mask is None else int(mask.sum())


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def corner_difference(screen: np.ndarray, window: np.ndarray) -> int | None:
    """屏幕区域截图与窗口自身绘图表面相比，有多少像素不同；内部区域有差异（或尺寸不同）时返回 None。

    Windows 11 把窗口的四角画成圆角，屏幕截图在圆角处读到的是窗口后面的像素，所以最外圈 8 像素不计，
    判据与 tests/test_window_capture_win32.py 里的一致。
    """
    if screen.shape != window.shape:
        return None
    diff = np.abs(screen.astype(int) - window.astype(int)).max(axis=2)
    if diff[CORNER_INSET:-CORNER_INSET, CORNER_INSET:-CORNER_INSET].max() != 0:
        return None
    return int(np.count_nonzero(diff))


@contextmanager
def main_window_parked(driver: Driver, target_hwnd: int):
    """一段时间内把主界面移到不和目标窗口重叠的位置，结束后移回原位。

    主界面在左上角、目标窗口在右下角，两者有一角重叠；标注窗口关闭后，主界面还会排在目标窗口上面。
    这里不去调整上下顺序：后台进程调用 SetWindowPos 把目标窗口提到最前会返回成功，但实际不生效。
    所以截图期间直接把主界面往左移（左边一部分移出屏幕），并和目标窗口留出一段距离，避开它的投影。
    移动用的是 Win32 而不是 Tk 的 geometry：geometry 里负的横坐标表示“离屏幕右边缘多远”，不是移到屏幕左边之外。
    """
    main = win32gui.GetParent(driver.root.winfo_id())  # 窗口显示后 winfo_id() 是客户区子窗口，它的父窗口才是顶层窗口
    left, top, right, _bottom = win32gui.GetWindowRect(main)
    x = min(left, capture_rect(target_hwnd, "window")[0] - 64 - (right - left))
    move_only = win32con.SWP_NOSIZE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
    win32gui.SetWindowPos(main, 0, x, top, 0, 0, move_only)
    driver.pump(0.4)
    try:
        yield
    finally:
        win32gui.SetWindowPos(main, 0, left, top, 0, 0, move_only)
        driver.pump(0.3)


def covering_windows(hwnd: int) -> list[str]:
    """在窗口的客户区上均匀取样，列出盖在它上面的其他顶层窗口（类名和进程号）。

    返回空列表表示取样点上这个窗口都直接露在桌面最前面。
    """
    left, top, right, bottom = capture_rect(hwnd, "client")
    names: list[str] = []
    for row in range(1, 12):
        for column in range(1, 16):
            x = left + (right - left) * column // 16
            y = top + (bottom - top) * row // 12
            point = win32gui.WindowFromPoint((x, y))
            root = win32gui.GetAncestor(point, win32con.GA_ROOT) if point else 0
            if root != hwnd:
                if root:
                    name = f"{win32gui.GetClassName(root)}（进程 {win32process.GetWindowThreadProcessId(root)[1]}）"
                else:
                    name = "桌面"
                if name not in names:
                    names.append(name)
    return names


# ---------- 各条验收标准 ----------


def criterion_1_select_and_preview(driver: Driver, targets: Targets, evidence: Evidence) -> Target:
    print("\n标准 1：按 PID 找到目标窗口；多窗口时可明确选择，并能预览捕获画面")
    app = driver.app
    first = targets.launch("--static")
    second = targets.launch("--static", position=(400, 80))
    driver.pump(0.4)
    app.search_entry.insert(0, "python.exe")
    app.search_windows()
    driver.pump(0.3)
    rows = {str(row) for row in app.windows_tree.get_children()}
    both_listed = {str(first.hwnd), str(second.hwnd)} <= rows
    evidence.check(1, "同名进程的多个窗口全部列出，且不会自动选中任何一个", both_listed and app.selected is None, f"列表行 {sorted(rows)}")
    app.start()
    driver.pump(0.3)
    warned = "请先在列表中选择目标窗口" in banner(app)
    evidence.check(1, "没有选中窗口时点“开始识别”只会提示，不会开始", warned and app.service.state is State.STOPPED, banner(app))
    targets.stop(second)
    driver.pump(0.5)

    select_window(driver, first)
    rows = [str(row) for row in app.windows_tree.get_children()]
    app.preview_capture()
    shown = driver.pump_until(lambda: app.canvas.image_size == TARGET_SIZE, message="预览截图没有显示出来")
    preview = app.canvas._image
    preview_size = f"{preview.shape[1]}x{preview.shape[0]}" if preview is not None else "无"
    preview_ok = shown and preview is not None and preview.shape[:2] == (TARGET_SIZE[1], TARGET_SIZE[0]) and not is_blank(preview)
    evidence.check(1, "按 PID 找到唯一的顶层窗口，选中后能预览实际捕获画面", rows == [str(first.hwnd)] and app.selected is not None and preview_ok,
                   f"列表行 {rows}，预览尺寸 {preview_size}")
    evidence.screenshot(driver.root, "01-window-selected-and-previewed")
    return first


def criterion_4_and_9_annotate(driver: Driver, evidence: Evidence) -> None:
    print("\n标准 4、9、13：在捕获帧上点选多个对象、建类别并保存只含对象的模板；缩放后点选裁剪出的仍是原图里的那个对象")
    app = driver.app
    app.capture_and_annotate()
    driver.pump_until(lambda: app._annotation is not None and app._annotation.canvas.image_size == TARGET_SIZE, message="标注窗口没有打开")
    ann = app._annotation
    ann.geometry("1200x780+40+40")
    driver.pump(0.6)
    placements = ss.default_placements(0, TARGET_SIZE)
    # 先像用户一样用“新建类别”表单建类别。
    for category_id in dict.fromkeys(ss.CATEGORIES[placement.sprite] for placement in placements):
        ann.creator.name_entry.insert(0, CATEGORY_NAMES[category_id])
        ann.creator.id_entry.insert(0, category_id)
        if ann.creator.create() is None:
            raise RuntimeError(f"通过界面新建类别失败: {ann.status}")
        driver.pump(0.1)

    zooms = [None, 1.0, 2.0, 3.0]
    bboxes_match = crops_match = saved_match = objects_only = True
    overlaps: dict[str, float] = {}
    signatures: dict[str, tuple] = {}
    unsaved: list[str] = []
    for index, placement in enumerate(placements):
        category_id = ss.CATEGORIES[placement.sprite]
        ann._refresh_categories(select_id=category_id)
        ann.set_zoom(zooms[index % len(zooms)])
        driver.pump(0.15)
        sprite = ss.make_sprite(placement.sprite)
        # 像用户一样在目标中间点一下：选中的是整个对象，不带背景
        click(ann, placement.x + sprite.width // 2, placement.y + sprite.height // 2)
        expected_box = (placement.x, placement.y, sprite.width, sprite.height)
        if ann.bbox != expected_box:
            bboxes_match = False
        x, y, width, height = expected_box
        crop = ann.current_crop()
        if crop is None or not np.array_equal(crop, ann.image[y : y + height, x : x + width]):
            crops_match = False
        mask = ann.current_mask()
        truth = sprite.mask > 0
        if mask is None:
            objects_only = False
            overlaps[placement.sprite] = 0.0
        else:
            overlaps[placement.sprite] = float((mask & truth).sum() / (mask | truth).sum())
            if overlaps[placement.sprite] < 0.8:
                objects_only = False
        signatures[placement.sprite] = selection_signature(ann)
        if index == 0:
            evidence.screenshot(ann, "02-annotation-window")
        template_id = ann.save_template()
        if template_id is None:
            raise RuntimeError(f"保存模板失败: {ann.status}")
        record = next(item for item in ann.store.list_templates(category_id) if item.template_id == template_id)
        saved, saved_mask = ann.store.load_masked_image(record)
        if saved_mask is None or not np.array_equal(saved_mask, mask) or not np.array_equal(saved[saved_mask], crop[mask]):
            saved_match = False
            unsaved.append(f"{placement.sprite}: 读回的透明通道或对象像素与界面不一致")
    # 同一个目标在其余几种缩放下再点一遍：选区不随缩放变化。
    # 每次先清除选区：在已有选区里再点一下的含义是“去掉点到的部分”
    zoom_stable = True
    unstable = []
    for placement in placements[:3]:
        ann._refresh_categories(select_id=ss.CATEGORIES[placement.sprite])
        sprite = ss.make_sprite(placement.sprite)
        for zoom in zooms:
            ann.clear_selection()
            ann.set_zoom(zoom)
            driver.pump(0.1)
            click(ann, placement.x + sprite.width // 2, placement.y + sprite.height // 2)
            if selection_signature(ann) != signatures[placement.sprite]:
                zoom_stable = False
                unstable.append(f"{placement.sprite} 缩放 {zoom or '适应'}: {selection_signature(ann)} 对 {signatures[placement.sprite]}")
    # 勾选“按矩形选区”回到只拖框的方式：选区精确等于拖动的范围，整块矩形都进模板
    ann.clear_selection()
    ann.keep_rectangle.set(True)
    ann.set_zoom(2.0)
    driver.pump(0.1)
    first = placements[0]
    sprite = ss.make_sprite(first.sprite)
    drag(ann, first.x, first.y, sprite.width, sprite.height)
    rectangle_ok = (
        ann.bbox == (first.x, first.y, sprite.width, sprite.height) and ann.current_mask() is None and ann.rectangular
    )
    ann.keep_rectangle.set(False)
    categories = ann.store.list_categories()
    templates = ann.store.list_templates()
    evidence.check(4, "通过界面新建 5 个类别并保存 7 张模板", len(categories) == 5 and len(templates) == 7,
                   f"类别 {len(categories)} 个，模板 {len(templates)} 张")
    enemy_images = {record.template_id: ann.store.load_image(record).tobytes() for record in ann.store.list_templates("enemy")}
    evidence.check(4, "一个类别保存多张模板（敌人类别里有站立和攻击两种姿态，共 3 张）",
                   len(ann.store.list_templates("enemy")) == 3 and len(set(enemy_images.values())) >= 2)
    evidence.check(9, "在适应窗口、1:1、2x、3x 四种缩放下点选，选区都等于目标在原图中的位置", bboxes_match)
    evidence.check(9, "每种缩放下选区裁剪出的像素都与原图对应区域逐像素相同", crops_match)
    evidence.check(9, "同一个目标在四种缩放下点选得到相同的选区（背景不计入）", zoom_stable, "；".join(unstable))
    evidence.check(9, "勾选“按矩形选区”后拖框，选区精确等于拖动的范围，整块矩形都进模板", rectangle_ok)
    evidence.check(13, "在目标上点一下就选中整个对象：选区与目标真正占的像素基本一致（IoU ≥ 0.8），背景不在选区里", objects_only,
                   "点选与真值的 IoU: " + "，".join(f"{name} {value:.2f}" for name, value in overlaps.items()))
    evidence.check(13, "点选保存的 7 张模板都带透明通道，属于对象的像素与界面上的裁剪逐像素相同",
                   saved_match and all(record.masked for record in templates),
                   "；".join(unsaved) + ("" if all(record.masked for record in templates) else "；有不带透明通道的模板"))
    evidence.fact("saved_templates", sorted(record.template_id for record in templates))
    evidence.fact("click_selection_iou", overlaps)
    ann.destroy()
    driver.pump(0.3)


def criterion_3_backends(driver: Driver, target: Target, evidence: Evidence) -> None:
    print("\n标准 3：窗口捕获后端产生尺寸正确的画面；切换后端后坐标约定一致")
    app = driver.app
    library = app.store.load(default_threshold=app.config.recognition.default_threshold)
    matcher = Matcher(library.templates)
    pillow = capture(target.hwnd, "pillow_window", "client", expected_pid=target.pid)
    printed = capture(target.hwnd, "print_window", "client", expected_pid=target.pid)
    whole = capture(target.hwnd, "print_window", "window", expected_pid=target.pid)
    expected = ss.frame_for_tick(0, TARGET_SIZE)[0]
    client_rect = capture_rect(target.hwnd, "client")
    window_rect = capture_rect(target.hwnd, "window")
    offset = (client_rect[0] - window_rect[0], client_rect[1] - window_rect[1])

    client_boxes = sorted_boxes(matcher.match(pillow))
    shifted = sorted((category, (x + offset[0], y + offset[1], width, height)) for category, (x, y, width, height) in client_boxes)
    # 屏幕区域后端只能截到桌面上实际显示的内容，所以截图时让主界面避开目标窗口。
    screen_same, occluders = False, []
    try:
        with main_window_parked(driver, target.hwnd):
            screen = capture(target.hwnd, "screen_region", "client", expected_pid=target.pid)
            occluders = covering_windows(target.hwnd)
        screen_size_ok = screen.shape == pillow.shape
        corners = corner_difference(screen, pillow)
        if corners is not None and corners < CORNER_PIXEL_LIMIT:
            screen_same = True
            screen_note = "屏幕区域后端的画面与 Pillow 后端一致" + (f"（窗口圆角处有 {corners} 个像素不同，由系统绘制）" if corners else "")
        elif occluders:
            screen_note = "屏幕区域后端的画面与 Pillow 后端不同：目标窗口此刻被别的窗口盖住（" + "、".join(occluders) + "）"
        else:
            screen_note = "屏幕区域后端的画面与 Pillow 后端不同，但目标窗口没有被别的窗口盖住"
        evidence.save_image("backend-screen-region-client", screen)
    except CaptureError as exc:
        screen_size_ok = False
        screen_note = f"屏幕区域后端不可用: {exc}"

    evidence.check(3, "Pillow 与 PrintWindow 都截到 960x540 的客户区画面",
                   pillow.shape == printed.shape == (TARGET_SIZE[1], TARGET_SIZE[0], 3))
    evidence.check(3, "PrintWindow 截到的画面与场景生成器的输出逐像素相同", np.array_equal(printed, expected))
    evidence.check(3, "两个后端截到的画面逐像素一致", np.array_equal(pillow, printed))
    evidence.check(3, "在两种后端的画面上识别出的框完全相同", client_boxes == sorted_boxes(matcher.match(printed)))
    evidence.check(3, f"整窗口截图的坐标原点比客户区偏移 {offset}，识别框相应整体平移", shifted == sorted_boxes(matcher.match(whole)))
    evidence.check(3, "屏幕区域后端截到 960x540 的客户区画面；目标窗口露在外面时与 Pillow 后端的画面一致（仅窗口圆角不同）",
                   screen_size_ok and (screen_same or bool(occluders)), screen_note)
    evidence.fact("backend_screen_region", screen_note)
    evidence.note(screen_note)
    evidence.save_image("backend-pillow-client", pillow)
    evidence.save_image("backend-printwindow-window", whole)


def criterion_4_restart_reuses_library(driver: Driver, evidence: Evidence) -> None:
    print("\n标准 4：关闭程序再启动后，模板库可以直接复用")
    driver.restart()
    driver.pump(0.8)
    label = str(driver.app.template_label.cget("text"))
    evidence.check(4, "重新启动后界面显示已保存的模板库", "7 张可用模板" in label and "5 个类别" in label, label)
    evidence.screenshot(driver.root, "03-restarted-with-saved-templates")


def criterion_5_6_11_recognition(driver: Driver, targets: Targets, evidence: Evidence) -> Target:
    print("\n标准 5、6、11：多实例识别、结构化结果、可查看耗时/丢帧/帧年龄")
    live = targets.launch("--interval", "100")
    select_window(driver, live)
    results: list[RecognitionResult] = []
    driver.app.service.on_result(results.append)
    set_interval(driver, 100)
    driver.app.start()
    got = driver.pump_until(lambda: len(results) >= 15, timeout=20, message="识别结果没有持续产生")
    app = driver.app
    latest = results[-1]
    counts = [enemy_count(result) for result in results]
    enemy_templates = {d.template_id for result in results for d in result.detections if d.category_id == "enemy"}
    evidence.check(5, "同一帧里 3 个敌人实例各自返回一个框（大多数帧都是 3 个）",
                   got and max(counts) == 3 and counts.count(3) >= 0.8 * len(counts),
                   f"每帧敌人数量 {counts}")
    distinct = len({detection.bbox for detection in latest.detections if detection.category_id == "enemy"}) == enemy_count(latest)
    evidence.check(5, "同一帧里同类各个实例的框互不相同", distinct)
    evidence.check(5, "敌人的两种姿态由该类别下的不同模板分别检出", len(enemy_templates) >= 2, f"用到的敌人模板 {sorted(enemy_templates)}")

    data = latest.to_dict()
    keys_ok = all(key in data for key in RESULT_KEYS) and all(all(key in item for key in DETECTION_KEYS) for item in data["detections"])
    centers_ok = all(
        tuple(item["center"]) == (item["bbox"][0] + item["bbox"][2] // 2, item["bbox"][1] + item["bbox"][3] // 2)
        for item in data["detections"]
    )
    evidence.check(6, "结果包含类别、分数、原图坐标框、中心点、模板 ID、帧序号和耗时",
                   keys_ok and centers_ok and len(data["detections"]) > 0 and data["processing_ms"] > 0)
    sequences = [result.frame_sequence for result in results]
    moving = len(results) > 1 and {d.bbox for d in results[0].detections} != {d.bbox for d in latest.detections}
    evidence.check(6, "帧序号随帧递增，画面随时间变化（框的位置在变）", sequences == sorted(sequences) and moving)
    write_json(evidence.out / "sample-result.json", data)

    values = {key: metric(app, key) for key in METRIC_KEYS}
    numbers = [key for key in METRIC_KEYS if key not in ("丢弃帧", "帧序号")]
    shown_sequence = int(values["帧序号"]) if values["帧序号"].isdigit() else -1
    visible = (
        got
        and all(values[key] not in ("-", "") for key in numbers)
        and values["丢弃帧"].isdigit()
        and latest.frame_sequence - 3 <= shown_sequence <= latest.frame_sequence
    )
    evidence.check(11, "界面上能查看识别耗时、采集耗时、实测间隔、结果帧年龄、丢弃帧数和最近处理的帧序号", visible, str(values))
    status = str(app.status_bar.cget("text"))
    evidence.check(11, "状态栏同时显示间隔、识别耗时、帧年龄、丢弃和命中数",
                   all(word in status for word in ("间隔", "识别", "帧龄", "丢弃", "命中")), status)
    log_text = app.log_text.get("1.0", "end")
    metrics_lines = [line for line in log_text.splitlines() if " 帧 " in line and " pid=" in line]
    has_metrics_line = bool(metrics_lines) and all(word in metrics_lines[-1] for word in ("丢弃", "帧龄", "×"))
    evidence.check(11, "日志里周期性记录帧序号、PID、HWND、后端、耗时、丢帧和各类别匹配分数", has_metrics_line)
    evidence.fact("live_metrics", values)
    evidence.fact("sample_metrics_log_line", metrics_lines[-1].strip() if metrics_lines else "")
    evidence.fact("enemy_count_per_frame", counts)
    evidence.screenshot(driver.root, "04-recognition-running")
    return live


def criterion_7_interval(driver: Driver, evidence: Evidence) -> None:
    print("\n标准 7：采样间隔可从界面更改并保存，运行时更改无需重启即可生效")
    service = driver.app.service
    set_interval(driver, 500)
    saved = json.loads(driver.config_path.read_text(encoding="utf-8"))
    driver.pump(3.2)
    slow = service.stats().measured_interval_ms
    set_interval(driver, 100)
    driver.pump(2.5)
    fast = service.stats().measured_interval_ms
    evidence.check(7, "改成 500 毫秒后写入配置文件", saved["capture"]["interval_ms"] == 500, f"配置文件里的间隔 {saved['capture']['interval_ms']}")
    evidence.check(7, "运行中改成 500 毫秒后，实测采样间隔随之变为约 500 毫秒（无需重启）",
                   slow is not None and 420 <= slow <= 620, f"实测 {slow} ms")
    evidence.check(7, "再改回 100 毫秒后，实测间隔明显变短", slow is not None and fast is not None and fast < slow, f"实测 {fast} ms")
    evidence.fact("measured_interval_ms", {"configured_500": slow, "configured_100": fast})


def criterion_8_latest_frame(driver: Driver, evidence: Evidence) -> None:
    print("\n标准 8：采集快于识别时最多等待一帧，旧待处理帧被替换，当前识别正常完成")
    service = driver.app.service
    results: list[RecognitionResult] = []
    service.on_result(results.append)
    service._matcher = SlowMatcher(service._matcher, 0.5)
    set_interval(driver, 20)
    driver.pump(0.3)
    before = service.stats()
    completed_before = len(results)
    invariant = True
    end = time.monotonic() + 3.2
    while time.monotonic() < end:
        driver.pump(0.2)
        stats = service.stats()
        if not 0 <= stats.published - stats.processed - stats.dropped <= 2:
            invariant = False
    during = service.stats()
    # 结果里的“处理耗时”只统计真正的匹配时间，不含这里人为加的延迟；放慢期间完成的就是这段时间里收到的结果。
    slow_results = results[completed_before:]
    service._matcher = service._matcher.inner
    set_interval(driver, 250)
    driver.pump_until(lambda: service.stats().processed >= during.processed + 3, timeout=10, message="放慢结束后识别没有恢复")
    after = service.stats()
    sequences = [result.frame_sequence for result in slow_results]
    ages = [result.frame_age_ms for result in slow_results]
    evidence.check(8, "识别被人为放慢到 500 毫秒、采样间隔 20 毫秒时，待处理的旧帧被新帧替换",
                   during.dropped - before.dropped >= 20,
                   f"丢弃 {during.dropped - before.dropped} 帧，处理 {during.processed - before.processed} 帧，发布 {during.published - before.published} 帧")
    evidence.check(8, "任何时刻都满足 已发布 = 已处理 + 已丢弃 + （槽中等待的 0 或 1 帧）+ （正在识别的 0 或 1 帧）", invariant,
                   "待处理的帧最多一帧，加上正在识别的一帧，总共不超过 2 帧")
    evidence.check(8, "放慢期间正在识别的帧照常完成（结果完整、带检测）",
                   bool(slow_results) and all(result.detections for result in slow_results), f"{len(slow_results)} 帧完成")
    evidence.check(8, "完成的帧序号跨越了被丢弃的帧", len(sequences) >= 2 and all(b - a > 1 for a, b in zip(sequences, sequences[1:])),
                   f"帧序号 {sequences}")
    # 如果待处理帧会积压，结果会越来越“旧”，帧年龄逐帧累加；最多等待一帧时，帧年龄始终不超过一个识别周期左右。
    evidence.check(8, "放慢期间结果帧年龄稳定在一个识别周期左右，不逐帧累积", len(ages) >= 3 and max(ages) < 1000 and ages[-1] < 1000,
                   f"帧年龄（毫秒）{[round(age) for age in ages]}")
    evidence.check(8, "恢复正常速度后立即处理最新的一帧，没有积压", after.published - after.last_frame_sequence <= 3,
                   f"已发布 {after.published}，最新结果帧 {after.last_frame_sequence}")
    evidence.fact("latest_frame", {"published_during_slow": during.published - before.published, "processed_during_slow": during.processed - before.processed,
                                   "dropped_during_slow": during.dropped - before.dropped, "slow_frame_sequences": sequences,
                                   "frame_age_ms_during_slow": [round(age, 1) for age in ages]})


def criterion_10_capture_error(driver: Driver, target: Target, evidence: Evidence) -> None:
    print("\n标准 10：截图失败有可见状态，不会无提示退出；恢复后也有提示")
    app = driver.app
    before = app.service.stats()
    user32.ShowWindow(target.hwnd, SW_MINIMIZE)
    driver.pump_until(lambda: app.service.stats().capture_errors > before.capture_errors, timeout=5, message="最小化目标窗口后没有报告截图失败")
    driver.pump(0.4)
    stats = app.service.stats()
    evidence.check(10, "目标窗口被最小化后，界面报告截图失败及原因", "已最小化" in banner(app) and stats.capture_errors > before.capture_errors, banner(app))
    evidence.check(10, "截图失败期间程序仍在运行，没有退出", app.service.state is State.RUNNING and bool(app.root.winfo_exists()))
    evidence.screenshot(driver.root, "05-capture-error-minimized")
    user32.ShowWindow(target.hwnd, SW_SHOWNOACTIVATE)
    driver.pump_until(lambda: "采集已恢复" in banner(app), timeout=5, message="窗口恢复后没有提示采集已恢复")
    processed = stats.processed
    driver.pump_until(lambda: app.service.stats().processed > processed, timeout=5, message="窗口恢复后没有继续识别")
    evidence.check(10, "窗口恢复后横幅改为“采集已恢复”并继续识别", "采集已恢复" in banner(app) and app.service.stats().processed > processed, banner(app))


def criterion_2_window_lost(driver: Driver, targets: Targets, live: Target, evidence: Evidence) -> Target:
    print("\n标准 2：窗口句柄失效或进程重启时能重新定位并提示，不把旧句柄用于新进程")
    app = driver.app
    old_hwnd, old_pid = live.hwnd, live.pid
    results: list[RecognitionResult] = []
    app.service.on_result(results.append)
    targets.stop(live)
    driver.pump_until(lambda: app.service.state is State.WINDOW_LOST, timeout=5, message="目标进程退出后没有进入“目标窗口已失效”状态")
    driver.pump(0.4)
    text = banner(app)
    warned = any("已失效" in title + body for title, body in driver.dialogs)
    rows = [str(row) for row in app.windows_tree.get_children()]
    evidence.check(2, "目标进程退出后暂停采集，横幅和对话框都提示窗口已失效", "已失效" in text and warned, text)
    evidence.check(2, "失效的旧窗口不再出现在候选列表里", str(old_hwnd) not in rows, f"列表行 {rows}")
    evidence.screenshot(driver.root, "06-window-lost")

    fresh = targets.launch("--interval", "100")
    select_window(driver, fresh)
    count = len(results)
    app.start()  # 在“目标窗口已失效”状态下，这个按钮就是“继续识别”
    got = driver.pump_until(lambda: len(results) > count, timeout=10, message="重新选择窗口后没有恢复识别")
    attached = app.service.window
    try:
        window_target(old_hwnd, old_pid).validate()
        stale_rejected = False
    except WindowLostError:
        stale_rejected = True
    evidence.check(2, "重新选择新窗口并点“继续识别”后恢复采集",
                   got and attached is not None and attached.hwnd == fresh.hwnd and app.service.state is State.RUNNING)
    evidence.check(2, "恢复后采集的是重新启动的进程的新窗口", attached is not None and attached.pid == fresh.pid and fresh.pid != old_pid,
                   f"旧 PID {old_pid} / 句柄 {old_hwnd}，新 PID {fresh.pid} / 句柄 {fresh.hwnd}")
    evidence.check(2, "旧的（句柄, PID）身份校验失败，不能用于新进程", stale_rejected)
    evidence.fact("window_restart", {"old_pid": old_pid, "old_hwnd": old_hwnd, "new_pid": fresh.pid, "new_hwnd": fresh.hwnd})
    return fresh


def criterion_10_blank_frames(driver: Driver, targets: Targets, evidence: Evidence) -> None:
    print("\n标准 10：黑屏/空帧有可见提示")
    app = driver.app
    dark = targets.launch("--dark")
    select_window(driver, dark)
    app.start()
    driver.pump_until(lambda: app.service.stats().blank_frames >= 3, timeout=10, message="纯黑画面没有被标记为疑似黑屏")
    driver.pump(0.3)
    stats = app.service.stats()
    evidence.check(10, "目标窗口纯黑时标记“疑似黑屏或空帧”并提示用户", "疑似黑屏" in banner(app) and stats.blank_frames >= 3, banner(app))
    evidence.check(10, "黑屏帧只是提示，不拒绝也不退出", app.service.state is State.RUNNING and stats.processed >= 3)
    evidence.screenshot(driver.root, "07-blank-frames-flagged")
    app.stop()
    driver.pump(0.3)
    targets.stop(dark)


def criterion_6_and_10_problem_files(driver: Driver, targets: Targets, evidence: Evidence) -> None:
    print("\n标准 6、10：无命中时返回空数组；损坏的模板和没有模板的情况都有可见提示")
    app = driver.app
    empty = targets.launch("--empty")
    select_window(driver, empty)
    record = app.store.list_templates()[0]
    original = record.image_path.read_bytes()
    record.image_path.write_bytes(b"this is not a png")
    try:
        results: list[RecognitionResult] = []
        app.service.on_result(results.append)
        app.start()
        driver.pump_until(lambda: len(results) >= 3, timeout=10, message="在只有背景的窗口上没有产生结果")
        data = results[-1].to_dict()
        stats = app.service.stats()
        text = banner(app)
        evidence.check(6, "画面里没有目标时 detections 是空数组", len(results) >= 3 and data["detections"] == [] and stats.detection_count == 0)
        write_json(evidence.out / "sample-empty-result.json", data)
        evidence.check(10, "模板文件损坏时提示问题文件被跳过，其余模板照常识别",
                       ("问题文件" in text or "模板库问题" in text) and stats.template_count == 6, text)
        evidence.screenshot(driver.root, "08-empty-result-and-problem-file")
        app.stop()
        driver.pump(0.4)
    finally:
        record.image_path.write_bytes(original)
    library = app.store.load(default_threshold=app.config.recognition.default_threshold)
    evidence.check(10, "把损坏的文件换回去后，模板库恢复为 7 张可用模板、没有问题文件", len(library.templates) == 7 and not library.problems)

    templates_dir = app.config.templates_dir
    backup = templates_dir.with_name(templates_dir.name + "-backup")
    templates_dir.rename(backup)
    try:
        driver.dialogs.clear()
        app.start()
        driver.pump(0.4)
        shown = " ".join(title + body for title, body in driver.dialogs)
        evidence.check(10, "没有任何可用模板时拒绝开始并说明原因",
                       "没有可用的模板" in shown and "没有可用的模板" in banner(app) and app.service.state is State.STOPPED, banner(app))
    finally:
        backup.rename(templates_dir)
    targets.stop(empty)
    driver.pump(0.3)


def offline_reports(driver: Driver, evidence: Evidence, args: argparse.Namespace) -> None:
    print("\n标准 12、13：在验证集上报告分类别误报/漏报和时延；对比矩形模板和只含对象像素的模板")
    driver.close()  # 界面部分已经结束，先关掉窗口再做离线计算
    python = sys.executable
    evaluate_json = evidence.out / "evaluate.json"
    masked_json = evidence.out / "evaluate-masked.json"
    evaluate_command = [
        python, "-X", "utf8", str(_HERE / "evaluate.py"), "--synthetic",
        "--frames", str(args.eval_frames), "--sweep-frames", "30",
    ]
    benchmark_command = [python, "-X", "utf8", str(_HERE / "benchmark.py")]
    commands = [
        (
            "evaluate.txt",
            evaluate_command + ["--json", str(evaluate_json)]
            + (["--save-visual", str(evidence.out / "evaluate-frames")] if args.save_eval_frames else []),
        ),
        ("evaluate-masked.txt", evaluate_command + ["--masked", "--json", str(masked_json)]),
        ("benchmark.txt", benchmark_command + ["--json", str(evidence.out / "benchmark.json")]),
        ("benchmark-masked.txt", benchmark_command + ["--masked", "--json", str(evidence.out / "benchmark-masked.json")]),
    ]
    for filename, command in commands:
        print(f"  运行 {Path(command[3]).name} {'（只含对象像素的模板）' if '--masked' in command else ''}，请稍候 …")
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        (evidence.out / filename).write_text(completed.stdout + completed.stderr, encoding="utf-8")
        if completed.returncode != 0:
            evidence.note(f"{filename} 对应的命令退出码为 {completed.returncode}: {completed.stderr[-400:]}")
    if evaluate_json.is_file():
        report = json.loads(evaluate_json.read_text(encoding="utf-8"))
        categories = report["categories"]
        complete = bool(categories) and all({"tp", "fp", "fn", "precision", "recall"} <= set(item) for item in categories.values())
        latency = report.get("latency_ms", {})
        evidence.check(12, "评估报告按类别给出 TP/FP/FN、精确率和召回率", complete and report["frames"] > 0,
                       f"{len(categories)} 个类别，{report['frames']} 帧")
        evidence.check(12, "评估报告给出处理时延（平均/中位/P95/最大）", {"mean", "median", "p95", "max"} <= set(latency),
                       ", ".join(f"{key}={value:.1f}" for key, value in latency.items()))
        evidence.fact("evaluation", {category: {key: item[key] for key in ("tp", "fp", "fn", "precision", "recall")} for category, item in categories.items()})
        evidence.fact("evaluation_latency_ms", latency)
    else:
        evidence.check(12, "评估报告按类别给出 TP/FP/FN、精确率和召回率", False, "evaluate.json 没有生成")
    compare_templates(evidence, evaluate_json, masked_json)


def compare_templates(evidence: Evidence, rectangular_json: Path, masked_json: Path) -> None:
    """同一验证集上，矩形模板（带着训练画面的背景）和只含对象像素的模板的误报/漏报、命中分和耗时。"""
    name = "换了背景的验证集上，只含对象像素的模板不比矩形模板差：误报、漏报都不更多"
    if not (rectangular_json.is_file() and masked_json.is_file()):
        evidence.check(13, name, False, "evaluate.json 或 evaluate-masked.json 没有生成")
        return
    rectangular = json.loads(rectangular_json.read_text(encoding="utf-8"))
    masked = json.loads(masked_json.read_text(encoding="utf-8"))

    def totals(report: dict) -> dict:
        categories = report["categories"].values()
        return {
            "tp": sum(item["tp"] for item in categories),
            "fp": sum(item["fp"] for item in categories),
            "fn": sum(item["fn"] for item in categories),
            "tp_score_min": {category: item["tp_score_min"] for category, item in report["categories"].items()},
            "latency_mean_ms": report["latency_ms"]["mean"],
        }

    plain, object_only = totals(rectangular), totals(masked)
    evidence.check(13, name, object_only["fp"] <= plain["fp"] and object_only["fn"] <= plain["fn"],
                   f"仅对象模板 TP/FP/FN = {object_only['tp']}/{object_only['fp']}/{object_only['fn']}；"
                   f"矩形模板 {plain['tp']}/{plain['fp']}/{plain['fn']}")
    scores = {
        category: (plain["tp_score_min"][category], object_only["tp_score_min"][category])
        for category in object_only["tp_score_min"]
        if plain["tp_score_min"][category] is not None and object_only["tp_score_min"][category] is not None
    }
    evidence.check(13, "背景变化时，只含对象像素的模板各类别的命中最低分都不低于矩形模板",
                   bool(scores) and all(masked_score >= plain_score - 1e-6 for plain_score, masked_score in scores.values()),
                   "命中最低分（矩形 → 仅对象）: " + "，".join(
                       f"{CATEGORY_NAMES.get(category, category)} {plain_score:.3f} → {masked_score:.3f}"
                       for category, (plain_score, masked_score) in scores.items()
                   ))
    evidence.fact("masked_templates_vs_rectangular", {"rectangular": plain, "object_pixels_only": object_only})


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="驱动真实主界面，对合成目标窗口逐条验证规格第 11 节的验收条件。")
    parser.add_argument("--out", type=Path, default=ROOT / "docs" / "acceptance", help="证据输出目录（默认 docs/acceptance）")
    parser.add_argument("--skip-offline", action="store_true", help="跳过离线评估和耗时基准，只验证界面与实时管线")
    parser.add_argument("--eval-frames", type=int, default=200, help="离线评估的验证集帧数（默认 200）")
    parser.add_argument("--save-eval-frames", action="store_true", help="同时保存离线评估的诊断图（约 3 MB）")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out: Path = args.out.resolve()
    work = out / "work"  # 运行期间的模板库、配置和日志
    shutil.rmtree(work, ignore_errors=True)
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir()
    enable_dpi_awareness()
    setup_logging(work / "logs", level=logging.INFO)
    evidence = Evidence(out)
    print(f"截图模板识别 {__version__} 端到端验收；证据写入 {out}")
    targets = Targets()
    driver = None
    try:
        driver = Driver(work)
        driver.pump(0.8)
        static = criterion_1_select_and_preview(driver, targets, evidence)
        criterion_4_and_9_annotate(driver, evidence)
        criterion_3_backends(driver, static, evidence)
        targets.stop(static)
        criterion_4_restart_reuses_library(driver, evidence)
        live = criterion_5_6_11_recognition(driver, targets, evidence)
        criterion_7_interval(driver, evidence)
        criterion_8_latest_frame(driver, evidence)
        criterion_10_capture_error(driver, live, evidence)
        fresh = criterion_2_window_lost(driver, targets, live, evidence)
        driver.app.stop()
        driver.pump(0.3)
        targets.stop(fresh)
        criterion_10_blank_frames(driver, targets, evidence)
        criterion_6_and_10_problem_files(driver, targets, evidence)
        if not args.skip_offline:
            offline_reports(driver, evidence, args)
    finally:
        if driver is not None:
            driver.close()
        targets.stop_all()
        log = work / "logs" / "app.log"
        if log.is_file():
            shutil.copyfile(log, out / "app.log")
        logging.shutdown()  # 先关闭日志文件，否则 Windows 下删不掉它所在的目录
        shutil.rmtree(work, ignore_errors=True)  # 运行期间的模板库和配置不属于证据
    passed = evidence.summary()
    evidence.save()
    print(f"\n证据: {out / 'evidence.json'}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
