"""自检：python workbench\\workbench.py --selftest

界面显示在屏幕里，但肉眼看不出（不透明度 1/255）、点击穿透、压在别的窗口后面、不抢焦点：看不见它，也点不到它，
正在用的窗口不受影响。（Tk 的窗口只有真的在屏幕内才把内容画出来，放在屏幕外截不到东西。）

检查第一页“窗口获取”（就是原来的截图模板识别主窗口）：内容齐全、用下拉框选窗口、区域选项随后端变化、预览捕获、
用测试窗口的四个色块建一张模板后开始识别能看到检测结果、采样间隔能改、识别设置对话框能校验输入、
目标窗口关掉以后提示重新选择并且按钮变成“继续识别”；第二页“鼠标控制”：取点、两种坐标系换算正确、
没启用时按钮是灰的。

自检不发送任何鼠标输入：输入组件在没有按下过东西时，Arm、ReleaseAll、Disarm 都不产生输入事件
（见 components/input-controller/src/sendinput_backend.cpp 的 mouseButton）。
自检不弹真正的对话框：消息框换成了记下标题的函数，设置、标注、模板管理窗口建出来以后立刻收起，不在屏幕上出现。
数据放在临时目录里（workbench.run 已经切了过去），不碰 workbench\\data 里真实的配置和模板库。
测试窗口放在单独的线程上（见 TargetThread）：真实使用时目标窗口属于别的进程，这里照这个情形来。

结束时用窗口获取组件把界面自己截成两张图，放在 build\\workbench-selftest*.png，用来看布局。
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import logging
import os
import re
import threading
import time
import traceback
from ctypes import wintypes
from tkinter import ttk

import numpy as np
from PIL import Image

import capture_page as capture_page_module
from capture_page import METRIC_KEYS, SettingsDialog
import comhost
import coordinates
from mouse_page import ABSOLUTE, RELATIVE
import win32util
from screenshot_recognition.canvas_view import ZOOM_OPTIONS
from screenshot_recognition.process_picker import get_process_name
from screenshot_recognition.service import State
from screenshot_recognition.window_capture import capture as capture_window

OUTPUT_DIRECTORY = os.path.join(comhost.REPOSITORY, "build")
SMOKE_TEST = os.path.join(comhost.COMPONENTS, "window-capture", "tests", "python_smoke.py")
ERROR_COLOR = "#b00020"
WARNING_COLOR = "#b36200"
ARMED_COLOR = "#b00020"
HINT_COLOR = "#666666"
CANVAS_COLOR = (0x10, 0x14, 0x18)  # 第一页画布的颜色
ALPHA = 1 / 255  # 自检窗口的不透明度：肉眼看不出。（不透明度是 0 的分层窗口在有些机器上可能被系统跳过合成。）
BACKENDS = ("Pillow 窗口截图", "Win32 PrintWindow", "屏幕区域")
STATUS_STOPPED = (
    "已停止   |   模板 0   |   帧 -   |   间隔 250ms（实测 -）   |   识别 -   |   帧龄 -   |   丢弃 0   |   拒绝 0   |   命中 0"
)


class Checks:
    def __init__(self) -> None:
        self.count = 0
        self.failures: list[str] = []

    def check(self, condition, what: str):
        self.count += 1
        if condition:
            print("ok   " + what)
        else:
            self.failures.append(what)
            print("FAIL " + what)
        return bool(condition)

    def equal(self, actual, expected, what: str):
        return self.check(actual == expected, "%s（期望 %r，实际 %r）" % (what, expected, actual))

    def raises(self, action, error_type, what: str):
        """action 应当抛 error_type；返回抛出的异常，没抛或者类型不对都算失败（返回 None）。"""
        try:
            action()
        except error_type as error:
            self.check(True, "%s：%s" % (what, error))
            return error
        except Exception as error:  # noqa: BLE001 - 别的异常说明这里要改
            self.check(False, "%s：抛出的是 %r" % (what, error))
            return None
        self.check(False, what + "：没有报错")
        return None


def pump(root, seconds: float) -> None:
    """处理界面事件，同时让后台线程干活。"""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        root.update()
        time.sleep(0.01)


def wait_until(root, condition, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if condition():
            return True
        time.sleep(0.01)
    return False


def color(widget) -> str:
    return str(widget.cget("foreground"))


def text(widget) -> str:
    return str(widget.cget("text"))


def values(box) -> tuple:
    return tuple(box.cget("values"))


def enabled(widget) -> bool:
    return widget.instate(["!disabled"])


def choose(box, item) -> None:
    """像用户那样在下拉框里选一项。"""
    box.current(values(box).index(item))
    box.event_generate("<<ComboboxSelected>>")


WM_CLOSE = 0x0010


class TargetThread:
    """借用冒烟测试的四色测试窗口，建在单独的线程上，那个线程跑自己的消息循环。

    窗口要是建在界面线程上，PrintWindow 发给它的消息就得等界面线程来处理；“停止”时界面线程正阻塞着等线程退出，
    两边互相等到超时。真实使用时目标窗口属于别的进程，没有这回事，所以照真实的情形来。
    """

    def __init__(self, smoke, x: int, y: int, title: str) -> None:
        self.handle: int | None = None
        self._ready = threading.Event()
        self._window = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, args=(smoke, x, y, title), name="selftest-target", daemon=True)
        self._thread.start()
        if not self._ready.wait(10.0):
            raise RuntimeError("测试窗口没有建出来")
        if self._error is not None:
            raise self._error

    def _run(self, smoke, x: int, y: int, title: str) -> None:
        try:
            self._window = smoke.TestWindow(x, y, title, in_taskbar=True)  # 窗口属于本线程
            self.handle = self._window.handle
        except BaseException as error:  # noqa: BLE001 - 交给界面线程去报
            self._error = error
            self._ready.set()
            return
        self._ready.set()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
        user32.GetMessageW.restype = ctypes.c_int
        user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
        user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
        user32.DispatchMessageW.restype = ctypes.c_ssize_t
        user32.IsWindow.argtypes = (wintypes.HWND,)
        message = wintypes.MSG()
        while True:
            result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
            if result <= 0:  # WM_QUIT 或出错
                return
            user32.TranslateMessage(ctypes.byref(message))
            user32.DispatchMessageW(ctypes.byref(message))
            if not user32.IsWindow(self.handle):  # close() 发来的 WM_CLOSE 已经处理，窗口没了
                return

    def close(self) -> None:
        """从别的线程关窗口：发 WM_CLOSE，由窗口所属的线程销毁它。"""
        if self.handle is None:
            return
        ctypes.windll.user32.SendMessageW(wintypes.HWND(self.handle), WM_CLOSE, 0, 0)
        self.handle = None
        self._thread.join(5.0)


def load_smoke_module():
    """借用窗口获取冒烟测试里的四色测试窗口（按路径加载，那个模块导入时没有副作用）。"""
    spec = importlib.util.spec_from_file_location("testbox_window_capture_smoke", SMOKE_TEST)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def content_stats(image: Image.Image) -> tuple[float, float]:
    """缩略图里画布色占的比例、浅色（背景和文字区域）占的比例。界面没画出来时两者都接近 0。"""
    data = image.convert("RGB").resize((200, 120)).tobytes()
    canvas = light = 0
    for index in range(0, len(data), 3):
        red, green, blue = data[index:index + 3]
        if (red, green, blue) == CANVAS_COLOR:
            canvas += 1
        elif red > 0xB0 and green > 0xB0 and blue > 0xB0:
            light += 1
    return canvas / 24000, light / 24000


def colour_share(image: Image.Image, rgb: tuple[int, int, int]) -> float:
    """缩略图里某个颜色占的比例（按 8 一档量化，缩放带来的轻微色差算作同一种颜色）。"""
    data = image.convert("RGB").resize((200, 120)).tobytes()
    wanted = tuple((channel // 8) * 8 for channel in rgb)
    return sum(1 for index in range(0, len(data), 3) if tuple(data[index:index + 3]) == wanted) / 24000


def run(app) -> int:
    """入口：workbench.run 在建好主窗口以后调用。返回进程退出码。"""
    checks = Checks()
    problems: list[str] = []
    dialogs: list[str] = []  # 被接住的消息框：“函数名：标题”
    original = app.root.report_callback_exception

    def record(exc_type, exc_value, exc_tb) -> None:
        problems.append("".join(traceback.format_exception_only(exc_type, exc_value)).strip())
        original(exc_type, exc_value, exc_tb)

    app.root.report_callback_exception = record
    smoke = window = None
    box = capture_page_module.messagebox
    saved = {name: getattr(box, name) for name in ("showwarning", "showerror", "askyesno", "askokcancel", "askquestion", "askretrycancel")}
    try:
        for name in saved:
            setattr(box, name, lambda title, *args, _name=name, **options: dialogs.append("%s：%s" % (_name, title)))
        smoke = load_smoke_module()
        check_coordinates(checks)
        show_invisible(app, checks)
        left, top, right, bottom = win32util.desktop_rect()
        window = TargetThread(smoke, right + 100, bottom + 100, "TestBox selftest target")
        check_capture_page(checks, app, smoke, window, dialogs)
    except Exception:  # noqa: BLE001 - 自检自己出错也要走到收尾，把窗口关掉
        checks.failures.append("自检自己出错了：\n" + traceback.format_exc())
        traceback.print_exc()
    finally:
        for name, function in saved.items():
            setattr(box, name, function)
        if window is not None:
            window.close()
        if app.mouse_page.armed:
            app.mouse_page.disarm()
    checks.check(not problems, "界面回调里没有出异常：%s" % problems)
    print()
    print("workbench selftest: %d checks, %d failures" % (checks.count, len(checks.failures)))
    for failure in checks.failures:
        print("  FAIL " + failure.splitlines()[0])
    app.on_close()
    return 1 if checks.failures else 0


def check_coordinates(checks: Checks) -> None:
    mapping = coordinates.mapping_for((100, 50), (10, 20, 210, 120))
    checks.equal(mapping.to_screen(5, 5), (20, 30), "画面坐标换屏幕坐标（一个画面像素等于两个屏幕像素）")
    checks.equal(mapping.to_image(20, 30), (5, 5), "屏幕坐标换画面坐标")
    checks.equal(coordinates.parse_coordinate(" 12 ", "X"), 12, "坐标两边的空白不算数")
    error = checks.raises(lambda: coordinates.parse_coordinate("abc", "X"), ValueError, "坐标不是整数时报错")
    checks.check(error is not None and "X 必须是整数" in str(error), "报错里说明了是哪一项")


def show_invisible(app, checks: Checks) -> None:
    """把界面显示在屏幕里，但肉眼看不出（不透明度 1/255）、点击穿透、压在别的窗口后面：看不见它，也点不到它。

    不抢焦点靠 workbench.run 里装着的 no_activation 钩子；不进任务栏靠无边框窗口（Tk 给它的外层窗口是工具窗口）。
    """
    root = app.root
    width, height = app.size
    left, top, right, bottom = win32util.work_area()
    x, y = left + (right - left - width) // 2, top + (bottom - top - height) // 2
    root.attributes("-alpha", ALPHA)
    root.geometry("%dx%d+%d+%d" % (width, height, x, y))
    before = win32util.foreground_window()
    root.deiconify()
    root.update()  # 这一下窗口才真正显示出来，外层窗口也是这时才建出来
    hwnd = win32util.root_window(root.winfo_id())
    win32util.make_click_through(hwnd)
    win32util.restore_foreground(before)
    pump(root, 0.2)
    style = win32util.extended_style(hwnd)
    checks.check(bool(style & win32util.WS_EX_NOACTIVATE), "外层窗口带着“不激活”的样式")
    checks.check(bool(style & win32util.WS_EX_TOOLWINDOW) and not style & win32util.WS_EX_APPWINDOW, "外层窗口是工具窗口，不进任务栏")
    checks.check(bool(style & win32util.WS_EX_LAYERED) and win32util.layered_alpha(hwnd) == 1, "界面几乎完全透明（不透明度 1/255）")
    checks.check(bool(style & win32util.WS_EX_TRANSPARENT), "界面点击穿透")
    checks.check(before == 0 or win32util.is_behind(hwnd, before), "界面排在用户当前窗口的后面")
    checks.equal(win32util.window_rect(hwnd), (x, y, x + width, y + height), "界面按设定的尺寸显示在主屏幕里")
    now = win32util.foreground_window()
    checks.check(now != hwnd, "界面没有抢到前台（之前 %#x，现在 %#x）" % (before, now))
    checks.check(win32util.active_window() != hwnd, "界面没有成为活动窗口")
    checks.check(win32util.focus_window() == 0, "本线程没有拿到键盘焦点")
    checks.equal(app.tabs.index(app.tabs.select()), 0, "启动时停在第一页“窗口获取”")
    checks.equal(tuple(app.tabs.tab(index, "text").strip() for index in app.tabs.tabs()),
                 ("窗口获取", "鼠标控制", "状态机", "技能配置"), "四个分页的名字")


def check_capture_page(checks: Checks, app, smoke, window, dialogs: list[str]) -> None:
    root = app.root
    page, mouse = app.capture_page, app.mouse_page
    handle = window.handle  # 关窗以后 TargetThread 会把它清掉：先记下来
    pid = os.getpid()
    own_name = get_process_name(pid)
    width, height = smoke.TestWindow.WIDTH, smoke.TestWindow.HEIGHT
    left, top, _right, _bottom = win32util.window_rect(handle)
    centre_x, centre_y = width // 2, height // 2

    # ---- 启动时的样子：和原来的主窗口一样 ----
    checks.check(app.controller is not None, "输入组件加载了")
    checks.check(len(page._processes) > 0, "进程下拉框有内容（%d 个进程）" % len(page._processes))
    checks.check(page.selected is None and page.window_box.get() == "", "启动时没有替用户选窗口")
    checks.equal(values(page.backend_box), BACKENDS, "截图后端的三个选项和原来一样")
    checks.equal(page.backend_box.get(), "Pillow 窗口截图", "默认后端是 Pillow 窗口截图")
    checks.equal((values(page.area_box), page.area_box.get()), (("客户区",), "客户区"), "Pillow 窗口截图只有客户区一个区域")
    checks.equal(page.interval_entry.get(), "250", "默认采样间隔 250 毫秒")
    checks.equal(text(page.view_label), "尚未捕获画面", "还没捕获时写着“尚未捕获画面”")
    checks.equal(
        (text(page.start_button), state_of(page.start_button), state_of(page.stop_button), state_of(page.freeze_button)),
        ("开始识别", "normal", "disabled", "disabled"),
        "“开始识别”能点，“停止”和“标注最新帧…”是灰的",
    )
    checks.check(
        all(enabled(button) for button in (page.preview_button, page.annotate_button, page.settings_button, page.manager_button, page.refresh_button)),
        "预览捕获、捕获并标注、识别设置、模板管理、刷新都能点",
    )
    checks.equal(text(page.template_label), "模板库: 0 张可用模板 / 0 个类别", "模板库那一行")
    checks.equal(text(app.status_bar), STATUS_STOPPED, "状态栏的格式和原来一样")
    checks.equal(tuple(page.metrics), METRIC_KEYS, "运行指标一共 16 项")
    checks.equal((text(page.metrics["状态"]), text(page.metrics["模板"]), text(page.metrics["帧序号"]), text(page.metrics["采集耗时"])), ("已停止", "0", "-", "-"), "指标的初始值")
    columns = tuple(page.results_tree.cget("columns"))
    checks.equal(tuple(page.results_tree.heading(name)["text"] for name in columns), ("类别", "相似度", "框 x, y, 宽x高", "中心点", "模板 / 文字"), "检测结果表的列")
    toolbar = page.view_label.master
    checks.equal(
        tuple(text(button) for button in toolbar.winfo_children() if isinstance(button, ttk.Button)),
        tuple(label for label, _zoom in ZOOM_OPTIONS),
        "缩放按钮",
    )
    checks.equal(values(app.log_level_box), ("INFO", "DEBUG", "WARNING"), "日志级别：INFO、DEBUG、WARNING")
    checks.check(app.log_level_box.get() == "INFO" and logging.getLogger("screenshot_recognition").level == logging.INFO, "默认日志级别 INFO")
    checks.equal((app.log_text.cget("wrap"), bool(app.log_text.cget("yscrollcommand")), bool(app.log_text.cget("xscrollcommand"))), ("none", True, True), "日志不自动换行，有竖向和横向滚动条")
    checks.check("窗口查找: 0 个候选" in app.log_text.get("1.0", "end"), "日志框里记着列出候选的结果（和原来一样，启动那一行只进日志文件）")

    # ---- 没选窗口 ----
    page.preview_capture()
    checks.check("请先在“窗口”下拉框中选择目标窗口" in text(app.banner) and color(app.banner) == WARNING_COLOR, "没选窗口时“预览捕获”只给出提示")
    page.start()
    checks.check("请先在“窗口”下拉框中选择目标窗口" in text(app.banner), "没选窗口时“开始识别”只给出提示")
    checks.equal(page.service.state, State.STOPPED, "识别没有启动")

    # ---- 用下拉框选窗口 ----
    checks.check(page.select_window(handle), "按句柄选中测试窗口")
    checks.equal((page.selected.hwnd, page.selected.pid), (handle, pid), "记下了选中的窗口")
    checks.equal(page.process_box.get(), "%s (%d)" % (own_name, pid), "进程下拉框选中的是本进程")
    shown = page.window_box.get()
    checks.check(
        shown.startswith("TestBox selftest target · 句柄 %d · " % handle) and shown.endswith(" · %dx%d" % (width, height)),
        "窗口下拉框里是 标题 · 句柄 · 类名 · 尺寸（%s）" % shown,
    )
    checks.equal(text(app.banner), "", "选中以后提示清掉了")
    checks.check("（句柄 %d）" % handle in text(mouse.target_label), "第二页的“目标窗口”跟着显示这个窗口")

    # ---- 区域选项随后端变化 ----
    for label, areas, default_area in (
        ("Win32 PrintWindow", ("整个窗口", "客户区"), "整个窗口"),
        ("屏幕区域", ("整个窗口", "客户区"), "整个窗口"),
        ("Pillow 窗口截图", ("客户区",), "客户区"),
    ):
        choose(page.backend_box, label)
        checks.equal((values(page.area_box), page.area_box.get()), (areas, default_area), "%s：区域的选项和默认项" % label)

    # ---- 没有模板时不能开始 ----
    page.start()
    checks.check(any(item == "showwarning：没有可用的模板" for item in dialogs), "没有模板时弹出“没有可用的模板”（被自检接住）")
    checks.check(text(app.banner) == "没有可用的模板，无法开始识别" and color(app.banner) == ERROR_COLOR, "横幅用红色说明没有模板")
    checks.equal(page.service.state, State.STOPPED, "识别没有启动")

    # ---- 预览捕获 ----
    # 桌面的合成是异步的：刚建的窗口第一次截可能是空白，和原来一样提示“疑似黑屏或空帧”；等到四个色块出来。
    choose(page.backend_box, "Win32 PrintWindow")
    coloured = False
    for _attempt in range(8):
        page.preview_capture()
        wait_until(root, lambda: not page._preview_busy, 10.0)
        coloured = _has_quadrants(np.asarray(page.canvas._image), smoke._sample_points(width, height), smoke.QUADRANT_BGR)
        if coloured:
            break
        pump(root, 0.3)
    checks.check(coloured and page.canvas.image_size == (width, height), "预览捕获（整个窗口）：画面是测试窗口的四个色块，尺寸 %dx%d" % (width, height))
    checks.equal(text(page.view_label), "捕获预览 · Win32 PrintWindow/整个窗口 · %dx%d" % (width, height), "画面上方写着预览、后端、区域和尺寸")
    checks.equal(text(app.banner), "捕获成功: %dx%d（Win32 PrintWindow/整个窗口）" % (width, height), "横幅报告捕获成功")
    checks.check(enabled(page.preview_button), "预览完成以后“预览捕获”又能点了")
    choose(page.area_box, "客户区")
    page.preview_capture()
    wait_until(root, lambda: not page._preview_busy, 10.0)
    checks.check(_has_quadrants(np.asarray(page.canvas._image), smoke._sample_points(width, height), smoke.QUADRANT_BGR), "预览捕获（客户区）：画面里是测试窗口的四个色块")
    choose(page.backend_box, "Pillow 窗口截图")
    page.preview_capture()
    done = wait_until(root, lambda: not page._preview_busy, 10.0)
    checks.check(
        done and text(app.banner).startswith("操作失败:") and color(app.banner) == ERROR_COLOR,
        "测试窗口在桌面范围外：Pillow 窗口截图失败，横幅用红色说明原因",
    )
    checks.check(enabled(page.preview_button), "失败以后“预览捕获”又能点了")

    # ---- 建一张模板，开始识别 ----
    frame = np.array(page.canvas._image)
    page.store.create_category("四色十字", category_id="cross")
    page.store.add_template(frame[centre_y - 20:centre_y + 20, centre_x - 20:centre_x + 20], "cross", source_size=(width, height), bbox=(centre_x - 20, centre_y - 20, 40, 40))
    page._on_templates_changed()
    checks.equal(text(page.template_label), "模板库: 1 张可用模板 / 1 个类别", "模板库那一行跟着变")
    choose(page.backend_box, "Win32 PrintWindow")
    choose(page.area_box, "客户区")
    page.start()
    checks.equal(page.service.state, State.RUNNING, "开始识别")
    checks.equal(text(app.banner), "识别中", "横幅写着“识别中”")
    running = wait_until(root, lambda: page.service.stats().last_frame_sequence >= 3 and len(page.results_tree.get_children()) > 0, 10.0)
    stats = page.service.stats()
    checks.check(running, "识别在跑（已处理 %d 帧，识别出 %d 个目标）" % (stats.processed, stats.detection_count))
    rows = page.results_tree.get_children()
    best = page.results_tree.item(rows[0], "values") if rows else ()
    checks.check(
        len(best) == 5 and best[0] == "四色十字 [cross]" and best[2] == "%d, %d, 40x40" % (centre_x - 20, centre_y - 20)
        and best[3] == "%d, %d" % (centre_x, centre_y),
        "检测结果表的第一行：类别、相似度、框、中心点（%s）" % (best,),
    )
    checks.check(len(best) == 5 and float(best[1]) >= 0.99, "四色十字的相似度接近 1（%s）" % (best[1] if len(best) == 5 else "-"))
    # 识别一直在跑，帧号随时在变：这些地方只核对格式和不变的几项。
    checks.equal(len(page.canvas._overlay_specs), len(rows), "画面上画的检测框和结果表的行数一样多（%d）" % len(rows))
    checks.check(
        re.fullmatch(r"帧 \d+ · %dx%d · %d 个目标 · 识别 [\d.]+ms" % (width, height, len(rows)), text(page.view_label)) is not None,
        "画面上方写着帧号、尺寸、目标数和识别耗时：%s" % text(page.view_label),
    )
    checks.check(
        re.match(r"识别中   \|   模板 1   \|   帧 \d+   \|   间隔 250ms（实测 [\d.]+ ms）   \|   识别 [\d.]+ ms   \|   帧龄 [\d.]+ ms   \|   丢弃 \d+   \|   拒绝 \d+   \|   命中 \d+", text(app.status_bar)) is not None,
        "状态栏：%s" % text(app.status_bar)[:70],
    )
    pump(root, 0.05)  # 指标是轮询的时候才刷新；识别在跑，帧号只核对是个不小于已处理数的正整数
    metrics = page.metrics
    frame_label = text(metrics["帧序号"])
    checks.check(
        (text(metrics["状态"]), text(metrics["模板"]), text(metrics["画面尺寸"])) == ("识别中", "1", "(%d, %d)" % (width, height)) and frame_label.isdigit() and int(frame_label) >= 1,
        "指标：状态、模板、帧序号（%s）、画面尺寸" % frame_label,
    )
    checks.equal((text(metrics["配置间隔"]), text(metrics["命中数"])), ("250 ms", str(len(rows))), "指标：配置间隔、命中数")
    checks.check(text(metrics["进程创建时间"]) != "-", "指标：进程创建时间（%s）" % text(metrics["进程创建时间"]))
    checks.check(
        all(not enabled(widget) for widget in (page.backend_box, page.area_box, page.settings_button, page.annotate_button, page.start_button))
        and all(enabled(widget) for widget in (page.stop_button, page.freeze_button)),
        "识别进行中：后端、区域、设置、捕获并标注、开始不能动；停止和标注最新帧能点",
    )
    pump(root, 0.1)  # 日志是轮询的时候才进日志框
    checks.check("开始采集 hwnd=%d" % handle in app.log_text.get("1.0", "end"), "日志框里记着开始采集")

    # ---- 采样间隔：运行中可改 ----
    page.interval_entry.delete(0, "end")
    page.interval_entry.insert(0, "abc")
    page.apply_interval()
    checks.check(text(app.banner).startswith("采样间隔未修改:") and color(app.banner) == ERROR_COLOR, "采样间隔不是整数：说明没有修改")
    checks.equal(page.service.config.capture.interval_ms, 250, "间隔没有变")
    page.interval_entry.delete(0, "end")
    page.interval_entry.insert(0, "50")
    page.apply_interval()
    checks.equal(text(app.banner), "采样间隔已设为 50 毫秒：从下一个采样周期生效，并已保存", "采样间隔改成 50 毫秒")
    checks.equal(page.service.config.capture.interval_ms, 50, "服务用的是新间隔")
    quicker = wait_until(root, lambda: (page.service.stats().measured_interval_ms or 9999) < 150.0, 5.0)
    checks.check(quicker, "实测间隔跟着变短（%s）" % text(metrics["实测间隔"]))
    pump(root, 0.15)  # 等下一轮轮询把新读数写上
    checks.check("间隔 50ms（实测 " in text(app.status_bar), "状态栏里的间隔也变了：%s" % text(app.status_bar)[:60])
    saved_config = json.load(open("data/config.json", encoding="utf-8"))  # noqa: SIM115 - 自检进程马上就退出
    checks.equal(
        (saved_config["capture"]["interval_ms"], saved_config["capture"]["backend"], saved_config["capture"]["area"], saved_config["target"]["process_name"]),
        (50, "print_window", "client", own_name),
        "配置写进了 data/config.json：间隔、后端、区域、进程名",
    )

    # ---- 识别设置 ----
    threshold = page.config.recognition.default_threshold
    dialog = SettingsDialog(root, page.config, on_apply=page._apply_settings)
    dialog.withdraw()  # 不让它在屏幕上出现
    checks.equal(dialog.threshold.get(), "%g" % threshold, "设置对话框里是当前的阈值")
    dialog.threshold.delete(0, "end")
    dialog.threshold.insert(0, "abc")
    checks.check(dialog.apply() is False and "必须是数字" in text(dialog.status), "阈值不是数字：对话框里说明原因")
    checks.equal(page.config.recognition.default_threshold, threshold, "设置没有变")
    dialog.threshold.delete(0, "end")
    dialog.threshold.insert(0, "0.7")
    dialog.width.insert(0, str(width))
    dialog.height.insert(0, str(height))
    checks.check(dialog.apply() is True, "合法的设置被应用")
    checks.equal((page.config.recognition.default_threshold, page.config.capture.expected_size), (0.7, (width, height)), "阈值和预期画面尺寸生效")
    checks.equal(text(app.banner), "识别设置已应用: 对后续帧生效，并已写入配置文件", "横幅报告设置已应用")
    checks.check(not dialog.winfo_exists(), "应用以后对话框关闭")

    # ---- 标注和模板管理窗口能打开（打开就收起） ----
    page.annotate_latest()
    page._annotation.withdraw()
    checks.check(page._annotation.winfo_exists() and page._annotation.title() == "标注（冻结的最新帧）", "“标注最新帧…”打开了标注窗口")
    page._annotation.destroy()
    page.open_manager()
    page._manager.withdraw()
    checks.check(page._manager.winfo_exists(), "“模板管理…”打开了模板管理窗口")
    page._manager.destroy()
    page._manager = None

    # ---- 取点：在画面上点一下，坐标填进第二页 ----
    x, y = 37, 21
    point = (left + x, top + y)
    for zoom, name in zip(ZOOM_OPTIONS[:3], ("适应窗口", "1:1", "2x")):
        page.canvas.set_zoom(zoom[1])
        pump(root, 0.1)
        canvas_x, canvas_y = (round(value) for value in page.image_point_on_canvas(x, y))
        page.canvas.canvas.event_generate("<Motion>", x=canvas_x, y=canvas_y)
        checks.check(text(app.status_bar).endswith("   |   鼠标 (%d, %d)" % (x, y)), "%s：鼠标停在画面上时，状态栏末尾显示画面坐标" % name)
        page.canvas.canvas.event_generate("<Button-1>", x=canvas_x, y=canvas_y)
        checks.equal((mouse.x_entry.get(), mouse.y_entry.get()), (str(x), str(y)), "%s：在画面上点 (%d, %d)，第二页填入的是画面坐标" % (name, x, y))
        checks.equal(mouse.screen_point(), point, "%s：换算出的屏幕坐标是对的" % name)
        checks.equal(app.current_mapping().to_screen(x, y), point, "%s：主窗口的换算给出同一个屏幕坐标" % name)
    checks.check("鼠标控制" in text(app.banner) and app.tabs.index(app.tabs.select()) == 0, "取点后提示已填入第二页，页面没有跳走")
    checks.check("取点: 画面坐标 (37, 21)" in app.log_text.get("1.0", "end"), "取点记进了日志")
    page.canvas.set_zoom(1.0)
    pump(root, 0.1)
    canvas_x, canvas_y = (round(value) for value in page.image_point_on_canvas(width + 10, height + 10))
    page.canvas.canvas.event_generate("<Motion>", x=canvas_x, y=canvas_y)
    checks.check("鼠标 (" not in text(app.status_bar), "鼠标移到画面外面：不再显示坐标")
    page.canvas.canvas.event_generate("<Leave>")
    checks.check("鼠标 (" not in text(app.status_bar), "鼠标离开画布：不再显示坐标")

    # ---- 第二页：两种坐标系 ----
    mouse.system_box.current(ABSOLUTE)
    mouse.system_box.event_generate("<<ComboboxSelected>>")
    checks.equal((mouse.x_entry.get(), mouse.y_entry.get()), (str(point[0]), str(point[1])), "切到“屏幕绝对坐标”：填的是同一个点的屏幕坐标")
    checks.equal(mouse.screen_point(), point, "“屏幕绝对坐标”下不再换算")
    mouse.fill_point(x, y, *point)
    checks.equal((mouse.x_entry.get(), mouse.y_entry.get()), (str(point[0]), str(point[1])), "“屏幕绝对坐标”下取点填的是屏幕坐标")
    cursor = win32util.cursor_pos()
    mouse.take_cursor()
    checks.equal(mouse.screen_point(), cursor, "“取当前鼠标位置”填的是光标位置")
    mouse._fill(*point)
    mouse.system_box.current(RELATIVE)
    mouse.system_box.event_generate("<<ComboboxSelected>>")
    checks.equal((mouse.x_entry.get(), mouse.y_entry.get()), (str(x), str(y)), "切回“相对目标窗口”：还是同一个点的画面坐标")

    # ---- 输入不对 ----
    mouse.x_entry.delete(0, "end")
    mouse.x_entry.insert(0, "abc")
    pump(root, 0.05)
    error = checks.raises(mouse.screen_point, ValueError, "X 不是整数时报错")
    checks.check(error is not None and str(error) in text(mouse.screen_label), "第二页上直接显示这句说明")
    checks.equal(color(mouse.screen_label), ERROR_COLOR, "这句说明是红色的")
    for entry in (mouse.x_entry, mouse.y_entry):
        entry.delete(0, "end")
    pump(root, 0.05)
    checks.equal(color(mouse.screen_label), HINT_COLOR, "还没填的时候是灰色提示，不算错")
    mouse._fill(x, y)

    # ---- 停下识别，截界面自己看布局：画面上留着最后一帧、检测框和结果表 ----
    page.stop()
    checks.equal((page.service.state, text(app.banner)), (State.STOPPED, "识别已停止"), "停止识别")
    pump(root, 0.3)
    checks.check("线程未退出" not in text(app.banner), "停止时线程都按时退出了（%s）" % text(app.banner)[:50])
    checks.check(enabled(page.backend_box) and enabled(page.start_button) and not enabled(page.stop_button), "停止以后后端又能改，“开始识别”能点，“停止”是灰的")
    checks.check(enabled(page.freeze_button), "停了以后手里还有最新一帧，“标注最新帧…”仍然能点")
    page.canvas.set_zoom(None)
    pump(root, 0.3)
    save_own_window(checks, app, "workbench-selftest.png", capture_page=True, smoke=smoke)
    app.tabs.select(1)
    pump(root, 0.3)
    save_own_window(checks, app, "workbench-selftest-mouse.png", capture_page=False, smoke=None)
    app.tabs.select(0)
    pump(root, 0.2)

    # ---- 目标窗口关掉：提示重新选择，按钮变成“继续识别” ----
    page.start()
    checks.equal(page.service.state, State.RUNNING, "再次开始识别")
    wait_until(root, lambda: page.service.stats().last_frame_sequence >= 1, 10.0)
    count = len(dialogs)
    window.close()
    lost = wait_until(root, lambda: page.service.state is State.WINDOW_LOST and len(dialogs) > count, 10.0)
    checks.check(lost and dialogs[-1] == "showwarning：目标窗口已失效", "目标窗口关掉：弹出“目标窗口已失效”（被自检接住）")
    checks.check(page.selected is None and page.window_box.get() == "", "选择被取消，下拉框里的选择去掉了")
    checks.equal(values(page.window_box), (), "这个进程已经没有别的窗口，下拉框里没有候选")
    # 轮询里“窗口失效”的提示和“采集已暂停”的状态消息谁后到由线程时序决定，两句话都算对。
    checks.check(color(app.banner) == ERROR_COLOR and "重新选择" in text(app.banner), "横幅用红色说明要重新选择目标窗口：%s" % text(app.banner)[-40:])
    checks.equal((text(page.start_button), state_of(page.start_button)), ("继续识别", "normal"), "按钮变成能点的“继续识别”")
    checks.equal(text(page.metrics["状态"]), "目标窗口已失效，等待重新选择", "指标里的状态")
    checks.check(text(app.status_bar).startswith("目标窗口已失效，等待重新选择   |   模板 1"), "状态栏：%s" % text(app.status_bar)[:60])
    page.start()
    checks.check("请先在“窗口”下拉框中选择目标窗口" in text(app.banner), "没重新选窗口就点“继续识别”：只给出提示")
    page.stop()
    checks.equal((page.service.state, text(page.start_button), state_of(page.start_button)), (State.STOPPED, "开始识别", "normal"), "停止以后按钮变回“开始识别”")

    # ---- 没有目标窗口时 ----
    error = checks.raises(mouse.screen_point, ValueError, "没有目标窗口时，相对坐标报错")
    checks.check(error is not None and "窗口获取" in str(error), "提示里说了去哪一页选")
    checks.check("还没有选择" in text(mouse.target_label), "第二页的“目标窗口”跟着变成没有选择")

    # ---- 日志级别和清空 ----
    choose(app.log_level_box, "DEBUG")
    checks.check(logging.getLogger("screenshot_recognition").level == logging.DEBUG, "日志级别切到 DEBUG")
    choose(app.log_level_box, "INFO")
    checks.check(logging.getLogger("screenshot_recognition").level == logging.INFO, "日志级别切回 INFO")
    pump(root, 0.1)  # 日志是轮询的时候才进日志框
    checks.check("日志级别已切换为 DEBUG" in app.log_text.get("1.0", "end"), "切换级别这件事记进了日志框")
    app.clear_log()
    checks.equal(app.log_text.get("1.0", "end").strip(), "", "“清空”把日志框清掉了")
    checks.check(os.path.exists(os.path.join("data", "logs", "app.log")), "日志文件写在 data\\logs\\app.log")

    # ---- 第二页：启用、全部松开、停用。组件没有按下过任何键，这一段不产生输入事件。----
    actions = list(mouse.action_buttons.values()) + [mouse.release_button]
    checks.check(all(not enabled(button) for button in actions), "没启用时动作按钮都是灰的")
    checks.equal(app.controller.Armed, False, "组件刚建好时没有启用")
    mouse.click()  # 没启用：只提示，不调用组件的动作
    checks.check("先点“启用模拟输入”" in text(app.banner), "没启用就点动作，只给出提示")
    checks.equal(app.controller.Armed, False, "没启用就点动作，组件没有被启用")
    checks.check(mouse.arm(), "启用模拟输入")
    checks.equal(app.controller.Armed, True, "组件报告已启用")
    checks.check(all(enabled(button) for button in actions), "启用以后动作按钮能点")
    checks.check(color(mouse.arm_label) == ARMED_COLOR and "已启用" in text(mouse.arm_label), "启用后有红色的“已启用”提示")
    checks.equal(text(mouse.arm_button), "停用模拟输入", "按钮变成“停用模拟输入”")
    checks.check(text(app.status_bar).endswith("模拟输入 已启用"), "状态栏末尾标出模拟输入已启用")
    cursor = win32util.cursor_pos()
    mouse.release_all()
    pump(root, 0.1)  # 日志是轮询的时候才进日志框
    checks.check("全部松开：完成" in app.log_text.get("1.0", "end"), "“全部松开”记进了日志")
    checks.check(win32util.cursor_pos() == cursor, "“全部松开”没有移动鼠标")
    checks.check(mouse.disarm(), "停用模拟输入")
    checks.equal(app.controller.Armed, False, "组件报告已停用")
    checks.equal(app.controller.ReleaseConfirmed, True, "组件确认没有按着不放的键")
    checks.check(all(not enabled(button) for button in actions), "停用以后按钮又变灰")
    checks.check(not text(app.status_bar).endswith("模拟输入 已启用"), "状态栏里不再标模拟输入")


def state_of(widget) -> str:
    return str(widget.cget("state"))


def _has_quadrants(image, points, colours) -> bool:
    return all(tuple(int(channel) for channel in image[y, x]) == colour for (x, y), colour in zip(points, colours))


def save_own_window(checks: Checks, app, name: str, capture_page: bool, smoke) -> None:
    """用窗口获取组件把界面自己截下来。也顺带核对组件在界面线程上能正常工作。

    界面没画出来时截到的是整帧空白，所以要看到该有的颜色都在才算数。窗口压在最底层又完全透明，
    局部重画不一定都画出来，所以先整体重画，再连续截到两张一样的（画面稳定了）为止。
    """
    hwnd = win32util.root_window(app.root.winfo_id())
    canvas = light = 0.0
    quadrants = (0.0,) * 4
    image = previous = None
    stable = False
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        win32util.redraw_now(hwnd)
        pump(app.root, 0.15)
        frame = capture_window(hwnd, "print_window", "window", expected_pid=os.getpid())
        image, previous = Image.fromarray(np.ascontiguousarray(frame[:, :, ::-1])), image
        canvas, light = content_stats(image)
        quadrants = tuple(colour_share(image, rgb) for rgb in smoke.QUADRANT_COLORS) if smoke is not None else quadrants
        if _painted(canvas, light, quadrants, capture_page) and previous is not None and previous.tobytes() == image.tobytes():
            stable = True
            break
    painted = _painted(canvas, light, quadrants, capture_page)
    checks.check(
        painted and stable and image is not None and image.size == app.size,
        "截到了画好的界面：%s（%s，浅色占 %.0f%%，四个色块各占 %s，画面%s稳定）" % (
            name,
            "%d×%d" % image.size if image is not None and image.size == app.size else "尺寸 %r 不对" % (image.size if image is not None else None,),
            light * 100,
            "/".join("%.0f%%" % (share * 100) for share in quadrants),
            "" if stable else "没有",
        ),
    )
    if painted and image is not None:
        os.makedirs(OUTPUT_DIRECTORY, exist_ok=True)
        image.save(os.path.join(OUTPUT_DIRECTORY, name))


def _painted(canvas: float, light: float, quadrants: tuple[float, ...], capture_page: bool) -> bool:
    if capture_page:
        # 上面是浅色的控件；画面里显示着测试窗口的四个色块（适应窗口下它占满画布，画布色反而很少）。
        return light >= 0.25 and all(share >= 0.03 for share in quadrants)
    return light >= 0.60 and canvas < 0.05  # 第二页没有画布，几乎全是浅色的
