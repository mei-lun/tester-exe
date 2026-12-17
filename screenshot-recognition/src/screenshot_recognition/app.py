"""主界面：选择目标窗口、预览捕获、启停识别、显示检测结果和运行指标。

线程规则：Tk 控件只在主线程操作。截图和模板匹配都在后台线程执行，
后台结果通过队列由 after 轮询取回主线程。
"""
from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any, Callable

import numpy as np

from . import __version__
from .annotation_ui import AnnotationWindow, TemplateManagerWindow
from .canvas_view import FrameCanvas, ZOOM_OPTIONS
from .capture_scheduler import is_blank
from .config import (
    DEFAULT_CONFIG_PATH,
    MAX_INTERVAL_MS,
    MIN_INTERVAL_MS,
    AppConfig,
    ConfigError,
    TargetConfig,
    load_config,
    parse_config,
    save_config,
)
from .dpi import enable_dpi_awareness
from .logging_setup import QueueLogHandler, set_log_level, set_package_level, setup_logging
from .models import validate_image
from .process_picker import (
    WindowInfo,
    WindowLostError,
    find_pids_by_name,
    get_process_name,
    list_windows_for_pid,
    window_target,
)
from .service import RecognitionService, ServiceError, State, WindowLostEvent
from .template_store import TemplateStore
from .window_capture import AREAS, BACKENDS, SUPPORTED_AREAS, capture, capture_rect

logger = logging.getLogger(__name__)

POLL_INTERVAL_MS = 50
BACKEND_LABELS = {
    "pillow_window": "Pillow 窗口截图",
    "print_window": "Win32 PrintWindow",
    "screen_region": "屏幕区域",
}
AREA_LABELS = {"client": "客户区", "window": "整个窗口"}
BANNER_COLORS = {"info": "#1a7f37", "warning": "#b36200", "error": "#b00020"}
LOG_LEVELS = {"INFO": logging.INFO, "DEBUG": logging.DEBUG, "WARNING": logging.WARNING}
MAX_LOG_LINES = 2000
LOG_TRIM_LINES = 500
HINT_COLOR = "#666666"
# 100% 显示缩放下的尺寸；实际尺寸按 Tk 缩放放大，并限制在屏幕以内。
DEFAULT_WINDOW_SIZE = (1380, 920)
MINIMUM_WINDOW_SIZE = (1100, 740)


def _parse_number(text: str, name: str, *, integer: bool = False) -> Any:
    try:
        return int(text) if integer else float(text)
    except ValueError:
        raise ConfigError(f"{name} 必须是{'整数' if integer else '数字'}，实际为 {text.strip()!r}") from None


def _format_ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f} ms"


def _dpi_scale(root: tk.Misc) -> float:
    """Tk 的缩放倍数相对 100% 显示缩放的比例：控件变大时，默认窗口尺寸也要跟着变大。"""
    try:
        return max(1.0, float(root.tk.call("tk", "scaling")) / (96 / 72))
    except (tk.TclError, ValueError):  # 查不到缩放时按 100% 处理
        return 1.0


def _initial_window_size(root: tk.Misc) -> tuple[int, int]:
    """默认窗口尺寸：按显示缩放放大，但不超过屏幕大小。"""
    scale = _dpi_scale(root)
    width = min(int(DEFAULT_WINDOW_SIZE[0] * scale), root.winfo_screenwidth() - 40)
    height = min(int(DEFAULT_WINDOW_SIZE[1] * scale), root.winfo_screenheight() - 100)
    return width, height


def _minimum_window_size(root: tk.Misc) -> tuple[int, int]:
    scale = _dpi_scale(root)
    width, height = _initial_window_size(root)
    return min(int(MINIMUM_WINDOW_SIZE[0] * scale), width), min(int(MINIMUM_WINDOW_SIZE[1] * scale), height)


def _backend_of(label: str) -> str:
    return next(backend for backend, text in BACKEND_LABELS.items() if text == label)


def _area_of(label: str) -> str:
    return next(area for area, text in AREA_LABELS.items() if text == label)


class _Worker:
    """在后台线程执行阻塞调用（例如截图），结果排队等界面线程取回。"""

    def __init__(self) -> None:
        self.queue: queue.Queue = queue.Queue()

    def run(
        self,
        work: Callable[[], Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[Exception], None],
    ) -> None:
        def runner() -> None:
            try:
                outcome = (True, work(), None)
            except Exception as exc:  # noqa: BLE001 - 异常交给界面线程处理
                outcome = (False, None, exc)
            self.queue.put((outcome, on_done, on_error))

        threading.Thread(target=runner, name="ui-task", daemon=True).start()

    def drain(self, default_error: Callable[[Exception], None]) -> None:
        while True:
            try:
                (ok, value, exc), on_done, on_error = self.queue.get_nowait()
            except queue.Empty:
                return
            if ok:
                on_done(value)
            else:
                (on_error or default_error)(exc)


class SettingsDialog(tk.Toplevel):
    """识别设置。应用后识别参数对后续帧生效，并写入配置文件。"""

    def __init__(self, master: tk.Misc, config: AppConfig, on_apply: Callable[[AppConfig], None]) -> None:
        super().__init__(master)
        self._config = config
        self._on_apply = on_apply
        self.title("识别设置")
        self.resizable(False, False)
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        recognition = config.recognition
        capture = config.capture

        ttk.Label(body, text="默认相似度阈值（各类别可在模板管理中单独覆盖）").grid(row=0, column=0, sticky="w")
        self.threshold = ttk.Entry(body, width=10)
        self.threshold.insert(0, f"{recognition.default_threshold:g}")
        self.threshold.grid(row=0, column=1, sticky="w", pady=(2, 8))

        ttk.Label(body, text="NMS IoU 门槛（同类重叠框的合并条件）").grid(row=1, column=0, sticky="w")
        self.nms = ttk.Entry(body, width=10)
        self.nms.insert(0, f"{recognition.nms_iou_threshold:g}")
        self.nms.grid(row=1, column=1, sticky="w", pady=(2, 8))

        self.preserve_color = tk.BooleanVar(value=recognition.preserve_color)
        ttk.Checkbutton(
            body, text="匹配时保留颜色（取消后确认/取消这类同形不同色的按钮更难区分）", variable=self.preserve_color
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 8))

        ttk.Label(body, text="预期画面尺寸 宽 x 高（留空 = 以运行中第一帧为准）").grid(row=3, column=0, sticky="w")
        size_row = ttk.Frame(body)
        size_row.grid(row=3, column=1, sticky="w", pady=(2, 8))
        self.width = ttk.Entry(size_row, width=6)
        self.height = ttk.Entry(size_row, width=6)
        if capture.expected_size is not None:
            self.width.insert(0, str(capture.expected_size[0]))
            self.height.insert(0, str(capture.expected_size[1]))
        self.width.pack(side="left")
        ttk.Label(size_row, text=" x ").pack(side="left")
        self.height.pack(side="left")

        self.full_content = tk.BooleanVar(value=capture.print_window_full_content)
        ttk.Label(body, text="PrintWindow 请求绘制合成内容（PW_RENDERFULLCONTENT）").grid(row=4, column=0, sticky="w")
        ttk.Checkbutton(body, text="启用", variable=self.full_content).grid(row=4, column=1, sticky="w", pady=(2, 8))

        self.save_source = tk.BooleanVar(value=config.storage.save_source_screenshots)
        ttk.Checkbutton(
            body, text="保存模板时同时保存来源整图（只有这里会落盘整张截图）", variable=self.save_source
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(2, 8))

        self.status = ttk.Label(body, text="", foreground=BANNER_COLORS["error"], wraplength=440)
        self.status.grid(row=6, column=0, columnspan=2, sticky="w", pady=(4, 4))
        buttons = ttk.Frame(body)
        buttons.grid(row=7, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="应用", command=self.apply).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="left")
        self.bind("<Return>", lambda _event: self.apply())
        self.bind("<Escape>", lambda _event: self.destroy())

    def build_config(self) -> AppConfig:
        """按输入内容生成新配置；输入无效时抛 ConfigError，当前配置不受影响。"""
        data = self._config.to_dict()
        data["recognition"]["default_threshold"] = _parse_number(self.threshold.get(), "默认阈值")
        data["recognition"]["nms_iou_threshold"] = _parse_number(self.nms.get(), "NMS IoU 门槛")
        data["recognition"]["preserve_color"] = self.preserve_color.get()
        width_text, height_text = self.width.get().strip(), self.height.get().strip()
        if width_text or height_text:
            data["capture"]["expected_size"] = [
                _parse_number(width_text, "预期宽度", integer=True),
                _parse_number(height_text, "预期高度", integer=True),
            ]
        else:
            data["capture"]["expected_size"] = None
        data["capture"]["print_window_full_content"] = self.full_content.get()
        data["storage"]["save_source_screenshots"] = self.save_source.get()
        return parse_config(data)

    def apply(self) -> bool:
        """校验并应用；输入无效时在对话框里显示原因，返回 False。"""
        try:
            new_config = self.build_config()
        except ConfigError as exc:
            self.status.configure(text=str(exc))
            return False
        self._on_apply(new_config)
        self.destroy()
        return True


class AppWindow:
    """主窗口：所有控件都只在主线程访问。"""

    def __init__(
        self,
        root: tk.Tk,
        config: AppConfig,
        config_path: Path = DEFAULT_CONFIG_PATH,
        *,
        log_level: str = "INFO",
    ) -> None:
        self.root = root
        self.config = config
        self.config_path = Path(config_path)
        if log_level not in LOG_LEVELS:
            raise ValueError(f"未知日志级别: {log_level!r}，可选: {', '.join(LOG_LEVELS)}")
        self._log_level = log_level
        self.store = TemplateStore(config.templates_dir)
        self.service = RecognitionService(config, self.store, on_config_changed=self._save_config)
        self.selected: WindowInfo | None = None

        self._windows: list[WindowInfo] = []
        self._worker = _Worker()
        self._log_queue: queue.Queue = queue.Queue()
        self._log_handler = QueueLogHandler(self._log_queue)
        # 实际生效的级别必须与日志级别选择框一致，即使没有经过入口函数配置日志。
        set_package_level(LOG_LEVELS[log_level])
        logging.getLogger().addHandler(self._log_handler)
        self._annotation: AnnotationWindow | None = None
        self._manager: TemplateManagerWindow | None = None
        self._category_colors: dict[str, str] = {}
        self._banner_level = "info"
        self._preview_busy = False
        self._closing = False
        self._last_state = self.service.state

        root.title(f"截图模板识别 {__version__}")
        root.geometry("%dx%d" % _initial_window_size(root))
        root.minsize(*_minimum_window_size(root))
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._build()
        self._fill_from_config()
        self._update_controls()
        self._refresh_template_label()  # 启动时就要看得到模板库里有多少可用模板、有没有问题文件
        if self.search_entry.get().strip():
            self.search_windows()  # 只列出候选，不替用户选择
        self.root.after(POLL_INTERVAL_MS, self._poll)

    # ---------- 构建界面 ----------

    def _build(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=3)
        self.root.rowconfigure(5, weight=1)

        target = ttk.LabelFrame(self.root, text="目标窗口", padding=(8, 4))
        target.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        search_row = ttk.Frame(target)
        search_row.pack(fill="x")
        ttk.Label(search_row, text="进程 PID 或名称").pack(side="left")
        self.search_entry = ttk.Entry(search_row, width=26)
        self.search_entry.pack(side="left", padx=(6, 10))
        self.search_entry.bind("<Return>", lambda _event: self.search_windows())
        self.search_button = ttk.Button(search_row, text="查找窗口", command=self.search_windows)
        self.search_button.pack(side="left")
        ttk.Label(search_row, text="标题包含").pack(side="left", padx=(16, 0))
        self.title_filter_entry = ttk.Entry(search_row, width=18)
        self.title_filter_entry.pack(side="left", padx=(6, 10))
        self.title_filter_entry.bind("<Return>", lambda _event: self.search_windows())
        self.refresh_button = ttk.Button(search_row, text="刷新", command=self.search_windows)
        self.refresh_button.pack(side="left")
        ttk.Label(search_row, text="同名进程有多个实例时每行都会列出，请按 PID 选择", foreground=HINT_COLOR).pack(
            side="left", padx=(16, 0)
        )
        columns = ("pid", "process", "title", "class", "hwnd", "size")
        self.windows_tree = ttk.Treeview(target, columns=columns, show="headings", height=5, selectmode="browse")
        for name, text, width in (
            ("pid", "PID", 70), ("process", "进程", 130), ("title", "窗口标题", 330),
            ("class", "类名", 130), ("hwnd", "句柄", 80), ("size", "外框尺寸", 90),
        ):
            self.windows_tree.heading(name, text=text)
            self.windows_tree.column(name, width=width, anchor="w")
        self.windows_tree.pack(fill="x", pady=(6, 0))
        self.windows_tree.bind("<<TreeviewSelect>>", lambda _event: self._on_select_window())

        capture = ttk.LabelFrame(self.root, text="截图与采样", padding=(8, 4))
        capture.grid(row=1, column=0, sticky="ew", padx=8, pady=4)
        row = ttk.Frame(capture)
        row.pack(fill="x")
        ttk.Label(row, text="截图后端").pack(side="left")
        self.backend_box = ttk.Combobox(
            row, state="readonly", width=18, values=[BACKEND_LABELS[b] for b in BACKENDS]
        )
        self.backend_box.current(0)
        self.backend_box.pack(side="left", padx=(6, 14))
        self.backend_box.bind("<<ComboboxSelected>>", lambda _event: self._sync_areas())
        ttk.Label(row, text="区域").pack(side="left")
        self.area_box = ttk.Combobox(row, state="readonly", width=10)
        self.area_box.pack(side="left", padx=(6, 14))
        ttk.Label(row, text="采样间隔(毫秒)").pack(side="left")
        self.interval_entry = ttk.Entry(row, width=8)
        self.interval_entry.insert(0, str(self.config.capture.interval_ms))
        self.interval_entry.pack(side="left", padx=(6, 4))
        self.interval_button = ttk.Button(row, text="应用间隔", command=self.apply_interval)
        self.interval_button.pack(side="left", padx=(0, 8))
        ttk.Label(row, text=f"运行中可改，立即生效（{MIN_INTERVAL_MS}–{MAX_INTERVAL_MS}）", foreground=HINT_COLOR).pack(
            side="left", padx=(0, 18)
        )
        self.preview_button = ttk.Button(row, text="预览捕获", command=self.preview_capture)
        self.preview_button.pack(side="left", padx=(0, 6))
        self.annotate_button = ttk.Button(row, text="捕获并标注…", command=self.capture_and_annotate)
        self.annotate_button.pack(side="left", padx=(0, 6))
        self._sync_areas()

        paned = ttk.PanedWindow(self.root, orient="horizontal")
        paned.grid(row=2, column=0, sticky="nsew", padx=8, pady=4)
        left = ttk.Frame(paned)
        paned.add(left, weight=3)
        toolbar = ttk.Frame(left)
        toolbar.pack(fill="x")
        for label, zoom in ZOOM_OPTIONS:
            ttk.Button(toolbar, text=label, width=8, command=lambda z=zoom: self.canvas.set_zoom(z)).pack(
                side="left", padx=(0, 4)
            )
        self.view_label = ttk.Label(toolbar, text="尚未捕获画面", foreground="#555555")
        self.view_label.pack(side="left", padx=(10, 0))
        self.canvas = FrameCanvas(left)
        self.canvas.pack(fill="both", expand=True)

        right = ttk.Frame(paned, padding=(8, 0, 0, 0))
        paned.add(right, weight=2)
        right.rowconfigure(1, weight=1)
        ttk.Label(right, text="检测结果", font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        result_columns = ("category", "score", "bbox", "center", "template")
        # 请求高度只有 5 行，多余空间由所在行的 weight 分配；这样窗口缩小到最小尺寸时内容仍放得下。
        self.results_tree = ttk.Treeview(right, columns=result_columns, show="headings", height=5)
        for name, text, width, stretch in (
            ("category", "类别", 180, False), ("score", "相似度", 64, False), ("bbox", "框 x, y, 宽x高", 148, False),
            ("center", "中心点", 90, False), ("template", "模板", 96, True),
        ):
            self.results_tree.heading(name, text=text)
            self.results_tree.column(name, width=width, anchor="w", minwidth=width, stretch=stretch)
        self.results_tree.grid(row=1, column=0, sticky="nsew", pady=(2, 6))
        self.metrics: dict[str, ttk.Label] = {}
        metrics = ttk.Frame(right)
        metrics.grid(row=2, column=0, sticky="ew")
        for index, key in enumerate(METRIC_KEYS):
            ttk.Label(metrics, text=key).grid(row=index // 3, column=(index % 3) * 2, sticky="w", padx=(0, 4), pady=1)
            value = ttk.Label(metrics, text="-", width=14)
            value.grid(row=index // 3, column=(index % 3) * 2 + 1, sticky="w", padx=(0, 14), pady=1)
            self.metrics[key] = value

        controls = ttk.Frame(self.root, padding=(8, 2))
        controls.grid(row=3, column=0, sticky="ew")
        self.start_button = ttk.Button(controls, text="开始识别", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="停止", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=(6, 18))
        self.freeze_button = ttk.Button(controls, text="标注最新帧…", command=self.annotate_latest, state="disabled")
        self.freeze_button.pack(side="left")
        # 设置和模板管理与启停放在同一行：截图那一行在最小窗口宽度下放不下这么多按钮。
        self.settings_button = ttk.Button(controls, text="识别设置…", command=self.open_settings)
        self.settings_button.pack(side="left", padx=(6, 6))
        self.manager_button = ttk.Button(controls, text="模板管理…", command=self.open_manager)
        self.manager_button.pack(side="left", padx=(0, 18))
        self.template_label = ttk.Label(controls, text="")
        self.template_label.pack(side="left")

        self.banner = ttk.Label(self.root, text="", padding=(10, 2), wraplength=1300, anchor="w", justify="left")
        self.banner.grid(row=4, column=0, sticky="ew", padx=18)
        # 提示文字随窗口宽度换行；Tk 不会自动更新 wraplength。
        self.root.bind("<Configure>", self._on_root_configure, add="+")

        log_box = ttk.LabelFrame(self.root, text="日志", padding=(8, 2))
        log_box.grid(row=5, column=0, sticky="nsew", padx=8, pady=(4, 4))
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
        self.status_bar.grid(row=6, column=0, sticky="ew")

    def _fill_from_config(self) -> None:
        target = self.config.target
        if target.process_id is not None:
            self.search_entry.insert(0, str(target.process_id))
        elif target.process_name:
            self.search_entry.insert(0, target.process_name)
        self.title_filter_entry.insert(0, target.window_title_contains)
        self._show_capture_settings()

    def _show_capture_settings(self) -> None:
        """让截图后端、区域和间隔输入框反映当前配置。"""
        capture_config = self.config.capture
        self.backend_box.current([BACKEND_LABELS[b] for b in BACKENDS].index(BACKEND_LABELS[capture_config.backend]))
        self._sync_areas(select=capture_config.area)
        self.interval_entry.delete(0, "end")
        self.interval_entry.insert(0, str(capture_config.interval_ms))

    # ---------- 目标窗口 ----------

    def search_windows(self) -> None:
        """按 PID 或进程名列出可见的顶层窗口。不会自动选中任何一行。"""
        text = self.search_entry.get().strip()
        self.selected = None
        if not text:
            self._show_windows([], "请输入进程 PID 或可执行文件名")
            return
        windows: list[WindowInfo] = []
        note = ""
        if text.isdigit():
            windows = self._list_windows(int(text))
            if not windows:
                note = f"PID {text} 没有可见的顶层窗口（或进程不存在）"
        else:
            pids = find_pids_by_name(text)
            for pid in pids:
                windows.extend(self._list_windows(pid))
            if not pids:
                note = f"没有名为“{text}”的进程"
            elif not windows:
                note = f"“{text}”的 {len(pids)} 个进程实例都没有可见的顶层窗口"
            elif len(pids) > 1:
                note = f"“{text}”有 {len(pids)} 个实例，请在列表中按 PID 选择目标窗口"
        title_filter = self.title_filter_entry.get().strip()
        if title_filter:
            wanted = title_filter.casefold()
            windows = [window for window in windows if wanted in window.title.casefold()]
        self._show_windows(windows, note)

    def _list_windows(self, pid: int) -> list[WindowInfo]:
        try:
            return list_windows_for_pid(pid)
        except Exception:  # noqa: BLE001 - 枚举失败不应让界面退出
            logger.exception("枚举窗口失败 pid=%s", pid)
            return []

    def _show_windows(self, windows: list[WindowInfo], note: str = "") -> None:
        self._windows = list(windows)
        for item in self.windows_tree.get_children():
            self.windows_tree.delete(item)
        for window in self._windows:
            self.windows_tree.insert(
                "", "end", iid=str(window.hwnd),
                values=(
                    window.pid, get_process_name(window.pid) or "?", window.display_title,
                    window.class_name, window.hwnd, f"{window.width}x{window.height}",
                ),
            )
        self._set_banner(note, "warning" if note else "info")
        logger.info("窗口查找: %d 个候选", len(self._windows))

    def _on_select_window(self) -> None:
        selection = self.windows_tree.selection()
        if not selection:
            return
        hwnd = int(selection[0])
        self.selected = next((w for w in self._windows if w.hwnd == hwnd), None)
        self._set_banner("", "info")
        self._update_controls()

    def _require_selection(self) -> WindowInfo | None:
        if self.selected is None:
            self._set_banner("请先在列表中选择目标窗口", "warning")
        return self.selected

    # ---------- 截图设置 ----------

    @property
    def backend(self) -> str:
        return _backend_of(self.backend_box.get())

    @property
    def area(self) -> str:
        return _area_of(self.area_box.get())

    def _sync_areas(self, select: str | None = None) -> None:
        """区域选项随后端变化：后端做不到的区域不出现在列表里。"""
        allowed = SUPPORTED_AREAS[self.backend]
        labels = [AREA_LABELS[a] for a in AREAS if a in allowed]
        self.area_box.configure(values=labels)
        wanted = AREA_LABELS[select] if select in allowed else labels[0]
        self.area_box.current(labels.index(wanted))

    def apply_interval(self) -> None:
        try:
            interval = _parse_number(self.interval_entry.get(), "采样间隔", integer=True)
            self.service.set_interval_ms(interval)
        except ConfigError as exc:
            self._set_banner(f"采样间隔未修改: {exc}", "error")
            return
        self.config = self.service.config
        self._set_banner(f"采样间隔已设为 {interval} 毫秒：从下一个采样周期生效，并已保存", "info")

    # ---------- 捕获 ----------

    def _capture_now(self, info: WindowInfo, on_done: Callable[[np.ndarray], None]) -> None:
        """在后台线程用当前后端截一帧；截图调用不放在界面线程。"""
        backend, area = self.backend, self.area
        full_content = self.config.capture.print_window_full_content

        def work() -> np.ndarray:
            return capture(info.hwnd, backend, area, expected_pid=info.pid, full_content=full_content)

        self._worker.run(work, on_done, self._show_async_error)

    def preview_capture(self) -> None:
        """截一帧并显示，让用户核对目标窗口、区域和画面内容。"""
        info = self._require_selection()
        if info is None:
            return
        self._preview_busy = True
        self._update_controls()
        self._set_banner(f"正在用 {self.backend_box.get()}/{self.area_box.get()} 捕获预览…", "info")
        self._capture_now(info, lambda image: self._show_preview(image, info))

    def _show_preview(self, image: np.ndarray, info: WindowInfo) -> None:
        self._preview_busy = False
        self.canvas.set_image(image)
        height, width = image.shape[:2]
        left, top, right, bottom = capture_rect(info.hwnd, self.area)
        notes = []
        if is_blank(image):
            notes.append("疑似黑屏或空帧")
        if (width, height) != (right - left, bottom - top):
            notes.append(f"捕获尺寸 {width}x{height} 与窗口矩形 {right - left}x{bottom - top} 不同")
        expected = self.config.capture.expected_size
        if expected is not None and (width, height) != expected:
            notes.append(f"与配置的预期尺寸 {expected[0]}x{expected[1]} 不同")
        self.view_label.configure(
            text=f"捕获预览 · {self.backend_box.get()}/{self.area_box.get()} · {width}x{height}"
        )
        self._show_results(None)
        if notes:
            self._set_banner("；".join(notes) + "。请核对后端和区域，或换一个后端再预览。", "warning")
        else:
            self._set_banner(f"捕获成功: {width}x{height}（{self.backend_box.get()}/{self.area_box.get()}）", "info")
        self._update_controls()

    def capture_and_annotate(self) -> None:
        """截一帧并打开标注界面，用于首次建立模板。"""
        info = self._require_selection()
        if info is None:
            return
        source = f"来源: {self.backend_box.get()}/{self.area_box.get()} hwnd={info.hwnd}"
        self._capture_now(
            info, lambda image: self._open_annotation(image, title="标注（捕获帧）", source_label=source)
        )

    def annotate_latest(self) -> None:
        """冻结识别管线里的最新一帧，用同一个标注界面补充新姿态模板。"""
        image = self.service.latest_image()
        if image is None:
            self._set_banner("还没有可用的画面：请先开始识别，或先“预览捕获”", "warning")
            return
        self._open_annotation(np.array(image, copy=True), title="标注（冻结的最新帧）", source_label="来源: 识别管线最新帧")

    def _open_annotation(self, image: np.ndarray, *, title: str, source_label: str = "") -> None:
        validate_image(image, what="待标注画面")
        self._annotation = AnnotationWindow(
            self.root, image, self.store, title=title, source_label=source_label,
            save_source=self.config.storage.save_source_screenshots, on_change=self._on_templates_changed,
        )

    # ---------- 启停 ----------

    def start(self) -> None:
        """开始识别；目标窗口失效后再次点击，则用新选中的窗口恢复采集。"""
        info = self._require_selection()
        if info is None:
            return
        try:
            target = window_target(info.hwnd, info.pid)
        except Exception as exc:  # noqa: BLE001
            self._set_banner(f"无法使用该窗口: {exc}", "error")
            return
        if self.service.state is State.WINDOW_LOST:
            try:
                self.service.attach_window(target)
            except (ServiceError, WindowLostError) as exc:
                self._set_banner(f"无法恢复采集: {exc}", "error")
                return
            self._set_banner("已恢复采集", "info")
            self._remember_target(info)
            return
        library = self.store.load(default_threshold=self.config.recognition.default_threshold)
        if not library.templates:
            details = "\n".join(str(problem) for problem in library.problems[:8])
            messagebox.showwarning(
                "没有可用的模板",
                "模板库中没有可用的模板，请先“捕获并标注”框选对象并保存模板。"
                + (f"\n\n模板库问题:\n{details}" if details else ""),
                parent=self.root,
            )
            self._set_banner("没有可用的模板，无法开始识别", "error")
            return
        # 预览直接读取界面选择；采集服务则读取配置。启动前同步二者，避免
        # 用户预览的是 PrintWindow/window，实际采集却仍使用默认 Pillow/client。
        capture_config = replace(self.config.capture, backend=self.backend, area=self.area)
        if capture_config != self.config.capture:
            self._apply_config(replace(self.config, capture=capture_config))
        try:
            problems = self.service.start(target)
        except (ServiceError, WindowLostError) as exc:
            self._set_banner(f"无法开始识别: {exc}", "error")
            return
        self._remember_target(info)
        if problems:
            self._set_banner(f"识别已开始，但模板库有 {len(problems)} 个问题文件被跳过，详见日志", "warning")
        else:
            self._set_banner("识别中", "info")
        self._update_controls()

    def stop(self) -> None:
        stuck = self.service.stop()
        self._set_banner("识别已停止", "info")
        self._update_controls()
        if stuck:
            messagebox.showwarning(
                "线程未退出",
                f"停止时仍有线程未在超时内退出: {', '.join(stuck)}。\n"
                "它们可能卡在同步的截图调用上；程序不会强制结束线程。",
                parent=self.root,
            )

    def _remember_target(self, info: WindowInfo) -> None:
        """把目标进程名记进配置，下次启动时预填查找框；窗口本身仍需用户明确选择。"""
        name = get_process_name(info.pid)
        if not name or name == self.config.target.process_name:
            return
        new_config = replace(
            self.config,
            target=TargetConfig(
                process_id=None, process_name=name, window_title_contains=self.config.target.window_title_contains
            ),
        )
        self._apply_config(new_config)

    def _save_config(self, config: AppConfig) -> None:
        save_config(config, self.config_path)

    def _apply_config(self, new_config: AppConfig) -> None:
        self.service.apply_config(new_config)
        self.config = self.service.config
        self._show_capture_settings()

    def _update_controls(self) -> None:
        running = self.service.state is not State.STOPPED
        lost = self.service.state is State.WINDOW_LOST
        locked = "disabled" if running else "normal"
        for widget in (self.backend_box, self.area_box, self.settings_button, self.annotate_button):
            widget.configure(state=locked)
        # 截图后端和区域在识别期间不能改：切换会让画面尺寸和坐标原点变化，已建的模板随之失效。
        self.preview_button.configure(state="disabled" if self._preview_busy else "normal")
        self.start_button.configure(
            text="继续识别" if lost else "开始识别",
            state="normal" if (lost or not running) else "disabled",
        )
        self.stop_button.configure(state="normal" if running else "disabled")
        self._update_freeze_button()

    # ---------- 模板变化 ----------

    def _on_templates_changed(self) -> None:
        if self.service.state is not State.STOPPED:
            self.service.reload_templates()
        self._refresh_template_label()

    def _refresh_template_label(self) -> None:
        library = self.store.load(default_threshold=self.config.recognition.default_threshold)
        text = f"模板库: {len(library.templates)} 张可用模板 / {len(library.categories)} 个类别"
        if library.problems:
            text += f"，{len(library.problems)} 个问题文件"
        if library.disabled_count:
            text += f"，{library.disabled_count} 张属于已停用类别"
        self.template_label.configure(text=text)

    def open_manager(self) -> None:
        if self._manager is not None and self._manager.winfo_exists():
            self._manager.lift()
            return
        self._manager = TemplateManagerWindow(self.root, self.store, on_change=self._on_templates_changed)
        self._refresh_template_label()

    def open_settings(self) -> None:
        SettingsDialog(self.root, self.config, on_apply=self._apply_settings)

    def _apply_settings(self, new_config: AppConfig) -> None:
        problems = self.service.apply_config(new_config)
        self.config = self.service.config
        self._show_capture_settings()
        self._set_banner("识别设置已应用: 对后续帧生效，并已写入配置文件", "info")
        if problems:
            self._set_banner(f"设置已应用，但模板库有 {len(problems)} 个问题文件，详见日志", "warning")

    # ---------- 轮询：后台结果回到界面线程 ----------

    def _poll(self) -> None:
        if self._closing:
            return
        try:
            self._poll_once()
        finally:
            if not self._closing:
                self.root.after(POLL_INTERVAL_MS, self._poll)

    def _poll_once(self) -> None:
        self._worker.drain(self._show_async_error)
        latest_attention: StatusEvent | None = None
        while True:
            status = self.service.take_status()
            if status is None:
                break
            # 横幅显示最近一条需要用户注意的信息；“问题已消除”的消息会替换掉之前的错误或警告。
            if status.level != "info" or status.clears_error:
                latest_attention = status
        lost = self.service.take_window_lost()
        if lost is not None:
            self._handle_window_lost(lost)
        update = self.service.take_update()
        if update is not None:
            self._render_update(update.result, update.image)
        self._drain_log()
        self._refresh_metrics()
        self._update_freeze_button()
        if latest_attention is not None:
            self._set_banner(latest_attention.message, latest_attention.level)
        # 按钮的可用状态跟随识别状态：开始/停止、窗口失效后的“继续识别”。
        if self.service.state is not self._last_state:
            self._last_state = self.service.state
            self._update_controls()

    def _render_update(self, result, image: np.ndarray) -> None:
        height, width = image.shape[:2]
        specs = [
            (detection.bbox, self._color_for(detection.category_id), f"{detection.category_name} {detection.score:.2f}")
            for detection in result.detections
        ]
        self.canvas.set_image(image)
        self.canvas.set_overlays(specs)
        self.view_label.configure(
            text=f"帧 {result.frame_sequence} · {width}x{height} · {len(result.detections)} 个目标 · 识别 {result.processing_ms:.1f}ms"
        )
        self._show_results(result)

    def _show_results(self, result) -> None:
        for item in self.results_tree.get_children():
            self.results_tree.delete(item)
        if result is None:
            return
        for detection in result.detections:
            x, y, width, height = detection.bbox
            center_x, center_y = detection.center
            self.results_tree.insert(
                "", "end",
                values=(
                    f"{detection.category_name} [{detection.category_id}]", f"{detection.score:.3f}",
                    f"{x}, {y}, {width}x{height}", f"{center_x}, {center_y}", detection.template_id,
                ),
            )

    def _handle_window_lost(self, event: WindowLostEvent) -> None:
        """目标窗口失效：用重新枚举出的候选刷新列表，提示用户重新选择，不替用户选择。"""
        self.selected = None
        self._show_windows(list(event.candidates))
        self._set_banner(event.message + "。请在列表中重新选择窗口，然后点击“继续识别”。", "error")
        self._update_controls()
        messagebox.showwarning(
            "目标窗口已失效",
            event.message + "\n\n采集已暂停。请在列表中重新选择目标窗口，然后点击“继续识别”。",
            parent=self.root,
        )

    def _color_for(self, category_id: str) -> str:
        if category_id not in self._category_colors:
            self._category_colors[category_id] = self.canvas.color_for(len(self._category_colors))
        return self._category_colors[category_id]

    def _refresh_metrics(self) -> None:
        stats = self.service.stats()
        values = {
            "状态": stats.state.value,
            "模板": stats.template_count,
            "帧序号": stats.last_frame_sequence or "-",
            "画面尺寸": self.canvas.image_size if self.canvas.image_size != (1, 1) else "-",
            "配置间隔": f"{stats.configured_interval_ms} ms",
            "实测间隔": _format_ms(stats.measured_interval_ms),
            "采集耗时": _format_ms(stats.capture_ms),
            "识别耗时": _format_ms(stats.processing_ms),
            "结果帧年龄": _format_ms(stats.frame_age_ms),
            "丢弃帧": stats.dropped,
            "拒绝帧": stats.rejected,
            "黑屏疑似": stats.blank_frames,
            "采集错误": stats.capture_errors,
            "识别错误": stats.recognition_errors,
            "命中数": stats.detection_count,
            "进程创建时间": _process_created_text(self.service.window),
        }
        for key, value in values.items():
            self.metrics[key].configure(text=str(value))
        self.status_bar.configure(
            text=(
                f"{stats.state.value}   |   模板 {stats.template_count}   |   帧 {stats.last_frame_sequence or '-'}   |   "
                f"间隔 {stats.configured_interval_ms}ms（实测 {_format_ms(stats.measured_interval_ms)}）   |   "
                f"识别 {_format_ms(stats.processing_ms)}   |   帧龄 {_format_ms(stats.frame_age_ms)}   |   "
                f"丢弃 {stats.dropped}   |   拒绝 {stats.rejected}   |   命中 {stats.detection_count}"
            )
        )

    def _update_freeze_button(self) -> None:
        wanted = "normal" if self.service.latest_image() is not None else "disabled"
        if str(self.freeze_button.cget("state")) != wanted:
            self.freeze_button.configure(state=wanted)

    # ---------- 横幅与日志 ----------

    def _set_banner(self, text: str, level: str) -> None:
        self._banner_level = level if text else "info"
        self.banner.configure(text=text, foreground=BANNER_COLORS.get(level, BANNER_COLORS["info"]))

    def _show_async_error(self, exc: Exception) -> None:
        logger.error("操作失败: %s", exc)
        self._set_banner(f"操作失败: {exc}", "error")
        self._preview_busy = False
        self._update_controls()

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

    # ---------- 关闭 ----------

    def on_close(self) -> None:
        """停止线程后再销毁窗口；未退出的线程如实告知，不强制结束。"""
        self._closing = True
        stuck = self.service.stop(timeout=3.0)
        logging.getLogger().removeHandler(self._log_handler)
        if stuck:
            messagebox.showwarning("线程未退出", f"仍有线程未在超时内退出: {', '.join(stuck)}", parent=self.root)
        self.root.destroy()


METRIC_KEYS = (
    "状态", "模板", "帧序号", "画面尺寸", "配置间隔", "实测间隔",
    "采集耗时", "识别耗时", "结果帧年龄", "丢弃帧", "拒绝帧", "黑屏疑似",
    "采集错误", "识别错误", "命中数", "进程创建时间",
)


def _process_created_text(target) -> str:
    created = getattr(target, "create_time", None)
    if created is None:
        return "-"
    return time.strftime("%H:%M:%S", time.localtime(created))


def main(argv: list[str] | None = None) -> int:
    """程序入口：先声明 DPI 感知，再加载配置、初始化日志，最后创建主窗口。"""
    parser = argparse.ArgumentParser(description="按 PID 截取目标窗口并用模板匹配实时识别")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="配置文件路径（默认 data/config.json）")
    parser.add_argument("--log-level", choices=sorted(LOG_LEVELS), default="INFO", help="日志级别（默认 INFO）")
    args = parser.parse_args(argv)

    dpi_state = enable_dpi_awareness()  # 必须在创建任何窗口之前调用
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        message = f"配置文件 {args.config} 无效，程序未启动。\n\n{exc}\n\n请修正配置后重新启动；程序不会退回默认值。"
        print(f"配置无效，程序未启动:\n{exc}", file=sys.stderr)
        _show_startup_error("配置无效", message)
        return 2
    log_path = setup_logging(config.logs_dir, level=LOG_LEVELS[args.log_level])
    logger.info("截图模板识别 %s 启动；DPI 感知: %s；日志: %s", __version__, dpi_state, log_path)

    root = tk.Tk()
    AppWindow(root, config, args.config, log_level=args.log_level)
    root.mainloop()
    return 0


def _show_startup_error(title: str, message: str) -> None:
    """有桌面会话时弹出错误框；没有时 stderr 上的信息已经足够。"""
    try:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, message, parent=root)
        root.destroy()
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
