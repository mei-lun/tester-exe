"""TestBox 工作台：双击仓库根目录的 start.cmd 打开的界面。

第一页“窗口获取”就是原来的截图模板识别（引擎在 screenshot_recognition/ 里，界面在 capture_page.py），
第二页调试鼠标与键盘，第三页编排状态机，第四页配置技能。各页共用横幅、日志和状态栏。

用法：
    python workbench.py                 打开界面
    python workbench.py --selftest      自检，见 selftest.py

配置、模板库和日志都放在 workbench\\data\\ 下（相对路径，见 screenshot_recognition/config.py）。
程序启动时先切到 workbench 目录，所以不管从哪里启动，数据都在同一个地方。
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import queue
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

TITLE = "TestBox 工作台"
WORKBENCH_DIR = Path(__file__).resolve().parent
POLL_INTERVAL_MS = 50  # 界面线程来看后台结果的间隔
BANNER_COLORS = {"info": "#1a7f37", "warning": "#b36200", "error": "#b00020"}
LOG_LEVELS = {"INFO": logging.INFO, "DEBUG": logging.DEBUG, "WARNING": logging.WARNING}
MAX_LOG_LINES = 2000
LOG_TRIM_LINES = 500
# 96 DPI 下的像素，按显示缩放放大：原来是 1380x920，加上顶上的分页栏。
DEFAULT_WINDOW_SIZE = (1380, 954)
MINIMUM_WINDOW_SIZE = (1100, 774)
# 程序还没起来（或者 Tk 回调里没接住的异常）时，原因写在这个文件里；正常运行后的日志在 data\\logs\\app.log。
LOG_FILE = str(WORKBENCH_DIR.parent / "build" / "workbench.log")

logger = logging.getLogger("screenshot_recognition.workbench")  # 挂在引擎的日志器下面：级别跟着“日志”框走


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
    import tkinter as tk
    from tkinter import messagebox, ttk

    import cv2  # noqa: F401 - 这三个只为缺包时能走到下面的弹窗
    import numpy  # noqa: F401
    import pythoncom
    from PIL import Image  # noqa: F401

    import comhost
    import win32util
    from capture_page import CapturePage
    from coordinates import mapping_for
    from mouse_page import MousePage
    from state_machine_page import MachinePage
    from skill_page import SkillPage
    from screenshot_recognition import __version__
    from screenshot_recognition.config import DEFAULT_CONFIG_PATH, AppConfig, ConfigError, load_config
    from screenshot_recognition.logging_setup import QueueLogHandler, set_log_level, set_package_level, setup_logging
    from screenshot_recognition.process_picker import WindowLostError, validate_window_handle
except ImportError:  # 缺 Tkinter，或者缺 pywin32、Pillow、numpy、opencv。用 pythonw 启动时没有控制台，只能弹窗说明。
    details = traceback.format_exc()
    write_log(details)
    show_message_box(
        "程序启动失败：这个 Python 缺少需要的模块。\n\n%s\n\n"
        "双击仓库根目录的 start.cmd 会自动安装缺的包。\n"
        "如果设置了 TESTBOX_PYTHON，请确认那个 Python 装了 Tkinter、pywin32、Pillow、numpy 和 opencv-python。\n\n"
        "详细信息写在：\n%s" % (details.strip().splitlines()[-1], LOG_FILE)
    )
    sys.exit(1)


def window_metrics(root: tk.Tk) -> tuple[int, int, int, int, int, int]:
    """(宽, 高, 最小宽, 最小高, x, y)。默认尺寸按 Tk 的缩放比例放大，不超出主屏幕可用区域，摆在中间。"""
    try:
        factor = max(1.0, float(root.tk.call("tk", "scaling")) / (96.0 / 72.0))
    except (tk.TclError, ValueError):
        factor = 1.0
    left, top, right, bottom = win32util.work_area()
    width = min(round(DEFAULT_WINDOW_SIZE[0] * factor), right - left - 24)
    height = min(round(DEFAULT_WINDOW_SIZE[1] * factor), bottom - top - 24)
    minimum_width = min(round(MINIMUM_WINDOW_SIZE[0] * factor), width)
    minimum_height = min(round(MINIMUM_WINDOW_SIZE[1] * factor), height)
    return width, height, minimum_width, minimum_height, left + (right - left - width) // 2, top + (bottom - top - height) // 2


class AppWindow:
    """四页工作台共用横幅、日志和状态栏。控件只在主线程访问。"""

    def __init__(
        self,
        root: tk.Tk,
        config: AppConfig,
        config_path: Path | str = DEFAULT_CONFIG_PATH,
        *,
        log_level: str = "INFO",
    ) -> None:
        self.root = root
        self.config = config
        self.config_path = Path(config_path)
        if log_level not in LOG_LEVELS:
            raise ValueError(f"未知日志级别: {log_level!r}，可选: {', '.join(LOG_LEVELS)}")
        self._log_level = log_level
        self.controller = None  # TestBox.InputController
        self.closing = False
        self.capture_page: CapturePage | None = None
        self._log_queue: queue.Queue = queue.Queue()
        self._log_handler = QueueLogHandler(self._log_queue)
        # 实际生效的级别必须与日志级别选择框一致，即使没有经过入口函数配置日志。
        set_package_level(LOG_LEVELS[log_level])
        logging.getLogger().addHandler(self._log_handler)
        self._banner_level = "info"
        self._status_text = ""

        width, height, minimum_width, minimum_height, x, y = window_metrics(root)
        self.size = (width, height)
        root.title(TITLE)
        root.geometry("%dx%d+%d+%d" % (width, height, x, y))
        root.minsize(minimum_width, minimum_height)
        self.text_color = ttk.Style(root).lookup("TLabel", "foreground") or "#000000"
        self._build()
        self._load_controller()
        self.mouse_page.target_changed()
        root.after(POLL_INTERVAL_MS, self._poll)

    def _build(self) -> None:
        # 先建两页共用的横幅、日志和状态栏：第一页构建的时候就会往横幅里写提示。
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=3)
        self.root.rowconfigure(2, weight=1)

        self.banner = ttk.Label(self.root, text="", padding=(10, 2), wraplength=1300, anchor="w", justify="left")
        self.banner.grid(row=1, column=0, sticky="ew", padx=18)
        # 提示文字随窗口宽度换行；Tk 不会自动更新 wraplength。
        self.root.bind("<Configure>", self._on_root_configure, add="+")

        log_box = ttk.LabelFrame(self.root, text="日志", padding=(8, 2))
        log_box.grid(row=2, column=0, sticky="nsew", padx=8, pady=(4, 4))
        log_tools = ttk.Frame(log_box)
        log_tools.pack(fill="x")
        ttk.Label(log_tools, text="级别").pack(side="left")
        self.log_level_box = ttk.Combobox(log_tools, state="readonly", width=8, values=list(LOG_LEVELS))
        self.log_level_box.current(list(LOG_LEVELS).index(self._log_level))
        self.log_level_box.pack(side="left", padx=(6, 10))
        self.log_level_box.bind("<<ComboboxSelected>>", lambda _event: self.change_log_level())
        ttk.Button(log_tools, text="清空", command=self.clear_log).pack(side="left")
        log_body = ttk.Frame(log_box)
        log_body.pack(fill="both", expand=True, pady=(4, 0))
        log_body.rowconfigure(0, weight=1)
        log_body.columnconfigure(0, weight=1)
        self.log_text = tk.Text(log_body, height=5, wrap="none", state="disabled", font=("Consolas", 9))
        log_scroll = ttk.Scrollbar(log_body, orient="vertical", command=self.log_text.yview)
        log_scroll_h = ttk.Scrollbar(log_body, orient="horizontal", command=self.log_text.xview)
        self.log_text.configure(yscrollcommand=log_scroll.set, xscrollcommand=log_scroll_h.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll.grid(row=0, column=1, sticky="ns")
        log_scroll_h.grid(row=1, column=0, sticky="ew")
        self.log_text.tag_configure("ERROR", foreground=BANNER_COLORS["error"])
        self.log_text.tag_configure("WARNING", foreground=BANNER_COLORS["warning"])

        self.status_bar = ttk.Label(self.root, text="", anchor="w", relief="sunken", padding=(8, 2))
        self.status_bar.grid(row=3, column=0, sticky="ew")

        # 分页栏外面留 8 像素，加上分页栏自己的边框和页面里的 8 像素边距，页面内容正好和下面的横幅对齐。
        self.mouse_page = None  # 第一页构建时会通知“目标窗口变了”，那时第二页还没有建出来
        self.tabs = ttk.Notebook(self.root)
        self.tabs.grid(row=0, column=0, sticky="nsew", padx=8, pady=(4, 0))
        self.capture_page = CapturePage(self.tabs, self, self.config, self.config_path)
        self.mouse_page = MousePage(self.tabs, self)
        self.tabs.add(self.capture_page, text=" 窗口获取 ")
        self.tabs.add(self.mouse_page, text=" 鼠标控制 ")
        self.state_page = MachinePage(self.tabs, self)
        self.skill_page = SkillPage(self.tabs, self)
        self.tabs.add(self.state_page, text=" 状态机 ")
        self.tabs.add(self.skill_page, text=" 技能配置 ")

    def _load_controller(self) -> None:
        # 输入组件加载不出来不影响第一页；第二页启用时会说明原因。
        try:
            self.controller = comhost.controller_object()
        except comhost.ComponentError as error:
            self.fail(error.text)

    # ---- 组件调用：页面都从这里走，组件没加载成时给出说明 ----

    def com_call_input(self, action: str, call, *args):
        if self.controller is None:
            raise comhost.ComponentError(action, None, "输入模拟组件不可用，原因见日志")
        return comhost.invoke(action, call, *args)

    # ---- 目标窗口：两页共用 ----

    def target_changed(self) -> None:
        """第一页选中的目标窗口换了或者没了：第二页跟着改。"""
        if self.mouse_page is not None:
            self.mouse_page.target_changed()
        if getattr(self, "state_page", None) is not None and self.state_page.active:
            self.state_page.stop()
            self.set_banner("目标窗口已改变，状态机已停止", "warning")

    def validate_target(self) -> None:
        """发鼠标输入以前再核对一次：窗口还在，而且还是原来那个进程的。"""
        selected = self.capture_page.selected
        if selected is None:
            raise ValueError("先在“窗口获取”页选择目标窗口")
        try:
            validate_window_handle(selected.hwnd, selected.pid)
        except WindowLostError as error:
            raise ValueError(f"目标窗口已经不在了：{error}。请在“窗口获取”页重新选择") from None

    def current_mapping(self):
        """第一页的画面和屏幕之间的换算；还没有画面时按目标窗口现在的矩形算。"""
        if self.capture_page.selected is None:
            raise ValueError("先在“窗口获取”页选择目标窗口")
        rect = self.capture_page.screen_rect()
        if rect is None or rect[2] - rect[0] <= 0 or rect[3] - rect[1] <= 0:  # 窗口已经关了，量出来是空的
            raise ValueError("目标窗口已经不在了，请在“窗口获取”页重新选择")
        size = self.capture_page.image_size() or (rect[2] - rect[0], rect[3] - rect[1])
        if size[0] <= 0 or size[1] <= 0:
            raise ValueError("目标窗口的区域是空的")
        return mapping_for(size, rect)

    def pick_point(self, x: int, y: int) -> None:
        """在第一页的画面上取了一个点：换算成屏幕坐标，填进第二页的 X、Y。"""
        try:
            mapping = self.current_mapping()
        except ValueError as error:
            self.fail(str(error))
            return
        screen_x, screen_y = mapping.to_screen(x, y)
        self.mouse_page.fill_point(x, y, screen_x, screen_y)
        logger.info("取点: 画面坐标 (%d, %d)，屏幕坐标 (%d, %d)", x, y, screen_x, screen_y)
        self.set_banner(f"已取点 ({x}, {y})，填进了“鼠标控制”页的 X、Y", "info")

    # ---- 横幅、日志、状态栏 ----

    def set_banner(self, text: str, level: str = "info") -> None:
        self._banner_level = level if text else "info"
        self.banner.configure(text=text, foreground=BANNER_COLORS.get(level, BANNER_COLORS["info"]))

    def set_status(self, text: str) -> None:
        """状态栏：第一页的运行指标。模拟输入启用以后在末尾标出来，红色。"""
        self._status_text = text
        armed = self.mouse_page is not None and self.mouse_page.armed
        if armed:
            text += "   |   模拟输入 已启用"
        self.status_bar.configure(text=text, foreground=BANNER_COLORS["error"] if armed else self.text_color)

    def update_status(self) -> None:
        """第二页的启用状态变了：状态栏跟着变。"""
        self.set_status(self._status_text)

    def fail(self, text: str) -> None:
        self.set_banner(text, "error")
        logger.error("%s", text)

    def callback_error(self, exc_type, exc_value, exc_tb) -> None:
        """Tk 回调里没接住的异常：记下来，界面不至于悄悄坏掉。"""
        details = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logger.error("界面回调出错:\n%s", details.rstrip())
        try:
            self.set_banner("界面出了错：" + details.strip().splitlines()[-1], "error")
        except tk.TclError:
            pass

    def _poll(self) -> None:
        if self.closing:
            return
        try:
            self.capture_page.poll()
            self.state_page.poll()
            self._drain_log()
        finally:
            if not self.closing:
                self.root.after(POLL_INTERVAL_MS, self._poll)

    def _drain_log(self) -> None:
        """把队列里的日志写入滚动文本框；只在主线程操作控件。"""
        try:
            self.log_text.configure(state="normal")
            while True:
                try:
                    level, text = self._log_queue.get_nowait()
                except queue.Empty:
                    break
                self.log_text.insert("end", text + "\n", level)
                lines = int(self.log_text.index("end-1c").split(".")[0])
                if lines > MAX_LOG_LINES:
                    self.log_text.delete("1.0", f"{LOG_TRIM_LINES + 1}.0")
            self.log_text.configure(state="disabled")
            self.log_text.see("end")
        except tk.TclError:
            pass  # 窗口正在销毁

    def change_log_level(self) -> None:
        set_log_level(LOG_LEVELS[self.log_level_box.get()])
        self._log_queue.put(("INFO", f"--- 日志级别已切换为 {self.log_level_box.get()} ---"))

    def _on_root_configure(self, event) -> None:
        if event.widget is self.root:
            self.banner.configure(wraplength=max(200, event.width - 40))

    def clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    # ---- 关闭 ----

    def on_close(self) -> None:
        """停掉识别线程、关掉输入组件，再销毁窗口；未退出的线程如实告知，不强制结束。"""
        if self.closing:
            return
        self.closing = True
        self.state_page.stop()
        self.mouse_page.close()
        stuck = self.capture_page.close()
        if self.controller is not None:
            # Shutdown 会松开还按着的鼠标键和按键，然后把组件关掉。
            try:
                comhost.invoke("关闭输入组件", self.controller.Shutdown)
            except comhost.ComponentError:
                pass
        logging.getLogger().removeHandler(self._log_handler)
        if stuck:
            messagebox.showwarning("线程未退出", f"仍有线程未在超时内退出: {', '.join(stuck)}", parent=self.root)
        self.root.destroy()


def run(selftest: bool, config_path: Path | str, log_level: str) -> int:
    win32util.enable_dpi_awareness()  # 要在建 Tk 窗口之前：否则窗口矩形和截图是两套坐标
    scratch = None
    if selftest:
        # 自检用临时目录：不碰 workbench\data 里真实的配置、模板库和日志。
        scratch = tempfile.mkdtemp(prefix="testbox-selftest-")
        os.chdir(scratch)
    else:
        os.chdir(WORKBENCH_DIR)
    try:
        try:
            config = load_config(config_path)
        except ConfigError as exc:
            message = f"配置文件 {config_path} 无效，程序未启动。\n\n{exc}\n\n请修正配置后重新启动；程序不会退回默认值。"
            write_log(f"配置无效，程序未启动:\n{exc}")
            if selftest:
                sys.stderr.write(f"配置无效，程序未启动:\n{exc}\n")
            else:
                _show_startup_error("配置无效", message)
            return 2
        log_path = setup_logging(config.logs_dir, level=LOG_LEVELS[log_level])
        logger.info(
            "%s（截图模板识别 %s）启动；DPI 感知: %s；日志: %s", TITLE, __version__,
            win32util.current_dpi_awareness(), log_path,
        )
        pythoncom.CoInitialize()
        try:
            if selftest or os.environ.get("TESTBOX_NO_ACTIVATE") == "1":
                # 这两种情况下窗口不该打扰正在用电脑的人，所以整段时间都装着“不激活”的钩子，窗口显示以前就装好：
                # Tk 第一次显示顶层窗口时会主动去抢前台（见 win32util.no_activation）。
                with win32util.no_activation():
                    return show_window(selftest, config, config_path, log_level)
            return show_window(selftest, config, config_path, log_level)
        finally:
            pythoncom.CoUninitialize()
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def show_window(selftest: bool, config: AppConfig, config_path: Path | str, log_level: str) -> int:
    root: tk.Tk | None = None
    try:
        root = tk.Tk()
        if selftest:
            # 自检：窗口不要边框（Tk 给无边框窗口的外层窗口本来就不进任务栏），先不显示，
            # 等 selftest 把它设成看不见的再显示。
            root.withdraw()
            root.overrideredirect(True)
        app = AppWindow(root, config, config_path, log_level=log_level)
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


def _show_startup_error(title: str, message: str) -> None:
    """有桌面会话时弹出错误框；没有时 build\\workbench.log 里的信息已经足够。"""
    try:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, message, parent=root)
        root.destroy()
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TestBox 工作台：窗口获取（截图模板识别）和鼠标控制")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="配置文件路径（默认 data\\config.json）")
    parser.add_argument("--log-level", choices=sorted(LOG_LEVELS), default="INFO", help="日志级别（默认 INFO）")
    parser.add_argument("--selftest", action="store_true", help="跑自检，不开可见窗口")
    args = parser.parse_args(argv)
    try:
        return run(args.selftest, args.config, args.log_level)
    except SystemExit:
        raise
    except Exception:  # 启动失败要让人看见原因；用 pythonw 启动时没有控制台
        details = traceback.format_exc()
        write_log(details)
        if args.selftest and sys.stderr is not None:
            sys.stderr.write(details)
        else:
            show_message_box("程序启动失败：\n\n%s\n\n详细信息写在：\n%s" % (details.strip().splitlines()[-1], LOG_FILE))
        return 1


if __name__ == "__main__":
    sys.exit(main())
