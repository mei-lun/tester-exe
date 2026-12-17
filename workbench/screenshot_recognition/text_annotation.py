"""在固定的预览截图上框选、试读以及管理 OCR 规则。"""

from dataclasses import replace
import tkinter as tk
from tkinter import messagebox, ttk
from uuid import uuid4

from .canvas_view import FrameCanvas, ZOOM_OPTIONS, selection_bbox
from .text_recognition import TextRecognizer, TextRule, installed_languages, normalized


class TextAnnotation(tk.Toplevel):
    def __init__(self, parent, image, scope, store, worker):
        super().__init__(parent)
        self.title("文字标注（OCR）")
        self.geometry("1000x670")
        self.minsize(720, 500)
        self.transient(parent)
        self.image, self.scope, self.store, self.worker = image, scope, store, worker
        self.size = image.shape[1], image.shape[0]
        self.start = self.region = self.rule_id = None
        self.rules = ()
        self.busy = False
        self.reads = ()
        self.language_error = ""
        try:
            languages = installed_languages()
        except (OSError, ValueError, RuntimeError) as error:
            self.language_error = str(error)
            languages = ()
        initial = next((tag for tag in languages if tag.lower().startswith("zh-hans")), next(iter(languages), ""))
        self.language = tk.StringVar(self, value=initial)
        self.label = tk.StringVar(self)
        self.expected = tk.StringVar(self)
        self.notice = tk.StringVar(self, value="框出固定位置的文字；移动的怪物名请框出它可能出现的区域。")
        top = ttk.Frame(self, padding=(8, 6))
        top.pack(fill="x")
        ttk.Label(top, text="已有标注").pack(side="left")
        self.selector = ttk.Combobox(top, state="readonly", width=28)
        self.selector.pack(side="left", padx=5)
        self.selector.bind("<<ComboboxSelected>>", self.select_rule)
        ttk.Button(top, text="新建", command=self.clear).pack(side="left")
        ttk.Button(top, text="删除", command=self.delete).pack(side="left", padx=4)
        ttk.Button(top, text="选整张图", command=self.whole_image).pack(side="left", padx=(0, 4))
        for title, zoom in ZOOM_OPTIONS:
            ttk.Button(top, text=title, width=8, command=lambda z=zoom: self.canvas.set_zoom(z)).pack(side="left", padx=1)

        pane = ttk.Panedwindow(self, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self.canvas = FrameCanvas(pane, on_select_start=self._press, on_select_drag=self._drag,
                                  on_select_end=self._release)
        pane.add(self.canvas, weight=4)
        options = ttk.Frame(pane, padding=(8, 2))
        pane.add(options, weight=1)
        ttk.Label(options, text="标注名称，例如 玩家 ID、怪物名、地图名").pack(anchor="w")
        ttk.Entry(options, textvariable=self.label).pack(fill="x", pady=(2, 6))
        ttk.Label(options, text="目标文字（选填）").pack(anchor="w")
        ttk.Entry(options, textvariable=self.expected).pack(fill="x", pady=(2, 6))
        ttk.Label(options, text="留空时只读取文字；填写后，匹配结果可供状态机使用。",
                  wraplength=250).pack(anchor="w")
        ttk.Label(options, text="识别语言").pack(anchor="w", pady=(6, 0))
        ttk.Combobox(options, textvariable=self.language, values=languages, state="readonly").pack(fill="x")
        buttons = ttk.Frame(options)
        buttons.pack(fill="x", pady=6)
        self.read_button = ttk.Button(buttons, text="试读选区", command=self.read)
        self.read_button.pack(side="left", padx=(0, 4))
        ttk.Button(buttons, text="保存标注", command=self.save).pack(side="left")
        self.outputs = tk.Text(options, width=30, height=7, wrap="char")
        self.outputs.pack(fill="both", expand=True)
        self.outputs.configure(state="disabled")
        ttk.Label(self, textvariable=self.notice, wraplength=680, padding=(8, 3)).pack(fill="x")
        self.canvas.set_image(image)
        self.refresh()
        if not languages:
            self.notice.set(self.language_error or "Windows 未安装 OCR 识别语言。请在系统语言设置中添加所需语言的 OCR 功能。")

    def refresh(self):
        try:
            self.rules = tuple(rule for rule in self.store.load() if rule.scope == self.scope)
        except (OSError, ValueError) as error:
            self.notice.set(str(error))
            return
        self.selector.configure(values=[f"{item.label} [{item.id}]" for item in self.rules])
        index = next((i for i, item in enumerate(self.rules) if item.id == self.rule_id), -1)
        if index == -1:
            self.selector.set("")
        else:
            self.selector.current(index)

    def select_rule(self, _event=None):
        index = self.selector.current()
        if index < 0:
            return
        rule = self.rules[index]
        self.rule_id = rule.id
        self.label.set(rule.label)
        self.expected.set(rule.expected)
        self.language.set(rule.language)
        self.region = rule.region if rule.size == self.size else None
        self.reads = ()
        self.redraw()
        self.notice.set(f"已选择 {rule.id}" if self.region else "截图尺寸已改变，请新建或重新框选后保存。")

    def clear(self):
        self.rule_id = self.region = None
        self.label.set("")
        self.expected.set("")
        self.reads = ()
        self.selector.set("")
        self.redraw()
        self.notice.set("请在画面上框选文字搜索区域。")

    def delete(self):
        if self.rule_id and messagebox.askyesno("删除标注", "删除此文字标注？", parent=self):
            try:
                self.store.delete(self.rule_id)
                self.clear()
                self.refresh()
            except (OSError, ValueError) as error:
                self.notice.set(str(error))

    def _press(self, x, y, _state):
        self.start = x, y
        self.reads = ()

    def whole_image(self):
        self.region = (0, 0, *self.size)
        self.reads = ()
        self.redraw()
        self.notice.set("已选整张截图。移动的名字可用整图搜索；缩小区域通常更快。")

    def _drag(self, x, y, _state):
        if self.start:
            self.region = selection_bbox(self.start, (x, y), self.canvas.layout, self.size)
            self.redraw()

    def _release(self, x, y, state):
        self._drag(x, y, state)
        self.start = None

    def redraw(self):
        self.canvas.set_overlays(([(self.region, "#ffcf56", "搜索区域")] if self.region else []) + [
            (read.box, "#51d6aa", read.text) for read in self.reads
        ])

    def _rule(self):
        if not self.region or min(self.region[2:]) < 2:
            raise ValueError("请拖出一个文字搜索区域。")
        language = self.language.get()
        if not language:
            raise ValueError(self.language_error or "没有可用的识别语言。")
        label = self.label.get().strip()
        return TextRule.from_dict({"id": self.rule_id or f"ocr_{uuid4().hex[:12]}", "label": label or "文字",
                                  "expected": self.expected.get().strip(), "language": language,
                                  "scope": self.scope.__dict__, "size": self.size, "region": self.region})

    def read(self):
        if self.busy:
            return
        try:
            rule = self._rule()
        except ValueError as error:
            self.notice.set(str(error))
            return
        self.busy = True
        self.read_button.configure(state="disabled")
        self.notice.set("正在读取选区…")

        def done(result=None, error=None):
            if not self.winfo_exists():
                return
            self.busy = False
            self.read_button.configure(state="normal")
            if self.region != rule.region or self.language.get() != rule.language:
                self.notice.set("选区或语言已变更，请重新试读。")
                return
            self.reads = result[0] if result else ()
            self.redraw()
            self.outputs.configure(state="normal")
            self.outputs.delete("1.0", "end")
            self.outputs.insert("1.0", "\n".join(read.text for read in self.reads))
            self.outputs.configure(state="disabled")
            self.notice.set(str(error) if error else
                            f"读到 {len(self.reads)} 行文字。当前目标文字命中 {len(result[1])} 处。" if self.reads else
                            "没有读到文字。请检查语言，或缩小区域、放大游戏里的文字后再试。")

        self.worker.run(lambda: TextRecognizer((rule,)).detect(self.image), done, lambda error: done(error=error))

    def save(self):
        try:
            rule = self._rule()
            if not self.label.get().strip():
                raise ValueError("请填写标注名称。")
            if rule.expected and not normalized(rule.expected):
                rule = replace(rule, expected="")
            self.store.save(rule)
            self.rule_id = rule.id
            self.refresh()
            self.notice.set(f"已保存 {rule.label} [{rule.id}]。开始识别后应用。")
        except (OSError, ValueError) as error:
            self.notice.set(str(error))
