"""自检：python workbench\\workbench.py --selftest

界面显示在屏幕里，但肉眼看不出（不透明度 1/255）、点击穿透、压在别的窗口后面、不抢焦点：看不见它，也点不到它，
正在用的窗口不受影响。（Tk 的窗口只有真的在屏幕内才把内容画出来，放在屏幕外截不到东西。）
检查两页能建出来、窗口列表有内容、画面能显示出来、在画面上取点填进第二页的坐标是对的、两种坐标系换算正确、
没启用时按钮是灰的。

自检不发送任何鼠标输入：输入组件在没有按下过东西时，Arm、ReleaseAll、Disarm 都不产生输入事件
（见 components/input-controller/src/sendinput_backend.cpp 的 mouseButton）。

结束时用窗口获取组件把界面自己截成两张图，放在 build\\workbench-selftest*.png，用来看布局。
"""

from __future__ import annotations

import importlib.util
import os
import time
import traceback

from PIL import Image

import comhost
import coordinates
from mouse_page import ABSOLUTE, RELATIVE
import win32util

OUTPUT_DIRECTORY = os.path.join(comhost.REPOSITORY, "build")
SMOKE_TEST = os.path.join(comhost.COMPONENTS, "window-capture", "tests", "python_smoke.py")
ERROR_COLOR = "#b00020"
ARMED_COLOR = "#b00020"
HINT_COLOR = "#666666"
CANVAS_COLOR = (0x10, 0x14, 0x18)  # 第一页画布的颜色
ALPHA = 1 / 255  # 自检窗口的不透明度：肉眼看不出。（不透明度是 0 的分层窗口在有些机器上可能被系统跳过合成。）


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


def load_smoke_module():
    """借用窗口获取冒烟测试里的四色测试窗口（按路径加载，那个模块导入时没有副作用）。"""
    spec = importlib.util.spec_from_file_location("testbox_window_capture_smoke", SMOKE_TEST)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def to_image(frame) -> Image.Image:
    return Image.frombuffer("RGB", (frame.Width, frame.Height), frame.Pixels, "raw", "BGR", frame.Stride, 1)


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


def run(app) -> int:
    """入口：workbench.run 在建好主窗口以后调用。返回进程退出码。"""
    checks = Checks()
    problems: list[str] = []
    original = app.root.report_callback_exception

    def record(exc_type, exc_value, exc_tb) -> None:
        problems.append("".join(traceback.format_exception_only(exc_type, exc_value)).strip())
        original(exc_type, exc_value, exc_tb)

    app.root.report_callback_exception = record
    smoke = window = None
    try:
        smoke = load_smoke_module()
        check_coordinates(checks)
        show_invisible(app, checks)
        left, top, right, bottom = win32util.desktop_rect()
        window = smoke.TestWindow(right + 100, bottom + 100, "TestBox selftest target", in_taskbar=True)
        check_pages(checks, app, smoke, window)
    except Exception:  # noqa: BLE001 - 自检自己出错也要走到收尾，把窗口关掉
        checks.failures.append("自检自己出错了：\n" + traceback.format_exc())
        traceback.print_exc()
    finally:
        if window is not None and window.handle:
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
    fit = coordinates.compute_layout((400, 200), (800, 600), None)
    checks.equal(fit.scale, 2.0, "适应窗口：按较小的方向放大")
    checks.equal(fit.display_size, (800, 400), "适应窗口：显示尺寸")
    checks.equal(fit.offset, (0, 100), "适应窗口：居中")
    checks.equal(fit.canvas_to_image(*fit.image_to_canvas(123, 45)), (123, 45), "适应窗口：画面和画布来回换算不变")
    checks.equal(coordinates.compute_layout((10, 10), (800, 600), None).scale, coordinates.MAX_FIT_SCALE, "小图最多放大 8 倍")
    actual = coordinates.compute_layout((1200, 900), (800, 600), 1.0)
    checks.equal((actual.scale, actual.offset, actual.display_size), (1.0, (0, 0), (1200, 900)), "1:1：从原点开始，超出部分滚动")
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
    pump(root, 0.1)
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


def check_pages(checks: Checks, app, smoke, window) -> None:
    root = app.root
    page, mouse = app.capture_page, app.mouse_page
    handle = window.handle
    client = win32util.client_rect(handle)
    own_pid = os.getpid()

    checks.check(app.capture is not None and app.controller is not None, "两个组件都加载了")
    if app.capture is None or app.controller is None:
        return

    # ---- 第一页：选窗口 ----
    checks.check(len(page._processes) > 0, "进程列表有内容（%d 个进程）" % len(page._processes))
    checks.check(page.select_window(handle), "按句柄选中测试窗口")
    own = [name for pid, name in page._processes if pid == own_pid]
    checks.equal(app.target and app.target["handle"], handle, "目标窗口记下了句柄")
    checks.equal(page.process_box.get(), "%s (%d)" % (own[0], own_pid) if own else None, "进程下拉框选中的是本进程")
    checks.check(page.start_button.instate(["!disabled"]), "选了目标窗口以后“开始”能点")
    checks.check(page.shot_button.instate(["!disabled"]) and page.save_button.instate(["disabled"]), "“截一张”能点，“保存”在拿到画面前是灰的")

    # ---- 第一页：连续截图 ----
    checks.check(page.start(), "开始截图")
    checks.check(page.start_button.cget("text") == "停止" and page.shot_button.instate(["disabled"]), "截图进行中按钮变成“停止”，“截一张”是灰的")
    updated = wait_until(root, lambda: page.shown_frames >= 2, 10.0)
    checks.check(updated and page.capturing, "画面连续更新（10 秒内至少 2 帧，实际 %d 帧）" % page.shown_frames)
    frame = page.frame
    if frame is not None:
        size = (smoke.TestWindow.WIDTH, smoke.TestWindow.HEIGHT)
        checks.equal((frame.width, frame.height), size, "画面尺寸等于测试窗口的客户区")
        checks.equal(frame.rect, client, "帧记下的屏幕位置等于测试窗口客户区的位置")
        checks.equal(frame.stride, (frame.width * 3 + 3) // 4 * 4, "每行按 4 字节补齐")
        checks.equal((frame.backend, frame.area), ("print_window", "client"), "帧里记着用的后端和区域")
        # 桌面的合成是异步的：刚显示的窗口可能先截到空白，等四个色块都出来。
        points = smoke._sample_points(*size)
        coloured = wait_until(
            root, lambda: page.image is not None and _has_quadrants(page.image, points, smoke.QUADRANT_COLORS), 5.0
        )
        checks.check(coloured, "画面里是测试窗口的四个色块")
    checks.check(page.save_button.instate(["!disabled"]), "拿到画面以后“保存当前画面”能点")

    # ---- 取点：在画面上点一下，坐标填进第二页 ----
    x, y = 37, 21
    point = (client[0] + x, client[1] + y)
    for index, name in ((1, "1:1"), (2, "2x")):
        page.zoom_box.current(index)
        page.render()
        canvas_x, canvas_y = page.point_on_canvas(x, y)
        page.canvas.event_generate("<Motion>", x=canvas_x, y=canvas_y)
        checks.check(
            "窗口坐标 (%d, %d)" % (x, y) in page.info_label.cget("text"),
            "%s：鼠标停在画面上时显示窗口坐标" % name,
        )
        page.canvas.event_generate("<Button-1>", x=canvas_x, y=canvas_y)
        checks.equal(
            (mouse.x_entry.get(), mouse.y_entry.get()),
            (str(x), str(y)),
            "%s：在画面上点 (%d, %d)，第二页填入的是画面坐标" % (name, x, y),
        )
        checks.equal(mouse.screen_point(), point, "%s：换算出的屏幕坐标是对的" % name)
    checks.check("鼠标控制" in app.banner_label.cget("text") and app.tabs.index(app.tabs.select()) == 0, "取点后提示已填入第二页，页面没有跳走")

    # ---- 两种坐标系 ----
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

    # ---- 输入不对、没有目标窗口 ----
    mouse.x_entry.delete(0, "end")
    mouse.x_entry.insert(0, "abc")
    pump(root, 0.05)
    error = checks.raises(mouse.screen_point, ValueError, "X 不是整数时报错")
    checks.check(error is not None and str(error) in mouse.screen_label.cget("text"), "第二页上直接显示这句说明")
    checks.equal(color(mouse.screen_label), ERROR_COLOR, "这句说明是红色的")
    for entry in (mouse.x_entry, mouse.y_entry):
        entry.delete(0, "end")
    pump(root, 0.05)
    checks.equal(color(mouse.screen_label), HINT_COLOR, "还没填的时候是灰色提示，不算错")
    page.stop()
    app.clear_target()
    mouse._fill(x, y)
    error = checks.raises(mouse.screen_point, ValueError, "没有目标窗口时，相对坐标报错")
    checks.check(error is not None and "窗口获取" in str(error), "提示里说了去哪一页选")
    checks.check(not page.start(), "没有目标窗口时“开始”不会启动")
    checks.equal(color(app.banner_label), ERROR_COLOR, "横幅是红色的错误提示")
    checks.check(page.start_button.instate(["disabled"]), "“开始”是灰的")

    # ---- 第二页：启用、全部松开、停用。组件没有按下过任何键，这一段不产生输入事件。----
    actions = list(mouse.action_buttons.values()) + [mouse.release_button]
    checks.check(all(button.instate(["disabled"]) for button in actions), "没启用时动作按钮都是灰的")
    checks.equal(app.controller.Armed, False, "组件刚建好时没有启用")
    mouse.click()  # 没启用：只提示，不调用组件的动作
    checks.check("先点“启用模拟输入”" in app.banner_label.cget("text"), "没启用就点动作，只给出提示")
    checks.equal(app.controller.Armed, False, "没启用就点动作，组件没有被启用")
    checks.check(mouse.arm(), "启用模拟输入")
    checks.equal(app.controller.Armed, True, "组件报告已启用")
    checks.check(all(button.instate(["!disabled"]) for button in actions), "启用以后动作按钮能点")
    checks.check(color(mouse.arm_label) == ARMED_COLOR and "已启用" in mouse.arm_label.cget("text"), "启用后有红色的“已启用”提示")
    checks.equal(mouse.arm_button.cget("text"), "停用模拟输入", "按钮变成“停用模拟输入”")
    checks.check("模拟输入：已启用" in app.status_label.cget("text"), "状态栏写着模拟输入已启用")
    cursor = win32util.cursor_pos()
    mouse.release_all()
    checks.check("全部松开" in app.log_text.get("1.0", "end"), "“全部松开”记进了日志")
    checks.check(win32util.cursor_pos() == cursor, "“全部松开”没有移动鼠标")
    checks.check(mouse.disarm(), "停用模拟输入")
    checks.equal(app.controller.Armed, False, "组件报告已停用")
    checks.equal(app.controller.ReleaseConfirmed, True, "组件确认没有按着不放的键")
    checks.check(all(button.instate(["disabled"]) for button in actions), "停用以后按钮又变灰")

    # ---- 截界面自己，看布局 ----
    checks.check(page.select_window(handle), "重新选中测试窗口")
    shown = page.shown_frames
    checks.check(page.shot_once(), "截一张")
    checks.check(wait_until(root, lambda: page.shown_frames > shown, 10.0), "“截一张”拿到了新的一帧")
    page.zoom_box.current(0)  # 适应窗口
    page.render()
    pump(root, 0.3)
    checks.check(page.shot_button.instate(["!disabled"]) and page.save_button.instate(["!disabled"]), "截到画面以后“截一张”和“保存”都能点")
    save_own_window(checks, app, "workbench-selftest.png", capture_page=True)
    app.tabs.select(1)
    mouse._fill(x, y)
    pump(root, 0.3)
    save_own_window(checks, app, "workbench-selftest-mouse.png", capture_page=False)
    app.tabs.select(0)
    pump(root, 0.2)

    # ---- 目标窗口关掉：截图自动停下，两页都按没有目标处理 ----
    checks.check(page.start(), "再次开始截图")
    window.close()
    stopped = wait_until(root, lambda: not page.capturing, 10.0)
    checks.check(stopped, "目标窗口关掉后截图自动停下")
    checks.check(
        color(app.banner_label) == ERROR_COLOR and "失败" in app.banner_label.cget("text"),
        "横幅用红色说明了失败：%s" % app.banner_label.cget("text"),
    )
    checks.check(app.target is None and page.window_box.get() == "", "目标被取消，下拉框里的选择去掉了")
    checks.check(page.start_button.instate(["disabled"]) and page.start_button.cget("text") == "开始", "按钮变回灰色的“开始”")


def _has_quadrants(image, points, colours) -> bool:
    return all(image.getpixel(point) == colour for point, colour in zip(points, colours))


def save_own_window(checks: Checks, app, name: str, capture_page: bool) -> None:
    """用窗口获取组件把界面自己截下来。也顺带核对组件在界面线程上能正常工作。

    界面没画出来时截到的是整帧空白，所以要看到画布色和浅色区域都在才算数。窗口压在最底层又完全透明，
    局部重画不一定都画出来，所以先整体重画，再连续截到两张一样的（画面稳定了）为止。
    """
    hwnd = win32util.root_window(app.root.winfo_id())
    canvas = light = 0.0
    image = previous = None
    stable = False
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        win32util.redraw_now(hwnd)
        pump(app.root, 0.15)
        frame = app.com_call("截取界面", app.capture.Capture, hwnd, "print_window", "window", os.getpid(), True)
        image, previous = to_image(frame), image
        canvas, light = content_stats(image)
        if _painted(canvas, light, capture_page) and previous is not None and previous.tobytes() == image.tobytes():
            stable = True
            break
    painted = _painted(canvas, light, capture_page)
    checks.check(
        painted and stable and image.size == app.size,
        "截到了画好的界面：%s（%s，画布色占 %.0f%%，浅色占 %.0f%%，画面%s稳定）" % (
            name, "%d×%d" % image.size if image.size == app.size else "尺寸 %r 不对" % (image.size,), canvas * 100, light * 100,
            "" if stable else "没有"),
    )
    if painted:
        os.makedirs(OUTPUT_DIRECTORY, exist_ok=True)
        image.save(os.path.join(OUTPUT_DIRECTORY, name))


def _painted(canvas: float, light: float, capture_page: bool) -> bool:
    if capture_page:
        return canvas >= 0.15 and light >= 0.25  # 上面是浅色的控件；画布是深色的，中间还显示着测试窗口的彩色画面
    return light >= 0.60 and canvas < 0.05  # 第二页没有画布，几乎全是浅色的
