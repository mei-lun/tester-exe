"""第一页“窗口获取”：选目标窗口、预览捕获、启停识别、显示检测结果和运行指标。

内容沿用原来的截图模板识别主窗口，引擎在 screenshot_recognition/ 里；只有“目标窗口”换成了下拉选择，
并且截图和找窗口都走 TestBox.WindowCapture 组件。

线程规则：Tk 控件只在主线程操作。截图和模板匹配都在后台线程执行，
后台结果通过队列由 after 轮询取回主线程。横幅、日志和状态栏在主窗口（workbench.py）里，两页共用。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any, Callable

import numpy as np

from screenshot_recognition.annotation_ui import AnnotationWindow, TemplateManagerWindow
from screenshot_recognition.canvas_view import FrameCanvas, ZOOM_OPTIONS
from screenshot_recognition.capture_scheduler import is_blank
from screenshot_recognition.config import (
    DEFAULT_CONFIG_PATH,
    MAX_INTERVAL_MS,
    MIN_INTERVAL_MS,
    AppConfig,
    ConfigError,
    TargetConfig,
    parse_config,
    save_config,
)
from screenshot_recognition.models import validate_image
from screenshot_recognition.process_picker import (
    WindowInfo,
    WindowLostError,
    describe_window,
    get_process_name,
    list_processes_with_windows,
    list_windows_for_pid,
    window_target,
)
from screenshot_recognition.service import RecognitionService, ServiceError, State, WindowLostEvent
from screenshot_recognition.template_store import TemplateStore
from screenshot_recognition.text_annotation import TextAnnotation
from screenshot_recognition.text_recognition import TextRecognizer, TextRuleStore, TextScope, installed_languages
from screenshot_recognition.window_capture import AREAS, BACKENDS, SUPPORTED_AREAS, capture, capture_rect

logger = logging.getLogger("screenshot_recognition.capture_page")  # 挂在引擎的日志器下面：级别跟着“日志”框走

BACKEND_LABELS = {
    "pillow_window": "Pillow 窗口截图",
    "print_window": "Win32 PrintWindow",
    "screen_region": "屏幕区域",
}
AREA_LABELS = {"client": "客户区", "window": "整个窗口"}
HINT_COLOR = "#666666"


def _parse_number(text: str, name: str, *, integer: bool = False) -> Any:
    try:
        return int(text) if integer else float(text)
    except ValueError:
        raise ConfigError(f"{name} 必须是{'整数' if integer else '数字'}，实际为 {text.strip()!r}") from None


def _format_ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f} ms"


def _backend_of(label: str) -> str:
    return next(backend for backend, text in BACKEND_LABELS.items() if text == label)


def _area_of(label: str) -> str:
    return next(area for area, text in AREA_LABELS.items() if text == label)


def _window_text(window: WindowInfo) -> str:
    """窗口下拉框里的一行：原来列表里的六列都在这里。"""
    return "%s · 句柄 %d · %s · %dx%d" % (window.display_title, window.hwnd, window.class_name, window.width, window.height)


def _process_key(name: str) -> str:
    """比较进程名用的键：不分大小写，.exe 后缀可有可无（和按名称查找进程的规则一致）。"""
    key = name.casefold()
    return key[:-4] if key.endswith(".exe") else key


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

        self.status = ttk.Label(body, text="", foreground="#b00020", wraplength=440)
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


class CapturePage(ttk.Frame):
    """第一页：所有控件都只在主线程访问。"""

    def __init__(
        self,
        parent: tk.Misc,
        app,
        config: AppConfig,
        config_path: Path | str = DEFAULT_CONFIG_PATH,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.config = config
        self.config_path = Path(config_path)
        self.store = TemplateStore(config.templates_dir)
        self.text_store = TextRuleStore(Path(config.storage.root) / "text_annotations.json")
        self._preview_snapshot = None
        self._text_window = None
        self.service = RecognitionService(config, self.store, on_config_changed=self._save_config)
        self.automation_result = (None, False)
        self._automation_error_at = float("-inf")
        self.selected: WindowInfo | None = None

        self._processes: list[tuple[int, str, int]] = []
        self._windows: list[WindowInfo] = []
        self._worker = _Worker()
        self._annotation: AnnotationWindow | None = None
        self._manager: TemplateManagerWindow | None = None
        self._category_colors: dict[str, str] = {}
        self._preview_busy = False
        self._closing = False
        self._hover: tuple[int, int] | None = None  # 鼠标下面那个点的画面坐标
        self._last_state = self.service.state

        self._build()
        self._fill_from_config()
        self._update_controls()
        self._refresh_template_label()  # 启动时就要看得到模板库里有多少可用模板、有没有问题文件
        if self.refresh_processes():
            self._preselect_remembered_process()

    # ---------- 构建界面 ----------

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=3)

        target = ttk.LabelFrame(self, text="目标窗口", padding=(8, 4))
        target.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        row = ttk.Frame(target)
        row.pack(fill="x")
        ttk.Label(row, text="进程").pack(side="left")
        self.process_box = ttk.Combobox(row, state="readonly", width=30)
        self.process_box.pack(side="left", padx=(6, 14))
        self.process_box.bind("<<ComboboxSelected>>", lambda _event: self._on_select_process())
        ttk.Label(row, text="窗口").pack(side="left")
        self.window_box = ttk.Combobox(row, state="readonly", width=60)
        self.window_box.pack(side="left", padx=(6, 10))
        self.window_box.bind("<<ComboboxSelected>>", lambda _event: self._on_select_window())
        self.refresh_button = ttk.Button(row, text="刷新", command=self.refresh_lists)
        self.refresh_button.pack(side="left")
        ttk.Label(row, text="同名进程有多个实例时各占一项，请按 PID 选择；一个进程有多个窗口时要自己选", foreground=HINT_COLOR).pack(
            side="left", padx=(16, 0)
        )

        capture = ttk.LabelFrame(self, text="截图与采样", padding=(8, 4))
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
        self.text_button = ttk.Button(row, text="文字标注…", command=self.annotate_text, state="disabled")
        self.text_button.pack(side="left", padx=(0, 6))
        self._sync_areas()

        paned = ttk.PanedWindow(self, orient="horizontal")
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
        # 在画面上点一下是取点：坐标填进第二页“鼠标控制”。鼠标停在画面上时，状态栏末尾显示这个点的画面坐标。
        self.canvas.canvas.bind("<Button-1>", self._on_canvas_click, add="+")
        self.canvas.canvas.bind("<Motion>", self._on_canvas_motion, add="+")
        self.canvas.canvas.bind("<Leave>", lambda _event: self._set_hover(None), add="+")

        right = ttk.Frame(paned, padding=(8, 0, 0, 0))
        paned.add(right, weight=2)
        right.rowconfigure(1, weight=1)
        ttk.Label(right, text="检测结果", font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        result_columns = ("category", "score", "bbox", "center", "template")
        # 请求高度只有 5 行，多余空间由所在行的 weight 分配；这样窗口缩小到最小尺寸时内容仍放得下。
        self.results_tree = ttk.Treeview(right, columns=result_columns, show="headings", height=5)
        for name, text, width, stretch in (
            ("category", "类别", 180, False), ("score", "相似度", 64, False), ("bbox", "框 x, y, 宽x高", 148, False),
            ("center", "中心点", 90, False), ("template", "模板 / 文字", 96, True),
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

        controls = ttk.Frame(self, padding=(8, 2))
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

    def _fill_from_config(self) -> None:
        self._show_capture_settings()

    def _show_capture_settings(self) -> None:
        """让截图后端、区域和间隔输入框反映当前配置。"""
        capture_config = self.config.capture
        self.backend_box.current([BACKEND_LABELS[b] for b in BACKENDS].index(BACKEND_LABELS[capture_config.backend]))
        self._sync_areas(select=capture_config.area)
        self.interval_entry.delete(0, "end")
        self.interval_entry.insert(0, str(capture_config.interval_ms))

    # ---------- 目标窗口：下拉选择 ----------

    def _toplevel(self) -> tk.Misc:
        return self.winfo_toplevel()

    def refresh_lists(self) -> None:
        """重新列出有窗口的进程，以及这个进程现在的窗口。原来点“刷新”也会取消选择、只列候选。"""
        if self.refresh_processes():
            self._fill_windows()

    def refresh_processes(self) -> bool:
        """列出有可见顶层窗口的进程；枚举失败时返回 False。

        原来选中的进程已经不在了时，连同它选中的窗口一起取消。
        """
        previous = self.process_box.get()
        try:
            self._processes = list_processes_with_windows()
        except Exception as exc:  # noqa: BLE001 - 枚举失败不应让界面退出
            logger.exception("枚举进程失败")
            self._processes = []
            self.process_box.configure(values=[])
            self.process_box.set("")
            self._set_windows([])
            self.app.set_banner(f"列出进程失败: {exc}", "error")
            return False
        names = ["%s (%d)" % (name, pid) for pid, name, _count in self._processes]
        self.process_box.configure(values=names)
        if previous not in names:
            self.process_box.set("")
            self._clear_selection()
        return True

    def _selected_pid(self) -> int | None:
        index = self.process_box.current()
        return self._processes[index][0] if index >= 0 else None

    def _on_select_process(self) -> None:
        # 用户自己选了进程：它只有一个候选窗口时没有选错的可能，直接替用户选上；有多个仍然要用户自己选。
        self._fill_windows(select_single=True)

    def _fill_windows(self, note: str = "", *, select_single: bool = False) -> None:
        pid = self._selected_pid()
        if pid is None:
            self._set_windows([], note)
            return
        try:
            windows = list_windows_for_pid(pid)
        except Exception as exc:  # noqa: BLE001 - 枚举失败不应让界面退出
            logger.exception("枚举窗口失败 pid=%s", pid)
            self._set_windows([], f"枚举窗口失败: {exc}", level="error")
            return
        self._set_windows(windows, note or ("" if windows else f"PID {pid} 现在没有可见的顶层窗口"))
        if select_single and len(self._windows) == 1:
            self.window_box.current(0)
            self._on_select_window()

    def _set_windows(self, windows: list[WindowInfo], note: str = "", *, level: str | None = None) -> None:
        """列出候选窗口，并且取消原来的选择：一个进程可能有多个顶层窗口，取第一个可能不是用户想要的。

        横幅显示 note：不说级别时，有说明用警告色（和原来的提示一样），没有说明就清空。
        """
        self._windows = list(windows)
        self.window_box.configure(values=[_window_text(window) for window in self._windows])
        self.window_box.set("")
        self.selected = None
        self._update_controls()
        self.app.target_changed()
        self.app.set_banner(note, level or ("warning" if note else "info"))
        logger.info("窗口查找: %d 个候选", len(self._windows))

    def _on_select_window(self) -> None:
        index = self.window_box.current()
        if index < 0:
            return
        self.selected = self._windows[index]
        self.app.set_banner("", "info")
        self._update_controls()
        self.app.target_changed()

    def _clear_selection(self) -> None:
        if self.selected is None:
            return
        self.selected = None
        self.window_box.set("")
        self._update_controls()
        self.app.target_changed()

    def _preselect_remembered_process(self) -> None:
        """上次用过的进程名记在配置里：它只有一个实例时替用户选到那个进程，窗口仍然要用户自己选。"""
        wanted = self.config.target.process_name
        if not wanted:
            self._fill_windows("请在“进程”下拉框里选择目标进程，再在“窗口”下拉框里选择目标窗口")
            return
        matches = [
            index for index, (_pid, name, _count) in enumerate(self._processes) if _process_key(name) == _process_key(wanted)
        ]
        if len(matches) == 1:
            self.process_box.current(matches[0])
            self._fill_windows()
        elif matches:
            self._fill_windows(f"“{wanted}”有 {len(matches)} 个实例，请在“进程”下拉框里按 PID 选择")
        else:
            self._fill_windows(f"上次使用的进程“{wanted}”现在没有在运行，请在“进程”下拉框里重新选择")

    def select_window(self, handle: int) -> bool:
        """按句柄选中窗口（自检和自动化用）：它属于哪个进程，就把那个进程选到进程下拉框里。

        句柄已经不是一个窗口，或者它不在候选里（比如输入法这类辅助窗口）时返回 False，原来的选择不动。
        """
        try:
            info = describe_window(handle)
        except WindowLostError:
            return False
        self.refresh_processes()
        for index, (pid, _name, _count) in enumerate(self._processes):
            if pid != info.pid:
                continue
            try:
                candidates = [window.hwnd for window in list_windows_for_pid(pid)]
            except Exception:  # noqa: BLE001 - 选不了就是选不了，原因已经由刷新说明过或者很快会说明
                return False
            if handle not in candidates:
                return False
            self.process_box.current(index)
            self._fill_windows()
            self.window_box.current(candidates.index(handle))
            self._on_select_window()
            return True
        return False

    def _require_selection(self) -> WindowInfo | None:
        if self.selected is None:
            self.app.set_banner("请先在“窗口”下拉框中选择目标窗口", "warning")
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
            self.app.set_banner(f"采样间隔未修改: {exc}", "error")
            return
        self.config = self.service.config
        self.app.set_banner(f"采样间隔已设为 {interval} 毫秒：从下一个采样周期生效，并已保存", "info")

    # ---------- 画面上的点：取给第二页用 ----------

    def screen_rect(self) -> tuple[int, int, int, int] | None:
        """目标窗口当前被截取的区域在屏幕上的矩形；没有目标，或者窗口已经不在了时返回 None。"""
        if self.selected is None:
            return None
        left, top, right, bottom = capture_rect(self.selected.hwnd, self.area)
        return (left, top, right, bottom) if right > left and bottom > top else None

    def image_size(self) -> tuple[int, int] | None:
        size = self.canvas.image_size
        return None if size == (1, 1) else size

    def _image_point(self, event) -> tuple[int, int] | None:
        """鼠标下面那个点的画面坐标；不在画面里时返回 None。"""
        width, height = self.canvas.image_size
        if (width, height) == (1, 1):
            return None
        x, y = self.canvas.layout.canvas_to_image(*self.canvas.event_xy(event))
        return (x, y) if 0 <= x < width and 0 <= y < height else None

    def _on_canvas_click(self, event) -> None:
        point = self._image_point(event)
        if point is not None:
            self.app.pick_point(*point)

    def _on_canvas_motion(self, event) -> None:
        self._set_hover(self._image_point(event))

    def _set_hover(self, point: tuple[int, int] | None) -> None:
        if point != self._hover:
            self._hover = point
            self._refresh_metrics()

    def image_point_on_canvas(self, x: int, y: int) -> tuple[float, float]:
        """画面坐标 (x, y) 画在画布的哪个位置（自检用）。"""
        return self.canvas.layout.image_to_canvas(x, y)

    # ---------- 捕获 ----------

    def _capture_now(self, info: WindowInfo, on_done: Callable[..., None], *, transform=None) -> None:
        """在后台线程用当前后端截一帧；截图调用不放在界面线程。"""
        backend, area = self.backend, self.area
        full_content = self.config.capture.print_window_full_content

        def work():
            image = capture(info.hwnd, backend, area, expected_pid=info.pid, full_content=full_content)
            return transform(image) if transform is not None else image

        self._worker.run(work, on_done, self._show_async_error)

    def preview_capture(self) -> None:
        """截一帧并显示，让用户核对目标窗口、区域和画面内容。"""
        info = self._require_selection()
        if info is None:
            return
        self._preview_busy = True
        self._update_controls()
        self.app.set_banner(f"正在用 {self.backend_box.get()}/{self.area_box.get()} 捕获预览…", "info")
        scope = self._text_scope(info)

        def inspect(image):
            try:
                rules = self._text_rules(scope)
                reads, detections = TextRecognizer(rules).detect(image) if rules and not is_blank(image) else ((), ())
                return image, reads, detections, None
            except Exception as error:
                return image, (), (), str(error)

        def display(outcome):
            if self.selected != info or self._text_scope(info) != scope:
                self._preview_busy = False
                self._update_controls()
                return
            image, reads, detections, error = outcome
            self._show_preview(image, info)
            self._render_text(reads, error, detections, preview=True)

        self._capture_now(info, display, transform=inspect)

    def _show_preview(self, image, info: WindowInfo) -> None:
        self._preview_busy = False
        self._preview_snapshot = image, info.hwnd, self._text_scope(info)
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
            self.app.set_banner("；".join(notes) + "。请核对后端和区域，或换一个后端再预览。", "warning")
        else:
            self.app.set_banner(f"捕获成功: {width}x{height}（{self.backend_box.get()}/{self.area_box.get()}）", "info")
        self._update_controls()

    def _text_scope(self, info: WindowInfo) -> TextScope:
        # 进程退出时仍可核对快照；不使用可变的窗口标题作为标注键。
        process = get_process_name(info.pid) or f"pid-{info.pid}"
        return TextScope(_process_key(process), self.area, self.backend)

    def _text_rules(self, scope):
        return tuple(rule for rule in self.text_store.load() if rule.scope == scope)

    def text_categories(self):
        info = self.selected
        if info is None:
            return {}
        result, _ = self.automation_result
        size = result.image_size if result is not None and self.service.state is State.RUNNING else None
        return {rule.id: rule.label for rule in self._text_rules(self._text_scope(info))
                if rule.expected and (size is None or rule.size == size)}

    def annotate_text(self) -> None:
        if self.service.state is not State.STOPPED:
            self.app.set_banner("请先停止识别，再编辑文字标注。", "warning")
            return
        info = self._require_selection()
        if info is None:
            return
        snapshot = self._preview_snapshot
        scope = self._text_scope(info)
        if snapshot is None or snapshot[1:] != (info.hwnd, scope):
            self.app.set_banner("请先用当前窗口和捕获设置执行“预览捕获”。", "warning")
            return
        if self._text_window is not None and self._text_window.winfo_exists():
            self._text_window.destroy()
        self._text_window = TextAnnotation(self._toplevel(), snapshot[0], scope, self.text_store, self._worker)

    def _prepare_text_recognizer(self, info):
        rules = self._text_rules(self._text_scope(info))
        if rules:
            missing = {rule.language for rule in rules} - set(installed_languages())
            if missing:
                raise ValueError("Windows 未安装这些 OCR 识别语言：" + "、".join(sorted(missing)))
        self.service.text_recognizer = TextRecognizer(rules) if rules else None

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
            self.app.set_banner("还没有可用的画面：请先开始识别，或先“预览捕获”", "warning")
            return
        self._open_annotation(np.array(image, copy=True), title="标注（冻结的最新帧）", source_label="来源: 识别管线最新帧")

    def _open_annotation(self, image, *, title: str, source_label: str = "") -> None:
        validate_image(image, what="待标注画面")
        self._annotation = AnnotationWindow(
            self._toplevel(), image, self.store, title=title, source_label=source_label,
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
            self._prepare_text_recognizer(info)
        except Exception as exc:  # noqa: BLE001
            self.app.set_banner(f"无法使用该窗口: {exc}", "error")
            return
        if self._text_window is not None and self._text_window.winfo_exists():
            self._text_window.destroy()
        if self.service.state is State.WINDOW_LOST:
            try:
                self.service.attach_window(target)
            except (ServiceError, WindowLostError) as exc:
                self.app.set_banner(f"无法恢复采集: {exc}", "error")
                return
            self.app.set_banner("已恢复采集", "info")
            self._remember_target(info)
            return
        library = self.store.load(default_threshold=self.config.recognition.default_threshold)
        if not library.templates and self.service.text_recognizer is None:
            details = "\n".join(str(problem) for problem in library.problems[:8])
            messagebox.showwarning(
                "没有可用的模板",
                "模板库中没有可用的模板，请先“捕获并标注”框选对象并保存模板。"
                + (f"\n\n模板库问题:\n{details}" if details else ""),
                parent=self._toplevel(),
            )
            self.app.set_banner("没有可用的模板，无法开始识别", "error")
            return
        # 预览直接读取界面选择；采集服务则读取配置。启动前同步二者，避免
        # 用户预览的是 PrintWindow/window，实际采集却仍使用默认 Pillow/client。
        capture_config = replace(self.config.capture, backend=self.backend, area=self.area)
        if capture_config != self.config.capture:
            self._apply_config(replace(self.config, capture=capture_config))
        try:
            problems = self.service.start(target)
        except (ServiceError, WindowLostError) as exc:
            self.app.set_banner(f"无法开始识别: {exc}", "error")
            return
        self._remember_target(info)
        if problems:
            self.app.set_banner(f"识别已开始，但模板库有 {len(problems)} 个问题文件被跳过，详见日志", "warning")
        else:
            self.app.set_banner("识别中", "info")
        self._update_controls()

    def stop(self) -> None:
        self.automation_result = (None, False)
        stuck = self.service.stop()
        self.app.set_banner("识别已停止", "info")
        self._update_controls()
        if stuck:
            messagebox.showwarning(
                "线程未退出",
                f"停止时仍有线程未在超时内退出: {', '.join(stuck)}。\n"
                "它们可能卡在同步的截图调用上；程序不会强制结束线程。",
                parent=self._toplevel(),
            )

    def _remember_target(self, info: WindowInfo) -> None:
        """把目标进程名记进配置，下次启动时预选那个进程；窗口本身仍需用户明确选择。"""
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
        snapshot = self._preview_snapshot
        self.text_button.configure(state="normal" if not running and not self._preview_busy and
                                   snapshot is not None and self.selected is not None and
                                   self.selected.hwnd == snapshot[1] else "disabled")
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
        self._manager = TemplateManagerWindow(self._toplevel(), self.store, on_change=self._on_templates_changed)
        self._refresh_template_label()

    def open_settings(self) -> None:
        SettingsDialog(self._toplevel(), self.config, on_apply=self._apply_settings)

    def _apply_settings(self, new_config: AppConfig) -> None:
        problems = self.service.apply_config(new_config)
        self.config = self.service.config
        self._show_capture_settings()
        self.app.set_banner("识别设置已应用: 对后续帧生效，并已写入配置文件", "info")
        if problems:
            self.app.set_banner(f"设置已应用，但模板库有 {len(problems)} 个问题文件，详见日志", "warning")

    # ---------- 轮询：后台结果回到界面线程 ----------

    def poll(self) -> None:
        """主窗口每 50 毫秒调用一次。"""
        if self._closing:
            return
        self._poll_once()

    def _poll_once(self) -> None:
        self._worker.drain(self._show_async_error)
        latest_attention = None
        while True:
            status = self.service.take_status()
            if status is None:
                break
            if status.level == "error":
                self._automation_error_at = max(self._automation_error_at, status.at)
                self.automation_result = (None, False)
            # 横幅显示最近一条需要用户注意的信息；“问题已消除”的消息会替换掉之前的错误或警告。
            if status.level != "info" or status.clears_error:
                latest_attention = status
        lost = self.service.take_window_lost()
        if lost is not None:
            self._handle_window_lost(lost)
        update = self.service.take_update()
        if update is not None:
            self._render_update(update.result, update.image, update.text_reads, update.text_error)
        self._refresh_metrics()
        self._update_freeze_button()
        if latest_attention is not None:
            self.app.set_banner(latest_attention.message, latest_attention.level)
        # 按钮的可用状态跟随识别状态：开始/停止、窗口失效后的“继续识别”。
        if self.service.state is not self._last_state:
            self._last_state = self.service.state
            self._update_controls()

    def _render_update(self, result, image, text_reads=(), text_error=None) -> None:
        self.automation_result = (result, not text_error and result.captured_at_monotonic >= self._automation_error_at and not is_blank(image))
        height, width = image.shape[:2]
        specs = [
            (detection.bbox, self._color_for(detection.category_id),
             detection.recognized_text if detection.recognized_text is not None else f"{detection.category_name} {detection.score:.2f}")
            for detection in result.detections
        ]
        specs.extend((read.box, "#ffc857", read.text) for read in text_reads if not read.matched)
        self.canvas.set_image(image)
        self.canvas.set_overlays(specs)
        summary = f"帧 {result.frame_sequence} · {width}x{height} · {len(result.detections)} 个目标 · 识别 {result.processing_ms:.1f}ms"
        if text_error:
            summary += " · OCR 暂不可用"
        elif text_reads:
            summary += f" · OCR {len(text_reads)} 行"
        self.view_label.configure(text=summary)
        self._show_results(result)
        self._render_text(text_reads, text_error)

    def _render_text(self, reads, error, detections=(), *, preview=False):
        if preview:
            self.canvas.set_overlays((read.box, "#51d6aa" if read.matched else "#ffc857", read.text) for read in reads)
            for detection in detections:
                self._insert_detection(detection)
        for read in reads:
            if not read.matched:
                x, y, w, h = read.box
                self.results_tree.insert("", "end", values=(read.label, "OCR", f"{x}, {y}, {w}x{h}", "", read.text))
        if error:
            self.results_tree.insert("", "end", values=("文字识别暂不可用", "OCR", "", "", error))
            if preview:
                self.app.set_banner(f"图像预览已更新。文字识别失败。{error}", "warning")

    def _show_results(self, result) -> None:
        for item in self.results_tree.get_children():
            self.results_tree.delete(item)
        if result is None:
            return
        for detection in result.detections:
            self._insert_detection(detection)

    def _insert_detection(self, detection):
        x, y, width, height = detection.bbox
        center_x, center_y = detection.center
        text = detection.recognized_text
        self.results_tree.insert("", "end", values=(
            f"{detection.category_name} [{detection.category_id}]", "OCR" if text is not None else f"{detection.score:.3f}",
            f"{x}, {y}, {width}x{height}", f"{center_x}, {center_y}", detection.template_id if text is None else text,
        ))

    def _handle_window_lost(self, event: WindowLostEvent) -> None:
        """目标窗口失效：用识别服务重新枚举出的候选刷新窗口下拉框，提示用户重新选择，不替用户选择。"""
        self.automation_result = (None, False)
        self._clear_selection()
        self.refresh_processes()  # 进程还在就保持选中；进程也没了就连它一起清掉
        self._set_windows(list(event.candidates))
        self.app.set_banner(event.message + "。请在“窗口”下拉框中重新选择，然后点击“继续识别”。", "error")
        self._update_controls()
        messagebox.showwarning(
            "目标窗口已失效",
            event.message + "\n\n采集已暂停。请在“窗口”下拉框中重新选择目标窗口，然后点击“继续识别”。",
            parent=self._toplevel(),
        )

    def _color_for(self, category_id: str) -> str:
        if category_id not in self._category_colors:
            self._category_colors[category_id] = self.canvas.color_for(len(self._category_colors))
        return self._category_colors[category_id]

    def _refresh_metrics(self) -> None:
        stats = self.service.stats()
        image_size = self.canvas.image_size
        values = {
            "状态": stats.state.value,
            "模板": stats.template_count,
            "帧序号": stats.last_frame_sequence or "-",
            "画面尺寸": image_size if image_size != (1, 1) else "-",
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
        status = (
            f"{stats.state.value}   |   模板 {stats.template_count}   |   帧 {stats.last_frame_sequence or '-'}   |   "
            f"间隔 {stats.configured_interval_ms}ms（实测 {_format_ms(stats.measured_interval_ms)}）   |   "
            f"识别 {_format_ms(stats.processing_ms)}   |   帧龄 {_format_ms(stats.frame_age_ms)}   |   "
            f"丢弃 {stats.dropped}   |   拒绝 {stats.rejected}   |   命中 {stats.detection_count}"
        )
        if self._hover is not None:
            status += f"   |   鼠标 ({self._hover[0]}, {self._hover[1]})"
        self.app.set_status(status)

    def _update_freeze_button(self) -> None:
        wanted = "normal" if self.service.latest_image() is not None else "disabled"
        if str(self.freeze_button.cget("state")) != wanted:
            self.freeze_button.configure(state=wanted)

    def _show_async_error(self, exc: Exception) -> None:
        logger.error("操作失败: %s", exc)
        self.app.set_banner(f"操作失败: {exc}", "error")
        self._preview_busy = False
        self._update_controls()

    def close(self) -> list[str]:
        """停止识别线程；返回超时后仍未退出的线程名，由主窗口如实告知。不强制结束线程。"""
        self._closing = True
        return self.service.stop(timeout=3.0)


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
