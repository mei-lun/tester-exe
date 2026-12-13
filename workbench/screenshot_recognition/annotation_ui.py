"""标注界面与模板管理：点一下选中整个对象、选/建类别、裁剪预览、保存和模板维护。

界面只做标注和存取模板库，不执行模板匹配。把对象从背景里分出来的算法在 object_selection 里。
"""
from __future__ import annotations

import logging
import tkinter as tk
from tkinter import messagebox, simpledialog
from tkinter import ttk
from typing import Callable

import cv2
import numpy as np
from PIL import Image, ImageTk

from .canvas_view import (
    ZOOM_OPTIONS,
    FrameCanvas,
    bbox_from_image_points,
    format_scale,
)
from .models import Bbox, validate_image
from .object_selection import (
    FrameOutlines,
    Selection,
    SelectionError,
    refine_selection,
    select_by_box,
    select_by_click,
)
from .template_store import (
    Category,
    TemplateRecord,
    TemplateStore,
    TemplateStoreError,
    template_quality,
)

logger = logging.getLogger(__name__)

PREVIEW_SIZE = (248, 150)
THUMBNAIL_SIZE = (136, 76)
ERROR_COLOR = "#b00020"
OK_COLOR = "#1a7f37"
HINT_COLOR = "#666666"
SELECTED_COLOR = "#006064"
OUTLINE_COLOR = (255, 240, 0)  # 选区轮廓（BGR，青黄色）
KEEP_FACTOR = 0.4  # 没选中的画面压暗到原来的这么多倍
CHECKER_SIZE = 6  # 预览里棋盘格一格的像素数
CHECKER_DARK = np.array([62, 68, 76], np.uint8)
CHECKER_LIGHT = np.array([118, 126, 136], np.uint8)
SHIFT_MASK = 0x0001  # Tk 的 event.state 里 Shift 的位
CONTROL_MASK = 0x0004

HINT = (
    "在对象上点一下就选中整个对象（背景不计入模板）。按住 Shift 点一下补上漏掉的部分，"
    "在选区里点一下去掉多余的部分；也可以拖一个框，按框自动贴合。Esc 清除选区，Ctrl+S 保存"
)


def _heading(parent: tk.Misc, text: str) -> ttk.Label:
    return ttk.Label(parent, text=text, font=("Microsoft YaHei UI", 10, "bold"))


def on_checkerboard(image: np.ndarray, mask: np.ndarray | None) -> np.ndarray:
    """把带掩膜的图像合成到棋盘格上：不属于对象的地方露出棋盘格，一眼看得出哪些像素会进模板。"""
    if mask is None:
        return image
    height, width = image.shape[:2]
    dark = ((np.indices((height, width)) // CHECKER_SIZE).sum(axis=0) % 2 == 0)[..., None]
    board = np.where(dark, CHECKER_DARK, CHECKER_LIGHT)
    return np.where(mask[..., None], image, board)


def _to_photo(image: np.ndarray, box: tuple[int, int]) -> ImageTk.PhotoImage:
    """把裁剪缩进 box 显示；放大用最近邻，便于看清像素。"""
    rgb = cv2.cvtColor(np.ascontiguousarray(image), cv2.COLOR_BGR2RGB)
    pil_image = Image.fromarray(rgb)
    width, height = pil_image.size
    ratio = min(box[0] / width, box[1] / height, 8.0)
    size = (max(1, int(width * ratio)), max(1, int(height * ratio)))
    resample = Image.Resampling.NEAREST if ratio >= 1 else Image.Resampling.BOX
    return ImageTk.PhotoImage(pil_image.resize(size, resample))


class _CategoryCreator(ttk.Frame):
    """“新建类别”输入区：显示名必填，ID 可选（不填由程序生成）。"""

    def __init__(
        self, parent: tk.Misc, store: TemplateStore, on_created: Callable[[Category], None]
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._on_created = on_created
        self.error_callback: Callable[[str], None] | None = None
        ttk.Label(self, text="新类别名称").pack(side="left")
        self.name_entry = ttk.Entry(self, width=16)
        self.name_entry.pack(side="left", padx=(4, 10))
        self.name_entry.bind("<Return>", lambda _event: self.create())
        ttk.Label(self, text="ID(可选)").pack(side="left")
        self.id_entry = ttk.Entry(self, width=14)
        self.id_entry.pack(side="left", padx=(4, 10))
        ttk.Button(self, text="新建类别", command=self.create).pack(side="left")

    def create(self) -> Category | None:
        """校验并创建类别；失败时通过 error_callback 报告并返回 None。"""
        try:
            category = self._store.create_category(
                self.name_entry.get(), category_id=self.id_entry.get().strip() or None
            )
        except TemplateStoreError as exc:
            if self.error_callback is not None:
                self.error_callback(str(exc))
            return None
        self.name_entry.delete(0, "end")
        self.id_entry.delete(0, "end")
        self._on_created(category)
        return category


class AnnotationWindow(tk.Toplevel):
    """在一帧冻结的画面上点选对象、选类别并保存模板。

    鼠标坐标由 FrameCanvas 映射回原图；界面缩放只影响显示，不改变模板像素。
    点一下得到的是对象的外接框加掩膜（哪些像素属于对象），保存时只有对象像素进模板。
    勾选“按矩形选区”后回到只拖框、不做分离的方式。
    """

    def __init__(
        self,
        master: tk.Misc,
        image: np.ndarray,
        store: TemplateStore,
        *,
        title: str = "标注",
        source_label: str = "",
        save_source: bool = False,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(master)
        validate_image(image, what="待标注画面")
        self.image = np.array(image, copy=True)
        self.store = store
        self.save_source = save_source
        self.on_change = on_change
        self._categories: list[Category] = []
        # 选区以原图坐标保存：缩放或窗口尺寸变化不会改变选中的像素。
        self._selection: Selection | None = None
        self._rectangular = False  # 当前选区是不是不分离对象的矩形
        self._outlines: FrameOutlines | None = None  # 这张画面的区域划分，第一次点选时建立
        self._click_point: tuple[int, int] | None = None  # 最近一次点选的位置：选内/选外一层从它出发
        self._level = 0
        self._press_point: tuple[int, int] | None = None  # 正在拖动的框的起点
        self._drag_box: Bbox | None = None
        self._rubber_item: int | None = None
        self._photo: ImageTk.PhotoImage | None = None
        self._manager: TemplateManagerWindow | None = None

        self.title(title)
        self.minsize(900, 600)
        self.geometry("1200x780")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)

        # 左侧：画面
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)
        toolbar = ttk.Frame(left, padding=(6, 4))
        toolbar.pack(fill="x")
        for label, zoom in ZOOM_OPTIONS:
            ttk.Button(
                toolbar, text=label, width=8, command=lambda z=zoom: self.set_zoom(z)
            ).pack(side="left", padx=(0, 4))
        self.scale_label = ttk.Label(toolbar, text="")
        self.scale_label.pack(side="left", padx=(10, 0))
        if source_label:
            ttk.Label(toolbar, text=source_label, foreground=HINT_COLOR).pack(side="left", padx=(12, 0))
        ttk.Label(left, text=HINT, padding=(6, 0, 6, 4), wraplength=820, justify="left").pack(fill="x")
        self.canvas = FrameCanvas(
            left,
            on_select_start=self._on_press,
            on_select_drag=self._on_drag,
            on_select_end=self._on_release,
            on_layout_change=self._on_layout_change,
        )
        self.canvas.pack(fill="both", expand=True)

        # 右侧：选区信息、类别和保存
        right = ttk.Frame(body, padding=10, width=320)
        right.pack(side="right", fill="y")
        right.pack_propagate(False)
        right.columnconfigure(0, weight=1)

        _heading(right, "选区").grid(row=0, column=0, sticky="w")
        self.info_label = ttk.Label(right, text="", wraplength=290)
        self.info_label.grid(row=1, column=0, sticky="w", pady=(2, 6))
        # ttk.Label 没有像素高度选项，预览区用固定尺寸的 tk.Label 留出位置。
        self.preview_label = tk.Label(
            right, text="裁剪预览", anchor="center", bd=1, relief="groove",
            width=PREVIEW_SIZE[0], height=PREVIEW_SIZE[1],
            background="#000000", foreground="#8a97a3",
        )
        self.preview_label.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        self.warning_label = ttk.Label(right, text="", wraplength=290, foreground="#b36200")
        self.warning_label.grid(row=3, column=0, sticky="w")

        steps = ttk.Frame(right)
        steps.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(steps, text="选内一层", command=lambda: self.step_level(-1)).pack(side="left", expand=True, fill="x")
        ttk.Button(steps, text="选外一层", command=lambda: self.step_level(1)).pack(side="left", expand=True, fill="x", padx=(4, 0))
        ttk.Button(steps, text="清除选区", command=self.clear_selection).pack(side="left", expand=True, fill="x", padx=(4, 0))
        self.keep_rectangle = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            right, text="按矩形选区（不分离对象，背景也会进模板）", variable=self.keep_rectangle
        ).grid(row=5, column=0, sticky="w", pady=(6, 0))

        ttk.Separator(right).grid(row=6, column=0, sticky="ew", pady=10)
        _heading(right, "类别").grid(row=7, column=0, sticky="w")
        self.category_box = ttk.Combobox(right, state="readonly")
        self.category_box.grid(row=8, column=0, sticky="ew", pady=(2, 4))
        self.category_box.bind("<<ComboboxSelected>>", lambda _event: self._update_selection())
        self.creator = _CategoryCreator(right, store, self._on_category_created)
        self.creator.grid(row=9, column=0, sticky="w", pady=(2, 4))
        ttk.Label(
            right, text="同一类别的不同姿态（站立、移动、攻击）都选同一个类别"
        ).grid(row=10, column=0, sticky="w")
        ttk.Label(right, text="备注(可选)").grid(row=11, column=0, sticky="w", pady=(8, 0))
        self.note_entry = ttk.Entry(right)
        self.note_entry.grid(row=12, column=0, sticky="ew", pady=(2, 4))
        self.save_button = ttk.Button(right, text="保存为模板", command=self.save_template, state="disabled")
        self.save_button.grid(row=13, column=0, sticky="ew", pady=(6, 2))
        self.status_label = ttk.Label(right, text="", wraplength=290)
        self.status_label.grid(row=14, column=0, sticky="w", pady=(2, 10))

        ttk.Separator(right).grid(row=15, column=0, sticky="ew", pady=4)
        ttk.Button(right, text="模板管理…", command=self.open_manager).grid(row=16, column=0, sticky="ew", pady=(4, 0))
        ttk.Button(right, text="关闭", command=self.destroy).grid(row=17, column=0, sticky="ew", pady=(4, 0))

        self.bind("<Escape>", lambda _event: self.clear_selection())
        self.bind("<Control-s>", lambda _event: self.save_template())
        self.creator.error_callback = self._show_error

        self._refresh_categories()
        self.canvas.set_image(self.image)
        self._update_selection()

    # ---------- 状态 ----------

    @property
    def image_size(self) -> tuple[int, int]:
        height, width = self.image.shape[:2]
        return (width, height)

    @property
    def bbox(self) -> Bbox | None:
        """当前选区在原图中的 (x, y, width, height)；没有有效选区时为 None。"""
        if self._selection is None:
            return None
        x0, y0, x1, y1 = self._selection.bbox
        return (x0, y0, x1 - x0, y1 - y0)

    @property
    def selection(self) -> Selection | None:
        """当前选中的对象（外接框和掩膜）；没有选区时为 None。"""
        return self._selection

    @property
    def rectangular(self) -> bool:
        """当前选区是不是不分离对象的矩形（背景也会进模板）。"""
        return self._rectangular

    def current_crop(self) -> np.ndarray | None:
        """当前选区对应的原图像素裁剪；没有选区时为 None。"""
        if self._selection is None:
            return None
        return self._selection.crop(self.image)

    def current_mask(self) -> np.ndarray | None:
        """当前选区里属于对象的像素（True）；矩形选区或者没有选区时为 None。"""
        if self._selection is None or self._rectangular:
            return None
        return self._selection.mask

    def selected_category(self) -> Category | None:
        index = self.category_box.current()
        if index < 0 or index >= len(self._categories):
            return None
        return self._categories[index]

    @property
    def status(self) -> str:
        return str(self.status_label.cget("text"))

    def _show_error(self, text: str) -> None:
        self.status_label.configure(text=text, foreground=ERROR_COLOR)

    def _show_status(self, text: str) -> None:
        self.status_label.configure(text=text, foreground=OK_COLOR)

    # ---------- 缩放 ----------

    def set_zoom(self, zoom: float | None) -> None:
        """切换缩放并保持选区不变。"""
        self.canvas.set_zoom(zoom)

    def _on_layout_change(self) -> None:
        self.scale_label.configure(
            text=f"原图 {self.image_size[0]}x{self.image_size[1]}   显示 {format_scale(self.canvas.layout.scale)}"
        )
        self._redraw_rubber_band()

    # ---------- 类别 ----------

    def _refresh_categories(self, select_id: str | None = None) -> None:
        self._categories = self.store.list_categories()
        values = []
        selected = 0
        for index, category in enumerate(self._categories):
            suffix = "" if category.enabled else "（已停用）"
            values.append(f"{category.name} [{category.id}]{suffix}")
            if category.id == select_id:
                selected = index
        self.category_box.configure(values=values)
        if values:
            self.category_box.current(selected)
        else:
            self.category_box.set("")

    def _on_category_created(self, category: Category) -> None:
        self._refresh_categories(select_id=category.id)
        self._update_selection()
        if self.on_change is not None:
            self.on_change()
        self._show_status(f"已新建类别 {category.name} [{category.id}]")

    # ---------- 鼠标 ----------

    def _on_press(self, cx: float, cy: float, _state: int = 0) -> None:
        self._press_point = self._to_image_point(cx, cy)

    def _on_drag(self, cx: float, cy: float, _state: int = 0) -> None:
        if self._press_point is None:
            return
        self._drag_box = bbox_from_image_points(self._press_point, self._to_image_point(cx, cy), self.image_size)
        self._redraw_rubber_band()

    def _on_release(self, cx: float, cy: float, state: int = 0) -> None:
        if self._press_point is None:
            return
        start, self._press_point, self._drag_box = self._press_point, None, None
        end = self._to_image_point(cx, cy)
        box = bbox_from_image_points(start, end, self.image_size)
        if box is None:  # 没有拖动：是一次点击
            self._handle_click(start, state)
        else:
            self._handle_drag(box)
        self._redraw_rubber_band()

    def _to_image_point(self, cx: float, cy: float) -> tuple[int, int]:
        return self.canvas.layout.canvas_to_image(cx, cy)

    def _handle_click(self, point: tuple[int, int], state: int) -> None:
        """一次点击：在选区里（或按住 Ctrl）是去掉点到的部分，按住 Shift 是补上，其余情况是重新选对象。"""
        if self.keep_rectangle.get():
            self._show_error("按矩形选区时请在画面上拖一个框")
            return
        if self._outlines is None:
            self._outlines = FrameOutlines(self.image)
        shift = bool(state & SHIFT_MASK)
        selected = self._selection is not None and not self._rectangular
        inside = bool(selected and self._selection.contains(point))
        try:
            if selected and (shift or inside or state & CONTROL_MASK):
                adding = shift and not inside  # 按住 Shift 点在选区外面：把点到的部分补进来；其余情况是去掉
                selection = refine_selection(
                    self.image, self._selection,
                    add=[point] if adding else (),
                    remove=[] if adding else [point],
                    outlines=self._outlines,
                )
                message = "已补上点到的部分" if adding else "已去掉点到的部分"
            else:
                selection = select_by_click(self.image, point, outlines=self._outlines)
                self._click_point, self._level = point, 0
                message = "已选中整个对象；漏了或多选了就按住 Shift 点击补上、点一下去掉"
        except SelectionError as exc:
            self._show_error(str(exc))
            return
        self._set_selection(selection, message)

    def _handle_drag(self, box: Bbox) -> None:
        """拖了一个框：勾选“按矩形选区”时就是这块矩形；否则按框里的颜色把对象贴合出来。"""
        if self.keep_rectangle.get():
            self._set_selection(Selection(self._box_bounds(box), np.ones((box[3], box[2]), bool)), "已按矩形选中", rectangular=True)
            return
        try:
            selection = select_by_box(self.image, self._box_bounds(box))
        except SelectionError as exc:
            self._show_error(str(exc))
            return
        self._set_selection(selection, "已按框自动贴合对象；不准的话按住 Shift 点击补上，或点一下多余的部分去掉")

    @staticmethod
    def _box_bounds(box: Bbox) -> tuple[int, int, int, int]:
        """(x, y, width, height) → (x0, y0, x1, y1)。"""
        return box[0], box[1], box[0] + box[2], box[1] + box[3]

    def step_level(self, delta: int) -> None:
        """选内一层 / 选外一层：从最近一次点选的位置出发，换一个层级重新选。已经到头时提示用户。"""
        if self._click_point is None:
            self._show_error("请先在对象上点一下，再选内一层或选外一层")
            return
        try:
            selection = select_by_click(
                self.image, self._click_point, level=self._level + delta, outlines=self._outlines
            )
        except SelectionError as exc:
            self._show_error(str(exc))
            return
        current = self._selection
        if current is not None and selection.bbox == current.bbox and selection.area == current.area:
            self._show_error(f"已经是最{'外' if delta > 0 else '内'}面的一层")
            return
        self._level += delta
        self._set_selection(
            selection, f"已选{'外' if delta > 0 else '内'}一层；不准的话按住 Shift 点击补上、点一下去掉"
        )

    def clear_selection(self) -> None:
        self._set_selection(None, "")

    def _set_selection(self, selection: Selection | None, message: str, *, rectangular: bool = False) -> None:
        self._selection = selection
        self._rectangular = rectangular or selection is None
        if message:
            self._show_status(message)
        self.canvas.set_image(self._display_image())
        self._update_selection()

    def _display_image(self) -> np.ndarray:
        """用于显示的画面：选了对象时把不属于对象的像素压暗，并在对象四周描一圈轮廓。"""
        selection = self._selection
        if selection is None or self._rectangular:
            return self.image
        display = (self.image * KEEP_FACTOR).astype(np.uint8)
        x0, y0, x1, y1 = selection.bbox
        display[y0:y1, x0:x1][selection.mask] = self.image[y0:y1, x0:x1][selection.mask]
        # 轮廓画在对象外侧那一圈上，不遮住对象自己的像素
        ring = cv2.dilate(selection.mask.astype(np.uint8), np.ones((3, 3), np.uint8))
        contours, _hierarchy = cv2.findContours(ring, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
        cv2.drawContours(display, contours, -1, OUTLINE_COLOR, 1, offset=(x0, y0))
        return display

    def _update_selection(self) -> None:
        bbox = self.bbox
        self._redraw_rubber_band()
        selection = self._selection
        if bbox is None or selection is None:
            self.info_label.configure(text="尚未选中。在对象上点一下，或者拖一个框把它框住。")
            self.preview_label.configure(image="", text="裁剪预览")
            self._photo = None
            self.warning_label.configure(text="")
            self.save_button.configure(state="disabled")
            return
        crop = selection.crop(self.image)
        mask = None if self._rectangular else selection.mask
        if mask is None:
            self.info_label.configure(
                text=f"矩形选区  原图坐标 x={bbox[0]}, y={bbox[1]}   大小 {bbox[2]}x{bbox[3]} 像素（含背景）"
            )
        else:
            self.info_label.configure(
                text=f"对象  原图坐标 x={bbox[0]}, y={bbox[1]}   大小 {bbox[2]}x{bbox[3]} 像素，"
                f"其中对象 {selection.area} 像素（背景不计入模板）"
            )
        self._photo = _to_photo(on_checkerboard(crop, mask), PREVIEW_SIZE)
        self.preview_label.configure(image=self._photo, text="")
        self.warning_label.configure(text="\n".join(template_quality(crop, mask)))
        self.save_button.configure(state="normal" if self._categories else "disabled")

    def _redraw_rubber_band(self) -> None:
        widget = self.canvas.canvas
        if self._rubber_item is not None:
            widget.delete(self._rubber_item)
            self._rubber_item = None
        bbox = self._drag_box if self._drag_box is not None else (self.bbox if self._rectangular else None)
        if bbox is None:
            return
        # 橡皮筋贴齐原图像素边界：界面上看到的范围就是将被裁剪的像素。
        x1, y1 = self.canvas.layout.image_to_canvas(bbox[0], bbox[1])
        x2, y2 = self.canvas.layout.image_to_canvas(bbox[0] + bbox[2], bbox[1] + bbox[3])
        self._rubber_item = widget.create_rectangle(
            x1, y1, x2, y2, outline="#00e5ff", width=2, dash=(4, 2)
        )
        widget.tag_raise(self._rubber_item)

    # ---------- 保存 ----------

    def save_template(self) -> str | None:
        """把当前选区保存到所选类别；成功返回模板 ID，失败显示原因并返回 None。

        只保存用户明确选中并指定了类别的对象；识别结果不会自动回流成模板。
        分离出对象的选区只把对象像素存进模板（带透明通道）。
        """
        if self._selection is None:
            self._show_error("请先在对象上点一下，或者拖一个框把它框住")
            return None
        category = self.selected_category()
        if category is None:
            self._show_error("请选择类别，或先新建类别")
            return None
        bbox = self.bbox
        try:
            record = self.store.add_template(
                self.current_crop(),
                category.id,
                source_size=self.image_size,
                bbox=bbox,
                note=self.note_entry.get().strip(),
                source_image=self.image if self.save_source else None,
                mask=self.current_mask(),
            )
        except (TemplateStoreError, ValueError) as exc:
            self._show_error(f"保存失败: {exc}")
            return None
        if self.on_change is not None:
            self.on_change()
        kind = "仅对象" if record.masked else "含背景"
        self._show_status(f"已保存 {record.template_id} → {category.name}（{record.width}x{record.height}，{kind}）")
        self.note_entry.delete(0, "end")
        self.clear_selection()
        return record.template_id

    # ---------- 模板管理 ----------

    def open_manager(self) -> None:
        if self._manager is not None and self._manager.winfo_exists():
            self._manager.lift()
            return
        self._manager = TemplateManagerWindow(self, self.store, on_change=self._on_library_changed)

    def _on_library_changed(self) -> None:
        self._refresh_categories()
        self._update_selection()
        if self.on_change is not None:
            self.on_change()


class TemplateManagerWindow(tk.Toplevel):
    """检查模板缩略图和类别清单：新建/重命名/停用类别、设置类别阈值、删除模板。

    所有删除操作都先弹出确认；任何改动都会调用 on_change，让识别方重新加载模板。
    只存了对象的模板在棋盘格上显示，不属于对象的像素是透明的。
    """

    def __init__(
        self, master: tk.Misc, store: TemplateStore, *, on_change: Callable[[], None] | None = None
    ) -> None:
        super().__init__(master)
        self.store = store
        self.on_change = on_change
        self._photos: list[ImageTk.PhotoImage] = []
        self._selected_widget: tk.Widget | None = None

        self.title("模板管理")
        self.geometry("960x680")
        self.minsize(760, 520)

        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        self.creator = _CategoryCreator(top, store, self._on_category_created)
        self.creator.pack(side="left")
        self.creator.error_callback = self._show_error

        outer = ttk.Frame(self)
        outer.pack(fill="both", expand=True)
        self.scroll_canvas = tk.Canvas(outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=self.scroll_canvas.yview)
        self.scroll_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.scroll_canvas.pack(side="left", fill="both", expand=True)
        self.content = ttk.Frame(self.scroll_canvas)
        self._window = self.scroll_canvas.create_window((0, 0), window=self.content, anchor="nw")
        self.content.bind("<Configure>", self._on_content_resize)
        self.scroll_canvas.bind("<Configure>", self._on_canvas_resize)
        # 内容区里全是子控件，滚轮事件只会发给它们，所以在本窗口内统一转给滚动画布。
        self.scroll_canvas.bind_all("<MouseWheel>", self._on_mouse_wheel, add="+")

        bottom = ttk.Frame(self, padding=8)
        bottom.pack(fill="x")
        self.status_label = ttk.Label(bottom, text="", wraplength=720)
        self.status_label.pack(side="left")
        ttk.Button(bottom, text="刷新", command=self.refresh).pack(side="right", padx=(6, 0))
        ttk.Button(bottom, text="关闭", command=self._close).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._close)
        self.refresh()

    @property
    def status(self) -> str:
        return str(self.status_label.cget("text"))

    def _close(self) -> None:
        self.scroll_canvas.unbind_all("<MouseWheel>")
        self.destroy()

    def _show_error(self, text: str) -> None:
        self.status_label.configure(text=text, foreground=ERROR_COLOR)

    def _show_status(self, text: str) -> None:
        self.status_label.configure(text=text, foreground=OK_COLOR)

    def _on_content_resize(self, _event) -> None:
        self.scroll_canvas.configure(scrollregion=self.scroll_canvas.bbox("all"))

    def _on_canvas_resize(self, event) -> None:
        self.scroll_canvas.itemconfigure(self._window, width=event.width)

    def _on_mouse_wheel(self, event) -> None:
        if str(event.widget).startswith(str(self)):
            self.scroll_canvas.yview_scroll(int(-event.delta / 120), "units")

    # ---------- 构建 ----------

    def refresh(self) -> None:
        """按模板库当前内容重建列表。"""
        for child in self.content.winfo_children():
            child.destroy()
        self._photos = []
        self._selected_widget = None
        categories = self.store.list_categories()
        if not categories:
            ttk.Label(
                self.content,
                text="还没有类别。在上方输入名称新建一个，再到标注界面点选对象并保存模板。",
                padding=10,
            ).pack(anchor="w")
        for category in categories:
            self._build_category(category)

    def _build_category(self, category: Category) -> None:
        frame = ttk.LabelFrame(self.content, text=f"{category.name}    [{category.id}]", padding=8)
        frame.pack(fill="x", padx=8, pady=6)
        header = ttk.Frame(frame)
        header.pack(fill="x")

        enabled_var = tk.BooleanVar(value=category.enabled)

        def toggle() -> None:
            enabled = bool(enabled_var.get())
            self.store.set_category_enabled(category.id, enabled)
            self._changed(f"类别 {category.name} 已{'启用' if enabled else '停用'}")

        ttk.Checkbutton(header, text="启用", variable=enabled_var, command=toggle).pack(side="left")

        ttk.Label(header, text="阈值").pack(side="left", padx=(16, 4))
        threshold_entry = ttk.Entry(header, width=7)
        threshold_entry.insert(0, "" if category.threshold is None else f"{category.threshold:g}")
        threshold_entry.pack(side="left")

        def apply_threshold() -> None:
            text = threshold_entry.get().strip()
            try:
                threshold = None if text == "" else float(text)
                if threshold is not None and not 0 <= threshold <= 1:
                    raise ValueError
                self.store.set_category_threshold(category.id, threshold)
            except ValueError:
                self._show_error("阈值必须是 [0, 1] 内的数字；留空表示使用默认阈值")
                return
            except TemplateStoreError as exc:
                self._show_error(str(exc))
                return
            self._changed(f"类别 {category.name} 的阈值已更新")

        ttk.Button(header, text="应用阈值", command=apply_threshold).pack(side="left", padx=(2, 0))
        ttk.Label(header, text="留空 = 默认", foreground=HINT_COLOR).pack(side="left", padx=(6, 16))

        def rename() -> None:
            new_name = simpledialog.askstring(
                "重命名类别",
                f"“{category.name}”的新显示名（ID 不变）:",
                initialvalue=category.name,
                parent=self,
            )
            if not new_name or not new_name.strip():
                return
            try:
                updated = self.store.rename_category(category.id, new_name)
            except TemplateStoreError as exc:
                self._show_error(str(exc))
                return
            self._changed(f"类别已重命名为 {updated.name}")

        ttk.Button(header, text="重命名", command=rename).pack(side="left")
        ttk.Button(header, text="删除类别", command=lambda: self.delete_category(category)).pack(
            side="left", padx=(6, 0)
        )

        records = self.store.list_templates(category.id)
        if not records:
            ttk.Label(frame, text="还没有模板", foreground=HINT_COLOR).pack(anchor="w", pady=(6, 0))
            return
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(6, 0))
        for record in records:
            self._build_thumbnail(row, record)

    def _build_thumbnail(self, parent: tk.Misc, record: TemplateRecord) -> None:
        tile = tk.Frame(parent, bd=1, relief="solid", padx=4, pady=4, background="#000000")
        tile.pack(side="left", padx=4, pady=2)

        caption = f"{record.template_id}\n{record.width}x{record.height}" + ("  仅对象" if record.masked else "")
        try:
            image, mask = self.store.load_masked_image(record)
        except TemplateStoreError:
            image = None
            caption = f"{record.template_id}\n无法读取图片"
        if image is not None:
            photo = _to_photo(on_checkerboard(image, mask), THUMBNAIL_SIZE)
            self._photos.append(photo)
            image_label = ttk.Label(tile, image=photo)
            image_label.pack()
            image_label.bind("<Button-1>", lambda _event: self._select(tile, record))
        label = ttk.Label(tile, text=caption, anchor="center", justify="center", padding=2)
        label.pack()
        label.bind("<Button-1>", lambda _event: self._select(tile, record))
        ttk.Button(tile, text="删除", command=lambda: self.delete_template(record)).pack(pady=(4, 0))

    def _select(self, tile: tk.Widget, record: TemplateRecord) -> None:
        if self._selected_widget is not None and self._selected_widget.winfo_exists():
            self._selected_widget.configure(background="#000000")
        self._selected_widget = tile
        tile.configure(background=SELECTED_COLOR)
        kind = "仅对象像素" if record.masked else "含背景"
        self._show_status(f"已选中 {record.template_id}（{record.category_id}，{record.width}x{record.height}，{kind}）")

    # ---------- 操作 ----------

    def delete_template(self, record: TemplateRecord) -> bool:
        """确认后删除模板；用户取消或失败时返回 False。"""
        if not messagebox.askyesno(
            "删除模板",
            f"确定删除模板 {record.template_id}（{record.category_id}，{record.width}x{record.height}）？\n此操作无法撤销。",
            parent=self,
        ):
            return False
        try:
            self.store.delete_template(record.template_id)
        except (TemplateStoreError, OSError) as exc:
            self._show_error(f"删除失败: {exc}")
            return False
        self._changed(f"已删除模板 {record.template_id}")
        return True

    def delete_category(self, category: Category) -> bool:
        """确认后删除类别及其全部模板；用户取消或失败时返回 False。"""
        count = len(self.store.list_templates(category.id))
        if not messagebox.askyesno(
            "删除类别",
            f"确定删除类别“{category.name}”及其 {count} 个模板？\n此操作无法撤销。",
            parent=self,
        ):
            return False
        try:
            self.store.delete_category(category.id)
        except (TemplateStoreError, OSError) as exc:
            self._show_error(f"删除失败: {exc}")
            return False
        self._changed(f"已删除类别 {category.name}")
        return True

    def _on_category_created(self, category: Category) -> None:
        self.refresh()
        if self.on_change is not None:
            self.on_change()
        self._show_status(f"已新建类别 {category.name} [{category.id}]")

    def _changed(self, message: str) -> None:
        self.refresh()
        if self.on_change is not None:
            self.on_change()
        self._show_status(message)
