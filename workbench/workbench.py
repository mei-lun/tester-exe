"""TestBox 工作台：双击仓库根目录的 start.cmd 打开的界面。

第一页“窗口获取”把截到的窗口画面显示出来，第二页“鼠标控制”输入坐标去模拟鼠标。
两个 COM 组件都归主窗口（AppWindow）管：对象建在界面线程上，截图在后台线程里做（见 capture_worker）。

用法：
    python workbench.py                 打开界面
    python workbench.py --selftest      自检，见 selftest.py
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
import traceback
import tkinter as tk
from tkinter import ttk

TITLE = "TestBox 工作台"
POLL_INTERVAL_MS = 50  # 界面线程来看后台截图结果的间隔
HEADING_FONT = ("Microsoft YaHei UI", 10, "bold")
LOG_FONT = ("Consolas", 9)
DEFAULT_SIZE = (1240, 860)  # 96 DPI 下的像素，按屏幕缩放放大
MIN_SIZE = (1000, 660)
BANNER_COLORS = {"info": "#1a7f37", "warning": "#b36200", "error": "#b00020", "armed": "#b00020"}
HINT_COLOR = "#666666"
LOG_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "build", "workbench.log")


def write_log(text: str) -> None:
    """写到 build\\workbench.log。用 pythonw 启动时没有控制台，出错了只能从这里看。写不进去也不影响程序。"""
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write(time.strftime("[%Y-%m-%d %H:%M:%S] "))
            handle.write(text if text.endswith("\n") else text + "\n")
    except OSError:
        pass


def show_message_box(text: str) -> None:
    """系统的消息框：不依赖 Tk，Tk 自己起不来的时候也能用。"""
    ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x00000010)  # MB_ICONERROR


try:
    import pythoncom

    import comhost
    import win32util
    from capture_page import CapturePage
    from capture_worker import CaptureWorker
    from coordinates import mapping_for
    from mouse_page import MousePage
except ImportError:  # 缺 Tkinter，或者缺 pywin32、Pillow。用 pythonw 启动时没有控制台，只能弹窗说明。
    details = traceback.format_exc()
    write_log(details)
    show_message_box(
        "程序启动失败：这个 Python 缺少需要的模块。\n\n%s\n\n"
        "双击仓库根目录的 start.cmd 会自动安装缺的包。\n"
        "如果设置了 TESTBOX_PYTHON，请确认那个 Python 装了 Tkinter、pywin32 和 Pillow。\n\n详细信息写在：\n%s"
        % (details.strip().splitlines()[-1], LOG_FILE)
    )
    sys.exit(1)


def window_metrics(root: tk.Tk) -> tuple[int, int, int, int, int, int]:
    """(宽, 高, 最小宽, 最小高, x, y)。默认尺寸按 Tk 的缩放比例放大，不超出主屏幕可用区域，摆在中间。"""
    try:
        factor = float(root.tk.call("tk", "scaling")) / (96.0 / 72.0)
    except (tk.TclError, ValueError):
        factor = 1.0
    left, top, right, bottom = win32util.work_area()
    width = min(round(DEFAULT_SIZE[0] * factor), right - left - 24)
    height = min(round(DEFAULT_SIZE[1] * factor), bottom - top - 24)
    minimum_width = min(round(MIN_SIZE[0] * factor), width)
    minimum_height = min(round(MIN_SIZE[1] * factor), height)
    return width, height, minimum_width, minimum_height, left + (right - left - width) // 2, top + (bottom - top - height) // 2


class AppWindow:
    """主窗口：两页、横幅、日志、状态栏，以及两个组件的对象和后台截图线程。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.closing = False
        self.capture = None  # TestBox.WindowCapture
        self.controller = None  # TestBox.InputController
        self.target_object = None  # 目标窗口的 IWindowTarget，只用来 Validate
        self.target: dict | None = None  # {"handle", "pid", "title"}
        self.status_label: ttk.Label | None = None
        self.capture_page: CapturePage | None = None
        self.mouse_page: MousePage | None = None
        self.worker = CaptureWorker()
        width, height, minimum_width, minimum_height, x, y = window_metrics(root)
        self.size = (width, height)
        root.title(TITLE)
        root.geometry("%dx%d+%d+%d" % (width, height, x, y))
        root.minsize(minimum_width, minimum_height)
        style = ttk.Style(root)
        style.configure("TLabelframe.Label", font=HEADING_FONT)
        self.text_color = style.lookup("TLabel", "foreground") or "#000000"
        self._build()
        self.worker.start()
        self._load_components()
        self.capture_page.component_changed()
        self.mouse_page.target_changed()
        self.update_status()
        root.after(POLL_INTERVAL_MS, self._poll)

    def _build(self) -> None:
        outer = ttk.Frame(self.root, padding=(8, 6))
        outer.pack(fill="both", expand=True)

        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill="both", expand=True)
        self.capture_page = CapturePage(self.tabs, self)
        self.mouse_page = MousePage(self.tabs, self)
        self.tabs.add(self.capture_page, text=" 窗口获取 ")
        self.tabs.add(self.mouse_page, text=" 鼠标控制 ")

        self.banner_label = ttk.Label(outer, text="", padding=(10, 2), anchor="w", justify="left")
        self.banner_label.pack(fill="x", pady=(6, 0))
        self.banner_label.bind("<Configure>", lambda event: self.banner_label.configure(wraplength=event.width))

        self.log_text = tk.Text(outer, height=6, font=LOG_FONT, wrap="word", state="disabled")
        self.log_text.pack(fill="x", pady=(4, 0))
        self.log_text.tag_configure("TIME", foreground=HINT_COLOR)
        self.log_text.tag_configure("error", foreground="#b00020")
        self.log_text.tag_configure("warning", foreground="#b36200")

        self.status_label = ttk.Label(outer, relief="sunken", padding=(6, 2), anchor="w")
        self.status_label.pack(fill="x", pady=(6, 0))

    def _load_components(self) -> None:
        # 哪个没加载成就记下来，对应的页面不能用，另一个照常。
        try:
            self.capture = comhost.capture_object()
        except comhost.ComponentError as error:
            self.fail(error.text)
        try:
            self.controller = comhost.controller_object()
        except comhost.ComponentError as error:
            self.fail(error.text)
        if self.capture is not None and self.controller is not None:
            self.log("组件已加载：%s、%s" % (comhost.CAPTURE_PROGID, comhost.INPUT_PROGID))

    # ---- 组件调用：页面都从这里走，组件没加载成时给出说明 ----

    def com_call(self, action: str, call, *args):
        if self.capture is None:
            raise comhost.ComponentError(action, None, "窗口获取组件不可用，原因见日志")
        return comhost.invoke(action, call, *args)

    def com_call_input(self, action: str, call, *args):
        if self.controller is None:
            raise comhost.ComponentError(action, None, "输入模拟组件不可用，原因见日志")
        return comhost.invoke(action, call, *args)

    # ---- 目标窗口：两页共用 ----

    def set_target(self, handle: int, pid: int, title: str) -> None:
        if self.target is not None and self.target["handle"] == handle:
            return
        self.target = {"handle": handle, "pid": pid, "title": title}
        self.target_object = None
        try:
            if self.capture is not None:
                self.target_object = self.com_call("记录目标窗口", self.capture.CreateTarget, handle, pid)
        except comhost.ComponentError as error:
            self.target = None
            self.fail(error.text)
            return
        self.log("目标窗口：%s（句柄 %d，进程 %d）" % (title or "(无标题)", handle, pid))
        self.target_changed()

    def clear_target(self) -> None:
        if self.target is None:
            return
        self.target = None
        self.target_object = None
        self.target_changed()

    def target_changed(self) -> None:
        """目标窗口换了或者没了：两页都跟着改。"""
        if self.capture_page is not None:
            self.capture_page.target_changed()
        if self.mouse_page is not None:
            self.mouse_page.target_changed()
        self.update_status()

    def validate_target(self) -> None:
        if self.target is None or self.target_object is None:
            raise ValueError("先在“窗口获取”页选择目标窗口")
        self.com_call("核对目标窗口", self.target_object.Validate)

    def current_mapping(self):
        """第一页截到的画面和屏幕之间的换算；还没有帧时按区域下拉框量目标窗口。"""
        if self.target is None:
            raise ValueError("先在“窗口获取”页选择目标窗口")
        handle = self.target["handle"]
        rect = self.capture_page.screen_rect(handle)
        size = self.capture_page.image_size() or (rect[2] - rect[0], rect[3] - rect[1])
        if size[0] <= 0 or size[1] <= 0:
            raise ValueError("目标窗口的区域是空的")
        if rect[2] - rect[0] <= 0 or rect[3] - rect[1] <= 0:  # 窗口已经关了，量出来是空的
            raise ValueError("目标窗口已经不在了，请在“窗口获取”页重新选择")
        return mapping_for(size, rect)

    def pick_point(self, x: int, y: int, screen_x: int, screen_y: int) -> None:
        """第一页的画面上点了一下：坐标填进第二页。"""
        self.mouse_page.fill_point(x, y, screen_x, screen_y)
        self.log("取点：窗口坐标 (%d, %d)，屏幕坐标 (%d, %d)" % (x, y, screen_x, screen_y))
        self.banner("已取点 (%d, %d)，填进了“鼠标控制”页的 X、Y。" % (x, y), "info")

    # ---- 横幅、日志、状态栏 ----

    def banner(self, text: str, level: str = "info") -> None:
        self.banner_label.configure(text=text, foreground=BANNER_COLORS.get(level, BANNER_COLORS["info"]))

    def log(self, text: str, level: str = "info") -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", time.strftime("%H:%M:%S "), "TIME", text + "\n", level)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        write_log(text)

    def fail(self, text: str) -> None:
        self.banner(text, "error")
        self.log(text, "error")

    def update_status(self) -> None:
        if self.status_label is None:
            return
        if self.target is None:
            target = "没有选择目标窗口"
        else:
            target = "目标窗口：%s" % (self.target["title"] or "(无标题)")
        armed = self.mouse_page.armed
        self.status_label.configure(
            text="%s  ·  模拟输入：%s" % (target, "已启用" if armed else "未启用"),
            foreground=BANNER_COLORS["armed"] if armed else self.text_color,
        )

    def callback_error(self, exc_type, exc_value, exc_tb) -> None:
        """Tk 回调里没接住的异常：记下来，界面不至于悄悄坏掉。"""
        details = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            self.fail("界面出了错：" + details.strip().splitlines()[-1])
        except tk.TclError:
            pass
        write_log(details)

    def _poll(self) -> None:
        if self.closing:
            return
        self.capture_page.poll()
        self.root.after(POLL_INTERVAL_MS, self._poll)

    def on_close(self) -> None:
        if self.closing:
            return
        self.closing = True
        self.mouse_page.close()
        self.worker.cancel()
        if self.controller is not None:
            # Shutdown 会松开还按着的鼠标键和按键，然后把组件关掉。
            try:
                comhost.invoke("关闭输入组件", self.controller.Shutdown)
            except comhost.ComponentError:
                pass
        stopped = self.worker.stop(3.0)
        self.capture = self.controller = self.target_object = None
        if not stopped:
            write_log("退出时截图线程还卡在组件里；它是后台线程，进程退出时会一起结束。")
        self.root.destroy()


def run(selftest: bool) -> int:
    win32util.enable_dpi_awareness()  # 要在建 Tk 窗口之前：否则窗口矩形和截图是两套坐标
    pythoncom.CoInitialize()
    try:
        if selftest or os.environ.get("TESTBOX_NO_ACTIVATE") == "1":
            # 这两种情况下窗口不该打扰正在用电脑的人，所以整段时间都装着“不激活”的钩子，窗口显示以前就装好：
            # Tk 第一次显示顶层窗口时会主动去抢前台（见 win32util.no_activation）。
            with win32util.no_activation():
                return show_window(selftest)
        return show_window(selftest)
    finally:
        pythoncom.CoUninitialize()


def show_window(selftest: bool) -> int:
    root: tk.Tk | None = None
    try:
        root = tk.Tk()
        if selftest:
            # 自检：窗口不要边框（Tk 给无边框窗口的外层窗口本来就不进任务栏），先不显示，
            # 等 selftest 把它设成看不见的再显示。
            root.withdraw()
            root.overrideredirect(True)
        app = AppWindow(root)
        root.protocol("WM_DELETE_WINDOW", app.on_close)
        root.report_callback_exception = app.callback_error
        if selftest:
            import selftest

            return selftest.run(app)
        root.mainloop()
        return 0
    finally:
        if root is not None:
            try:
                root.destroy()
            except tk.TclError:
                pass


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    selftest = "--selftest" in argv
    try:
        return run(selftest)
    except Exception:  # 启动失败要让人看见原因；用 pythonw 启动时没有控制台
        details = traceback.format_exc()
        write_log(details)
        if selftest and sys.stderr is not None:
            sys.stderr.write(details)
        else:
            show_message_box(
                "程序启动失败：\n\n%s\n\n详细信息写在：\n%s" % (details.strip().splitlines()[-1], LOG_FILE)
            )
        return 1


if __name__ == "__main__":
    sys.exit(main())
