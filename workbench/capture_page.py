"""第一页：窗口获取。选目标窗口，把截到的画面显示出来。"""

from __future__ import annotations

import queue
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, ttk

from PIL import Image, ImageTk

import comhost
import win32util
from capture_worker import Frame, Settings
from coordinates import ZOOM_OPTIONS, compute_layout, mapping_for

CANVAS_BACKGROUND = "#101418"
HINT_COLOR = "#666666"

# (组件里的名字, 下拉框里显示的说明)
BACKENDS = (
    ("print_window", "print_window（桌面的合成结果，屏幕外也能截）"),
    ("window_dc", "window_dc（窗口的绘图表面，只能截客户区）"),
    ("screen_region", "screen_region（屏幕上那一块，会被别的窗口挡住）"),
)
AREAS = (("client", "客户区"), ("window", "整个窗口"))
FRAME_RATES = (5, 10, 20)

NO_TARGET_HINT = "选一个目标窗口，然后点“开始”。在画面上点一下可以取坐标。"
TARGET_HINT = "点“开始”连续截图，或者点“截一张”。在画面上点一下可以取坐标。"


@dataclass(frozen=True)
class WindowRow:
    handle: int
    pid: int
    title: str
    text: str  # 下拉框里显示的文字


class CapturePage(ttk.Frame):
    """画面在后台线程里截（见 capture_worker），这里每 50 毫秒取一次最新的一帧来显示。"""

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent, padding=(8, 6))
        self.app = app
        self._processes: list[tuple[int, str]] = []
        self._windows: list[WindowRow] = []
        self._frame: Frame | None = None
        self._sequence = -1
        self._image: Image.Image | None = None
        self._photo: ImageTk.PhotoImage | None = None
        self._layout = None
        self._capturing = False
        self._shown = 0
        self._first_shown_at = 0.0
        self._build()
        self._update_controls()

    @property
    def capturing(self) -> bool:
        return self._capturing

    @property
    def shown_frames(self) -> int:
        return self._shown

    @property
    def frame(self) -> Frame | None:
        return self._frame

    @property
    def image(self) -> Image.Image | None:
        return self._image

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        target = ttk.LabelFrame(self, text="目标窗口", padding=(8, 4))
        target.grid(row=0, column=0, sticky="ew")
        ttk.Label(target, text="进程").pack(side="left")
        self.process_box = ttk.Combobox(target, state="readonly", width=30)
        self.process_box.pack(side="left", padx=(6, 10))
        ttk.Label(target, text="窗口").pack(side="left")
        self.window_box = ttk.Combobox(target, state="readonly", width=58)
        self.window_box.pack(side="left", padx=(6, 10))
        self.refresh_button = ttk.Button(target, text="刷新", command=self.refresh_lists)
        self.refresh_button.pack(side="left")
        self.process_box.bind("<<ComboboxSelected>>", lambda _event: self._fill_windows())
        self.window_box.bind("<<ComboboxSelected>>", lambda _event: self._select_window())

        settings = ttk.LabelFrame(self, text="截图", padding=(8, 4))
        settings.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(settings, text="后端").pack(side="left")
        self.backend_box = ttk.Combobox(settings, state="readonly", width=38, values=[text for _name, text in BACKENDS])
        self.backend_box.current(0)
        self.backend_box.pack(side="left", padx=(6, 10))
        ttk.Label(settings, text="区域").pack(side="left")
        self.area_box = ttk.Combobox(settings, state="readonly", width=8, values=[text for _name, text in AREAS])
        self.area_box.current(0)
        self.area_box.pack(side="left", padx=(6, 10))
        self.area_box.bind("<<ComboboxSelected>>", lambda _event: self._area_changed())
        ttk.Label(settings, text="帧率").pack(side="left")
        self.rate_box = ttk.Combobox(settings, state="readonly", width=9, values=["%d 帧/秒" % rate for rate in FRAME_RATES])
        self.rate_box.current(1)
        self.rate_box.pack(side="left", padx=(6, 10))
        ttk.Label(settings, text="缩放").pack(side="left")
        self.zoom_box = ttk.Combobox(settings, state="readonly", width=8, values=[name for name, _zoom in ZOOM_OPTIONS])
        self.zoom_box.current(0)
        self.zoom_box.pack(side="left", padx=(6, 10))
        self.backend_box.bind("<<ComboboxSelected>>", lambda _event: self._backend_changed())
        self.zoom_box.bind("<<ComboboxSelected>>", lambda _event: self._render())
        self.start_button = ttk.Button(settings, text="开始", command=self.toggle)
        self.start_button.pack(side="left")
        self.shot_button = ttk.Button(settings, text="截一张", command=self.shot_once)
        self.shot_button.pack(side="left", padx=(6, 0))
        self.save_button = ttk.Button(settings, text="保存当前画面…", command=self.save_frame)
        self.save_button.pack(side="left", padx=(6, 0))

        # 画面。滚动条只在画面超出可视区域的方向上出现。
        body = ttk.Frame(self)
        body.grid(row=2, column=0, sticky="nsew", pady=(6, 0))
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(body, background=CANVAS_BACKGROUND, highlightthickness=0, cursor="crosshair")
        self.v_scroll = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.h_scroll = ttk.Scrollbar(body, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.v_scroll.set, xscrollcommand=self.h_scroll.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas.bind("<Configure>", lambda _event: self._render())
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Enter>", lambda _event: self.canvas.bind_all("<MouseWheel>", self._on_wheel))
        self.canvas.bind("<Leave>", self._on_leave)
        self.canvas.bind("<Button-1>", self._on_click)

        self.info_label = ttk.Label(self, text=NO_TARGET_HINT, padding=(2, 3), foreground=HINT_COLOR)
        self.info_label.grid(row=3, column=0, sticky="ew")

    # ---- 选窗口 ----

    def refresh_lists(self) -> None:
        """重新列出有窗口的进程，以及所选进程的窗口。"""
        try:
            processes = self.app.com_call("列出进程", self.app.capture.ListProcessesWithWindows)
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            return
        self._processes = [(process.Pid, process.Name) for process in processes]
        names = ["%s (%d)" % (name, pid) for pid, name in self._processes]
        self.process_box["values"] = names
        if self.process_box.current() < 0 and names:
            self.process_box.current(0)
        self._fill_windows()

    def component_changed(self) -> None:
        """组件加载完了（或者没加载成）之后调用一次。"""
        self._update_controls()
        if self.app.capture is not None:
            self.refresh_lists()

    def _fill_windows(self) -> None:
        index = self.process_box.current()
        if index < 0:
            self._set_windows([])
            self.app.clear_target()
            return
        selected = self.window_box.current()
        previous = self._windows[selected].handle if selected >= 0 else None
        pid = self._processes[index][0]
        try:
            windows = self.app.com_call("列出窗口", self.app.capture.ListWindowsForPid, pid)
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            return
        rows = []
        for window in windows:
            title = window.DisplayTitle
            rows.append(WindowRow(window.Handle, window.Pid, title, "%s  ·  句柄 %d  ·  %d×%d" % (title, window.Handle, window.Width, window.Height)))
        self._set_windows(rows)
        if rows:
            self.window_box.current(0)
            if previous is not None:  # 刷新以后原来选的窗口还在，就继续选它
                for position, window in enumerate(rows):
                    if window.handle == previous:
                        self.window_box.current(position)
                        break
        self._select_window()

    def _set_windows(self, rows: list[WindowRow]) -> None:
        self._windows = rows
        self.window_box["values"] = [row.text for row in rows]
        if not rows:
            self.window_box.set("")

    def _select_window(self) -> None:
        index = self.window_box.current()
        if index < 0:
            self.app.clear_target()
        else:
            row = self._windows[index]
            self.app.set_target(row.handle, row.pid, row.title)
        self._update_controls()

    def select_window(self, handle: int) -> bool:
        """按句柄选中窗口。它属于别的进程时先查出进程，再刷新列表。选中返回 True。"""
        if self._select_handle(handle):
            return True
        try:
            info = self.app.com_call("查询窗口", self.app.capture.GetWindowInfo, handle)
        except comhost.ComponentError:
            return False
        self.refresh_lists()
        for index, (pid, _name) in enumerate(self._processes):
            if pid == info.Pid:
                self.process_box.current(index)
                self._fill_windows()
                return self._select_handle(handle)
        return False

    def _select_handle(self, handle: int) -> bool:
        for position, window in enumerate(self._windows):
            if window.handle == handle:
                self.window_box.current(position)
                self._select_window()
                return True
        return False

    # ---- 截图设置 ----

    def backend_value(self) -> str:
        return BACKENDS[self.backend_box.current()][0]

    def area_value(self) -> str:
        return AREAS[self.area_box.current()][0]

    def _zoom(self):
        return ZOOM_OPTIONS[self.zoom_box.current()][1]

    def _rate(self) -> int:
        return FRAME_RATES[self.rate_box.current()]

    def _backend_changed(self) -> None:
        # window_dc 只能截客户区。
        if self.backend_value() == "window_dc":
            self.area_box.current(0)
            self.area_box.configure(state="disabled")
        else:
            self.area_box.configure(state="readonly")
        self._area_changed()

    def _area_changed(self) -> None:
        self._frame = None  # 换了区域，手里这一帧的位置就不能再用来换算坐标了
        self._image = None
        self._render()
        self._update_info()

    def screen_rect(self, handle: int) -> tuple[int, int, int, int]:
        """目标窗口当前被截取的区域在屏幕上的矩形。手里有帧时按那一帧的区域算。"""
        area = self._frame.area if self._frame is not None else self.area_value()
        return win32util.client_rect(handle) if area == "client" else win32util.window_rect(handle)

    def image_size(self) -> tuple[int, int] | None:
        return (self._frame.width, self._frame.height) if self._frame is not None else None

    # ---- 开始、停止 ----

    def _settings(self) -> Settings:
        target = self.app.target
        if target is None:
            raise ValueError("请先在上面选择一个目标窗口")
        return Settings(target["handle"], target["pid"], self.backend_value(), self.area_value())

    def toggle(self) -> None:
        if self._capturing:
            self.stop()
        else:
            self.start()

    def start(self) -> bool:
        try:
            settings = self._settings()
        except ValueError as error:
            self.app.fail(str(error))
            return False
        self.app.worker.start_continuous(settings, 1.0 / self._rate())
        self._capturing = True
        self._shown = 0
        self._first_shown_at = 0.0
        self._update_controls()
        self.app.log("开始截图：%s / %s，%d 帧/秒" % (settings.backend, settings.area, self._rate()))
        return True

    def stop(self) -> None:
        if self._capturing:
            self.app.log("停止截图")
        self.app.worker.cancel()
        self._capturing = False
        self._update_controls()

    def shot_once(self) -> bool:
        try:
            settings = self._settings()
        except ValueError as error:
            self.app.fail(str(error))
            return False
        self._capturing = False
        self.app.worker.capture_once(settings)
        self._update_controls()
        return True

    def save_frame(self) -> None:
        if self._image is None:
            return
        path = filedialog.asksaveasfilename(
            parent=self,
            title="保存当前画面",
            defaultextension=".bmp",
            initialfile="capture.bmp",
            filetypes=[("BMP 图片", "*.bmp"), ("PNG 图片", "*.png")],
        )
        if not path:
            return
        try:
            self._image.save(path)
        except OSError as error:
            self.app.fail("保存画面失败：%s" % error)
            return
        self.app.log("画面已保存：%s" % path)
        self.app.banner("画面已保存。", "info")

    # ---- 界面线程每 50 毫秒来一次 ----

    def poll(self) -> None:
        while True:
            try:
                text, code = self.app.worker.errors.get_nowait()
            except queue.Empty:
                break
            self._capturing = False
            self._update_controls()
            self.app.fail(text)
            if code == comhost.WINDOW_LOST:
                self.forget_target()
        item = self.app.worker.take_latest()
        if item is not None and item[1] != self._sequence:
            self._sequence = item[1]
            self._set_frame(item[0])
        elif self._capturing:
            self._update_info()

    def forget_target(self) -> None:
        """目标窗口没了：下拉框里的选择去掉，两页都按没有目标处理。"""
        self.window_box.set("")
        self.app.clear_target()

    def target_changed(self) -> None:
        self._update_controls()
        self._update_info()

    def _set_frame(self, frame: Frame) -> None:
        self._frame = frame
        self._image = Image.frombuffer("RGB", (frame.width, frame.height), frame.pixels, "raw", "BGR", frame.stride, 1)
        self._shown += 1
        if self._shown == 1:
            self._first_shown_at = time.monotonic()
        self._render()
        self._update_info()
        self._update_controls()

    # ---- 显示 ----

    def render(self) -> None:
        self._render()

    def _render(self) -> None:
        if self._image is None:
            self.canvas.delete("all")
            self._photo = None
            self._layout = None
            return
        view = (self.canvas.winfo_width(), self.canvas.winfo_height())
        if view[0] < 4 or view[1] < 4:
            return
        layout = compute_layout(self._image.size, view, self._zoom())
        if layout.display_size == self._image.size:
            shown = self._image
        else:
            shown = self._image.resize(layout.display_size, Image.NEAREST if layout.scale >= 1 else Image.BOX)
        self._photo = ImageTk.PhotoImage(shown)
        self._layout = layout
        self.canvas.delete("all")
        self.canvas.create_image(layout.offset[0], layout.offset[1], anchor="nw", image=self._photo, tags=("frame",))
        overflow = (layout.display_size[0] > view[0], layout.display_size[1] > view[1])
        self.canvas.configure(
            scrollregion=(0, 0, max(layout.display_size[0], view[0]), max(layout.display_size[1], view[1]))
        )
        if overflow[0]:
            self.h_scroll.grid(row=1, column=0, sticky="ew")
        else:
            self.h_scroll.grid_remove()
        if overflow[1]:
            self.v_scroll.grid(row=0, column=1, sticky="ns")
        else:
            self.v_scroll.grid_remove()

    def _point_at(self, event) -> tuple[int, int, int, int] | None:
        """鼠标下面的点：(画面 x, 画面 y, 屏幕 x, 屏幕 y)；不在画面里时返回 None。"""
        if self._layout is None or self._frame is None or self._image is None:
            return None
        x, y = self._layout.canvas_to_image(self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))
        if not (0 <= x < self._image.width and 0 <= y < self._image.height):
            return None
        screen_x, screen_y = mapping_for(self._image.size, self._frame.rect).to_screen(x, y)
        return x, y, screen_x, screen_y

    def point_on_canvas(self, x: int, y: int) -> tuple[int, int]:
        """画面像素 (x, y) 画在画布的哪个位置（自检用）。"""
        return tuple(round(value) for value in self._layout.image_to_canvas(x, y))  # type: ignore[return-value]

    def _on_motion(self, event) -> None:
        point = self._point_at(event)
        if point is not None:
            self.info_label.configure(
                text="窗口坐标 (%d, %d)    屏幕坐标 (%d, %d)" % point, foreground=self.app.text_color
            )

    def _on_leave(self, _event) -> None:
        self.canvas.unbind_all("<MouseWheel>")
        self._update_info()

    def _on_click(self, event) -> None:
        point = self._point_at(event)
        if point is not None:
            self.app.pick_point(*point)

    def _on_wheel(self, event) -> None:
        self.canvas.yview_scroll(-int(event.delta / 120), "units")

    def _update_info(self) -> None:
        frame = self._frame
        if frame is None:
            if self.app.target is None:
                text, color = NO_TARGET_HINT, HINT_COLOR
            else:
                text, color = TARGET_HINT, HINT_COLOR
            self.info_label.configure(text=text, foreground=color)
            return
        text = "画面 %d×%d  ·  位置 (%d, %d)  ·  %s / %s  ·  已显示 %d 帧" % (
            frame.width, frame.height, frame.rect[0], frame.rect[1], frame.backend, frame.area, self._shown)
        if self._capturing and self._shown > 1:
            elapsed = time.monotonic() - self._first_shown_at
            if elapsed > 0:
                text += "，%.1f 帧/秒" % ((self._shown - 1) / elapsed)
        self.info_label.configure(text=text, foreground=self.app.text_color)

    def _update_controls(self) -> None:
        ready = self.app.target is not None and self.app.capture is not None
        self.refresh_button.configure(state="normal" if self.app.capture is not None else "disabled")
        self.start_button.configure(text="停止" if self._capturing else "开始", state="normal" if ready else "disabled")
        self.shot_button.configure(state="normal" if ready and not self._capturing else "disabled")
        self.save_button.configure(state="normal" if self._image is not None else "disabled")
