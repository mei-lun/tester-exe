"""工作台第三页。编辑节点图，导入导出，并观察执行。"""

from dataclasses import replace
import json
import logging
from pathlib import Path
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import comhost
import win32util
from screenshot_recognition.service import State
from state_machine import Edge, Node, StateMachine, StateMachineStore, validate_machine
from state_machine.ai_spec import guide, schema
from state_machine.engine import Engine, RunError
from state_machine.example import side_scroller
from state_machine.inputs import KeyOutput
from state_machine.models import StateMachineError, check_machine_id, strict_json
from state_machine.registry import NODE_DEFINITIONS
from state_machine.storage import write_atomic

log = logging.getLogger("screenshot_recognition.state_machine")
WIDTH, LINE, HEADER = 176, 20, 30


class ExampleDialog(simpledialog.Dialog):
    def __init__(self, parent, categories, groups, actions, machines):
        self.fields = (("状态机 ID", (), "side_scroller"), ("主角类别", categories, ""),
                       ("怪物类别", categories, ""), ("入口类别", categories, ""),
                       ("当前地图名类别", categories, ""), ("新地图名类别", categories, ""),
                       ("技能组 ID", groups, ""), ("进入方式", ("auto", *actions), "interact"),
                       ("初始巡逻方向", ("left", "right"), "right"),
                       ("到时的切图策略", ("完成当前目标", "打断当前目标"), "完成当前目标"),
                       ("切图后流程（空白为当前图）", ("", *machines), ""))
        self.result = None
        super().__init__(parent, "从横版流程示例创建")

    def body(self, master):
        self.options = []
        for index, (label, values, default) in enumerate(self.fields):
            ttk.Label(master, text=label).grid(row=index, column=0, sticky="w", padx=5, pady=3)
            var = tk.StringVar(master, value=default)
            field = (ttk.Combobox(master, textvariable=var, values=values, state="readonly", width=24)
                     if values else ttk.Entry(master, textvariable=var, width=26))
            field.grid(row=index, column=1, sticky="ew")
            self.options.append(var)
        return master

    def validate(self):
        machine_id, hero, enemy, entry, old_map, new_map, group, action, direction, strategy, next_id = (
            field.get().strip() for field in self.options
        )
        try:
            if not all((hero, enemy, entry, old_map, new_map, group)):
                raise ValueError("请先选齐三种对象、两种地图名和一个技能组")
            self.result = side_scroller(machine_id, hero, enemy, entry, [old_map, new_map], group, action,
                                        direction, strategy == "打断当前目标", next_id)
        except ValueError as error:
            messagebox.showerror("示例参数有误", str(error), parent=self)
            return False
        return True


class ParametersDialog(simpledialog.Dialog):
    def __init__(self, parent, node, references):
        self.node, self.references = node, references
        self.info = NODE_DEFINITIONS[node.type]
        self.result = None
        super().__init__(parent, f"配置{self.info.label}")

    def body(self, master):
        self.inputs = {}
        ttk.Label(master, text="留空使用默认值。对象、技能和状态机使用引用 ID。").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        for row, (key, rule) in enumerate(self.info.fields.items(), start=1):
            current = self.node.params.get(key)
            choices = rule.get("enum") or self.references.get(rule.get("x-testbox-reference"))
            if rule.get("type") == "boolean":
                choices = ("true", "false")
            text = current if isinstance(current, str) and rule.get("type") == "string" else (
                json.dumps(current, ensure_ascii=False) if key in self.node.params else ""
            )
            var = tk.StringVar(master, value=text)
            default = rule.get("default", "")
            suffix = " *" if key in self.info.required else f"（默认 {default}）" if default != "" else ""
            ttk.Label(master, text=key + suffix).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=3)
            widget = (ttk.Combobox(master, textvariable=var, values=choices, width=48)
                      if choices else ttk.Entry(master, textvariable=var, width=50))
            widget.grid(row=row, column=1, sticky="ew", pady=3)
            self.inputs[key] = var
        return master

    def validate(self):
        try:
            values = {}
            for key, var in self.inputs.items():
                text = var.get().strip()
                if not text:
                    if key in self.info.required:
                        raise ValueError(f"请填写 {key}")
                    continue
                rule = self.info.fields[key]
                values[key] = text if rule.get("type") == "string" else strict_json(text)
            from state_machine.validator import check_value
            errors = list(check_value(values, self.info.params_schema(), "参数", self.references))
            if errors:
                raise ValueError(errors[0])
            self.result = values
            return True
        except ValueError as error:
            messagebox.showerror("参数有误", str(error), parent=self)
            return False


def layout(machine):
    depth = {machine.entry: 0}
    pending = [machine.entry]
    adjacency = {}
    for edge in machine.edges:
        adjacency.setdefault(edge.source, []).append(edge.target)
    for source in pending:
        for target in adjacency.get(source, ()):
            if target not in depth:
                depth[target] = depth[source] + 1
                pending.append(target)
    rows = {}
    result = []
    for node in machine.nodes:
        column = depth.get(node.id, 0)
        row = rows.get(column, 30)
        height = HEADER + LINE * max(1, len(NODE_DEFINITIONS[node.type].ports(node.params))) + 40
        rows[column] = row + height
        result.append(replace(node, position=(30 + 236 * column, row)))
    return replace(machine, nodes=tuple(result))


class MachinePage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=7)
        self.app = app
        self.store = StateMachineStore(Path(app.config.storage.root) / "state_machines")
        self.machine = None
        self.path = None
        self.selected = self.connection = self.drag = None
        self.zoom = 1.0
        self.engine = None
        self.run_target = None
        self.dirty = False
        self.last_fresh = 0
        self.last_node = None
        self.step_once = False
        self.breakpoints = set()
        self.skip_break = None
        self.files = []
        self.hit_items = {}
        self._build()
        self._refresh_files()

    @property
    def active(self):
        return self.engine is not None and self.engine.status != "stopped"

    @property
    def owns_input(self):
        return self.active and self.engine.inputs.controller is not None

    def _build(self):
        bar = ttk.Frame(self)
        bar.pack(fill="x")
        self.file_box = ttk.Combobox(bar, state="readonly", width=16)
        self.file_box.pack(side="left", padx=(0, 4))
        self.file_box.bind("<<ComboboxSelected>>", self._select_file)
        for title, callback in (("新建", self.new), ("横版示例", self.example), ("保存", self.save), ("另存为", self.save_as), ("导入", self.import_file),
                                ("导出", self.export_file), ("AI 说明", self.export_guide),
                                ("校验", self.validate), ("自动布局", self.auto_layout)):
            ttk.Button(bar, text=title, command=callback).pack(side="left", padx=(0, 4))
        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=5)
        self.dry = tk.BooleanVar(self, value=True)
        ttk.Checkbutton(controls, text="试运行", variable=self.dry).pack(side="left")
        for title, callback in (("运行 / 继续", self.start), ("暂停", self.pause), ("停止", self.stop),
                                ("单步", self.step), ("切换断点", self.breakpoint)):
            ttk.Button(controls, text=title, command=callback).pack(side="left", padx=(4, 0))
        body = ttk.Panedwindow(self, orient="horizontal")
        body.pack(fill="both", expand=True)
        library = ttk.Frame(body, padding=3)
        editor = ttk.Frame(body)
        props = ttk.Frame(body, padding=3)
        body.add(library, weight=0)
        body.add(editor, weight=1)
        body.add(props, weight=0)
        ttk.Label(library, text="节点库").pack(anchor="w")
        self.kinds = list(NODE_DEFINITIONS)
        self.library = tk.Listbox(library, width=16, exportselection=False)
        self.library.pack(fill="both", expand=True)
        for kind in self.kinds:
            self.library.insert("end", NODE_DEFINITIONS[kind].label)
        self.library.bind("<ButtonRelease-1>", self._drop_node)
        self.library.bind("<Double-1>", lambda _event: self.add_node())
        ttk.Button(library, text="添加选中节点", command=self.add_node).pack(fill="x")
        self.canvas = tk.Canvas(editor, background="#eef2f6", highlightthickness=0, width=560, height=360)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        editor.rowconfigure(0, weight=1)
        editor.columnconfigure(0, weight=1)
        for orient, index, view in (("horizontal", (1, 0), self.canvas.xview), ("vertical", (0, 1), self.canvas.yview)):
            scroll = ttk.Scrollbar(editor, orient=orient, command=view)
            scroll.grid(row=index[0], column=index[1], sticky="ew" if orient == "horizontal" else "ns")
            self.canvas.configure(**{("xscrollcommand" if orient == "horizontal" else "yscrollcommand"): scroll.set})
        self.canvas.bind("<Button-1>", self._click)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<ButtonPress-2>", lambda event: self.canvas.scan_mark(event.x, event.y))
        self.canvas.bind("<B2-Motion>", lambda event: self.canvas.scan_dragto(event.x, event.y, gain=1))
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Escape>", lambda _event: self._cancel_connection())
        self.canvas.bind("<Delete>", lambda _event: self.delete())
        ttk.Label(props, text="节点属性").pack(anchor="w")
        self.node_label = ttk.Label(props, text="选择一个节点")
        self.node_label.pack(anchor="w", pady=3)
        self.name = ttk.Entry(props, width=23)
        self.name.pack(fill="x")
        ttk.Label(props, text="参数 JSON").pack(anchor="w", pady=(5, 0))
        self.params = tk.Text(props, width=26, height=9, wrap="none")
        self.params.pack(fill="both", expand=True)
        self.references = ttk.Combobox(props, values=(), state="readonly", width=23)
        self.references.pack(fill="x", pady=(5, 0))
        self.references.bind("<Button-1>", lambda _event: self._fill_references())
        ttk.Button(props, text="复制引用 ID", command=self._copy_ref).pack(fill="x")
        for title, callback in (("参数表单", self.edit_parameters), ("应用属性", self.apply),
                                ("删除节点", self.delete), ("移除所选输出连线", self.remove_edge)):
            ttk.Button(props, text=title, command=callback).pack(fill="x")
        self.status = ttk.Label(self, text="新建或导入状态机。将输出端口连到目标节点。")
        self.status.pack(fill="x", pady=(4, 0))

    def _refresh_files(self):
        self.files = self.store.list()
        self.file_box.configure(values=[file.stem for file in self.files])
        self.file_box.set(self.path.stem if self.path in self.files else "")

    def _select_file(self, _event):
        index = self.file_box.current()
        if index >= 0 and self._discard():
            self.open(self.files[index], imported=False)
        self._refresh_files()

    def _editable(self):
        if self.active:
            self.app.fail("请先停止状态机，再编辑流程")
            return False
        return True

    def _discard(self):
        return self._editable() and (not self.dirty or messagebox.askyesno(
            "未保存更改", "要丢弃当前未保存的状态机更改吗？", parent=self))

    def _show(self, machine, path=None, *, dirty=False):
        self.machine, self.path, self.dirty = machine, path, dirty
        self.connection = self.selected = None
        self.breakpoints.clear()
        self.canvas.xview_moveto(0)
        self.canvas.yview_moveto(0)
        self._choose(None)
        self._paint()
        self.status.configure(text=f"{machine.name} · {machine.id}")

    def new(self):
        if not self._discard():
            return
        name = simpledialog.askstring("新建状态机", "输入状态机 ID（如 forest_loop）", parent=self)
        if not name:
            return
        try:
            check_machine_id(name)
            if (self.store.root / (name + ".json")).exists():
                raise StateMachineError("此 ID 已存在，请选择另一个 ID")
            starter = StateMachine(name, name, "start", (Node("start", "start", "开始"), Node("end", "end", "结束")),
                                   (Edge("start", "next", "end"),))
            self._show(layout(starter), dirty=True)
        except ValueError as error:
            self.app.fail(str(error))

    def save_as(self):
        if not self.machine or not self._editable():
            return
        name = simpledialog.askstring("另存为", "输入新的状态机 ID", parent=self)
        if not name:
            return
        try:
            check_machine_id(name)
            target = self.store.root / f"{name}.json"
            if target.exists():
                raise StateMachineError("此 ID 已存在，请选择另一个 ID")
            nodes = tuple(replace(node, params={**node.params, "machine": name})
                          if node.type == "switch_machine" and node.params.get("machine") == self.machine.id
                          else node for node in self.machine.nodes)
            copy = replace(self.machine, id=name, nodes=nodes)
            self.store.save(copy, target)
            self._show(copy, target)
            self._refresh_files()
        except (ValueError, OSError) as error:
            self.app.fail(str(error))

    def example(self):
        if not self._discard():
            return
        try:
            categories = tuple(self._categories())
            book = self.app.skill_page.book
            if not categories or not book.groups:
                raise StateMachineError("请先在第一页标注类别，在第四页配置技能及技能组")
            dialog = ExampleDialog(self, categories, tuple(book.groups), tuple(book.actions),
                                   tuple(file.stem for file in self.store.list()))
            if dialog.result:
                if (self.store.root / f"{dialog.result.id}.json").exists():
                    raise StateMachineError("此 ID 已存在，请改用新的 ID")
                self._show(layout(dialog.result), dirty=True)
                self._report(self._checks(dialog.result))
        except (OSError, ValueError, RuntimeError) as error:
            self.app.fail(str(error))

    def _categories(self):
        page = self.app.capture_page
        return {**{cat.id: cat.name for cat in page.store.list_categories() if cat.enabled}, **page.text_categories()}

    def _fill_references(self):
        try:
            book = self.app.skill_page.book
            self.references.configure(values=tuple(self._categories()) + tuple(book.actions) + tuple(book.skills) +
                                      tuple(book.groups) + tuple(file.stem for file in self.store.list()))
        except (ValueError, OSError, RuntimeError) as error:
            self.app.fail(str(error))

    def _copy_ref(self):
        if self.references.get():
            self.clipboard_clear()
            self.clipboard_append(self.references.get())

    def _checks(self, machine, machines=None):
        book = self.app.skill_page.book
        return validate_machine(machine, categories=self._categories(),
                                skills=(k for k, v in book.skills.items() if v.enabled),
                                skill_groups=book.groups, actions=book.actions, machines=machines)

    def _report(self, diagnostics):
        if diagnostics:
            for diagnostic in diagnostics:
                log.warning("%s", diagnostic)
            self.app.set_banner(str(diagnostics[0]), "error" if any(d.severity == "error" for d in diagnostics) else "warning")
        else:
            self.app.set_banner("状态机校验通过")

    def open(self, path, *, imported):
        try:
            machine = self.store.load(path)
            if any(node.type not in NODE_DEFINITIONS for node in machine.nodes):
                raise StateMachineError("文件包含未知节点类型")
            diagnostics = self._checks(machine)
            if imported and any(d.severity == "error" for d in diagnostics):
                self._report(diagnostics)
                return
            if any(node.position is None for node in machine.nodes):
                machine = layout(machine)
            self._show(machine, None if imported else path, dirty=imported)
            self._report(diagnostics)
        except (ValueError, OSError, RuntimeError) as error:
            self.app.fail(str(error))

    def import_file(self):
        if self._discard() and (path := filedialog.askopenfilename(parent=self, filetypes=[("JSON", "*.json")])):
            self.open(Path(path), imported=True)

    def save(self):
        if not self.machine or not self._editable():
            return
        target = self.store.root / f"{self.machine.id}.json"
        if self.path != target and target.exists() and not messagebox.askyesno("替换状态机",
                f"替换工作台已保存的 {target.name}？", parent=self):
            return
        try:
            self.path = self.store.save(self.machine)
            self.dirty = False
            self._refresh_files()
            self.app.set_banner(f"已保存 {self.machine.name}")
        except (OSError, ValueError) as error:
            self.app.fail(str(error))

    def export_file(self):
        if not self.machine:
            return
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".json", initialfile=self.machine.id + ".json")
        if path:
            try:
                self.store.save(self.machine, path)
                self.app.set_banner("已导出状态机 JSON")
            except (OSError, ValueError) as error:
                self.app.fail(str(error))

    def export_guide(self):
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".md", initialfile="testbox-fsm-ai.md")
        if path:
            try:
                write_atomic(Path(path), guide(self._categories(), self.app.skill_page.book,
                                              [path.stem for path in self.store.list()]))
                schema_path = Path(path).with_suffix(".schema.json")
                write_atomic(schema_path, json.dumps(schema(), ensure_ascii=False, indent=2) + "\n")
                self.app.set_banner("已导出 AI 构造说明和 JSON Schema")
            except (OSError, ValueError, RuntimeError) as error:
                self.app.fail(str(error))

    def validate(self):
        if self.machine:
            try:
                machines = {file.stem for file in self.store.list()} | {self.machine.id}
                self._report(self._checks(self.machine, machines))
            except (OSError, ValueError, RuntimeError) as error:
                self.app.fail(str(error))

    def auto_layout(self):
        if self.machine and self._editable():
            self.machine, self.dirty = layout(self.machine), True
            self._paint()

    def _draw_coords(self, *points):
        return [value * self.zoom for value in points]

    def _paint(self):
        canvas = self.canvas
        canvas.delete("all")
        self.hit_items = {}
        if not self.machine:
            return
        positions = {node.id: node.position or (0, 0) for node in self.machine.nodes}
        ports = {node.id: NODE_DEFINITIONS[node.type].ports(node.params) for node in self.machine.nodes}
        for edge in self.machine.edges:
            if edge.source not in positions or edge.target not in positions or edge.port not in ports[edge.source]:
                continue
            x1, sy = positions[edge.source]
            x2, y2 = positions[edge.target]
            x1 += WIDTH
            y1 = sy + HEADER + LINE * (ports[edge.source].index(edge.port) + .5)
            last = self.engine is not None and self.engine.last_edge == (self.machine.id, edge.source, edge.port, edge.target)
            color = "#1a7346" if last else "#087faf" if self.connection == (edge.source, edge.port) else "#72839c"
            canvas.create_line(*self._draw_coords(x1, y1, x1 + 24, y1, x2 - 24, y2 + 16, x2, y2 + 16),
                               fill=color, width=2, arrow="last")
        for node in self.machine.nodes:
            x, y = positions[node.id]
            outputs = ports[node.id]
            height = HEADER + max(1, len(outputs)) * LINE + 5
            running = self.active and self.engine.machine == self.machine.id and self.engine.node == node.id
            color = "#1a7346" if running else "#126a94" if node.id == self.selected else "#344964"
            tag = ("node", node.id)
            items = [canvas.create_rectangle(*self._draw_coords(x, y, x + WIDTH, y + height), fill="white", outline=color, width=2),
                     canvas.create_rectangle(*self._draw_coords(x, y, x + WIDTH, y + HEADER), fill=color, outline=color),
                     canvas.create_text(*self._draw_coords(x + 9, y + 15), text=("● " if node.id in self.breakpoints else "") + node.name[:15],
                                        fill="white", anchor="w", font=("TkDefaultFont", max(6, round(10 * self.zoom))))]
            if node.type != "start":
                items.append(canvas.create_oval(*self._draw_coords(x - 5, y + 11, x + 5, y + 21), fill="white", outline=color))
            for item in items:
                self.hit_items[item] = tag
            for index, port in enumerate(outputs):
                py = y + HEADER + (index + .5) * LINE
                label = canvas.create_text(*self._draw_coords(x + WIDTH - 12, py), text=port[:22], anchor="e",
                                           font=("TkDefaultFont", max(6, round(9 * self.zoom))))
                dot = canvas.create_oval(*self._draw_coords(x + WIDTH - 5, py - 5, x + WIDTH + 5, py + 5),
                                         fill="#dd861b" if self.connection == (node.id, port) else "#087faf", outline="")
                self.hit_items[label] = self.hit_items[dot] = ("port", node.id, port)
        bounds = canvas.bbox("all")
        if bounds:
            canvas.configure(scrollregion=(min(0, bounds[0] - 20), min(0, bounds[1] - 20),
                                           max(canvas.winfo_width(), bounds[2] + 40), max(canvas.winfo_height(), bounds[3] + 40)))

    def _hit(self, event):
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        for item in reversed(self.canvas.find_overlapping(x - 3, y - 3, x + 3, y + 3)):
            if item in self.hit_items:
                return self.hit_items[item]
        return ()

    def _choose(self, node_id):
        self.selected = node_id
        node = next((node for node in self.machine.nodes if node.id == node_id), None) if self.machine else None
        self.name.delete(0, "end")
        self.params.delete("1.0", "end")
        if node:
            self.node_label.configure(text=node.id + " · " + node.type)
            self.name.insert(0, node.name)
            self.params.insert("1.0", json.dumps(node.params, ensure_ascii=False, indent=2))
        else:
            self.node_label.configure(text="选择一个节点")

    def _click(self, event):
        self.canvas.focus_set()
        hit = self._hit(event)
        if not hit:
            self._cancel_connection()
            return
        if self.connection and hit[0] == "node":
            self._connect(hit[1])
            return
        self._choose(hit[1])
        if hit[0] == "port":
            self.connection = (hit[1], hit[2])
        else:
            self.drag = (hit[1], self.canvas.canvasx(event.x) / self.zoom, self.canvas.canvasy(event.y) / self.zoom)
        self._paint()

    def _motion(self, event):
        if not self.drag or self.active:
            return
        node_id, sx, sy = self.drag
        x, y = self.canvas.canvasx(event.x) / self.zoom, self.canvas.canvasy(event.y) / self.zoom
        self.machine = replace(self.machine, nodes=tuple(
            replace(node, position=(max(0, node.position[0] + x - sx), max(0, node.position[1] + y - sy)))
            if node.id == node_id else node for node in self.machine.nodes))
        self.drag = (node_id, x, y)
        self.dirty = True
        self._paint()

    def _release(self, event):
        self.drag = None
        if self.connection and (hit := self._hit(event)) and hit[0] == "node":
            self._connect(hit[1])

    def _cancel_connection(self):
        self.connection = None
        self._paint()

    def _connect(self, target):
        if not self._editable() or target == self.machine.entry:
            return
        self._replace_edge(Edge(*self.connection, target))
        self._cancel_connection()

    def _replace_edge(self, edge=None):
        source, port = self.connection
        edges = tuple(e for e in self.machine.edges if (e.source, e.port) != (source, port))
        self.machine = replace(self.machine, edges=edges + ((edge,) if edge else ()))
        self.dirty = True
        self._paint()

    def remove_edge(self):
        if self.connection and self._editable():
            self._replace_edge()

    def _wheel(self, event):
        self.zoom = min(2, max(.5, self.zoom * (1.1 if event.delta > 0 else 1 / 1.1)))
        self._paint()

    def _drop_node(self, event):
        x = event.x_root - self.canvas.winfo_rootx()
        y = event.y_root - self.canvas.winfo_rooty()
        if 0 <= x < self.canvas.winfo_width() and 0 <= y < self.canvas.winfo_height():
            self.add_node((self.canvas.canvasx(x) / self.zoom, self.canvas.canvasy(y) / self.zoom))

    def add_node(self, position=None):
        selection = self.library.curselection()
        if not self.machine or not selection or not self._editable():
            return
        kind = self.kinds[selection[0]]
        if kind == "start":
            return
        info = NODE_DEFINITIONS[kind]
        fields = {name: rule["default"] for name, rule in info.fields.items() if "default" in rule}
        existing = {node.id for node in self.machine.nodes}
        index = 1
        while f"{kind}_{index}" in existing:
            index += 1
        position = position or (self.canvas.canvasx(35) / self.zoom, self.canvas.canvasy(50) / self.zoom)
        node = Node(f"{kind}_{index}", kind, info.label, fields, position)
        self.machine = replace(self.machine, nodes=(*self.machine.nodes, node))
        self.dirty = True
        self._choose(node.id)
        self._paint()

    def apply(self):
        if not self.selected or not self._editable():
            return
        try:
            values = strict_json(self.params.get("1.0", "end"))
            name = self.name.get().strip()
            if not isinstance(values, dict) or not name:
                raise ValueError("节点需要名称，参数必须是 JSON 对象")
            self.machine = replace(self.machine, nodes=tuple(
                replace(node, name=name, params=values) if node.id == self.selected else node for node in self.machine.nodes))
            self.dirty = True
            self._paint()
        except ValueError as error:
            self.app.fail(str(error))

    def edit_parameters(self):
        if not self.selected or not self._editable():
            return
        try:
            node = next(node for node in self.machine.nodes if node.id == self.selected)
            book = self.app.skill_page.book
            refs = {"category": tuple(self._categories()), "skill": tuple(k for k, v in book.skills.items() if v.enabled),
                    "group": tuple(book.groups), "machine": sorted({file.stem for file in self.store.list()} | {self.machine.id})}
            dialog = ParametersDialog(self, node, refs)
            if dialog.result is not None:
                self.params.delete("1.0", "end")
                self.params.insert("1.0", json.dumps(dialog.result, ensure_ascii=False, indent=2))
                self.apply()
        except (OSError, ValueError, RuntimeError) as error:
            self.app.fail(str(error))

    def delete(self):
        node_id = self.selected
        if not node_id or not self._editable() or node_id == self.machine.entry:
            return
        self.machine = replace(self.machine, nodes=tuple(node for node in self.machine.nodes if node.id != node_id),
                               edges=tuple(edge for edge in self.machine.edges if node_id not in (edge.source, edge.target)))
        self.connection = None
        self.dirty = True
        self._choose(None)
        self._paint()

    def _log(self, message):
        log.info("%s", message)

    def _guard(self):
        self.app.validate_target()
        current = self.app.capture_page.selected
        if (current.hwnd, current.pid) != self.run_target or win32util.foreground_window() != current.hwnd:
            raise RunError("目标窗口已变更或失去前台焦点，已停止自动输入")
        if not self.app.com_call_input("查询模拟输入状态", lambda: self.app.controller.Armed):
            raise RunError("模拟输入未启用")

    def _prepare(self):
        if not self.machine:
            raise RunError("请先创建或导入状态机")
        if self.app.skill_page.load_error:
            raise RunError("请先修复第四页的技能配置")
        machines = {self.machine.id: self.machine}
        pending = [self.machine]
        for machine in pending:
            for node in machine.nodes:
                if node.type in ("call_machine", "switch_machine") and isinstance(target := node.params.get("machine"), str):
                    if target in machines:
                        continue
                    check_machine_id(target)
                    called = self.store.load(self.store.root / f"{target}.json")
                    if called.id != target:
                        raise RunError(f"文件中的状态机 ID 与引用 {target!r} 不一致")
                    machines[target] = called
                    pending.append(called)
        for machine in pending:
            errors = [item for item in self._checks(machine, machines) if item.severity == "error"]
            if errors:
                self._report(errors)
                raise RunError(f"{machine.id} · {errors[0]}")
        return machines

    def start(self):
        if self.active and self.engine.status == "running":
            return
        try:
            if self.active:
                if self.owns_input:
                    self._activate()
                self.skip_break = (self.engine.machine, self.engine.node)
                self.engine.resume(time.monotonic())
                self.last_fresh = time.monotonic()
                return
            machines = self._prepare()
            if self.app.capture_page.service.state is not State.RUNNING:
                raise RunError("请先在第一页开始识别")
            driver = None
            if not self.dry.get():
                if not self.app.mouse_page._ensure_armed():
                    return
                self.app.validate_target()
                current = self.app.capture_page.selected
                if not messagebox.askyesno("运行真实输入", f"运行 {self.machine.name}，向 {current.display_title} 发送按键？", parent=self):
                    return
                if self.app.com_call_input("查询按住状态", lambda: (self.app.controller.HeldKeys, self.app.controller.HeldButtons)) != ((), ()):
                    if not self.app.com_call_input("释放先前按住的输入", self.app.controller.ReleaseAll):
                        raise RunError("未能释放第二页按住的输入")
                self.run_target = current.hwnd, current.pid
                self._activate()
                driver = self.app.controller
            self.engine = Engine(machines, self.app.skill_page.book,
                                 KeyOutput(self.app.com_call_input, driver, self._guard if driver is not None else lambda: None,
                                           self._log, self.app.current_mapping),
                                 self._log)
            self.last_fresh = time.monotonic()
            self.engine.start(self.machine.id, self.last_fresh)
            self.app.set_banner("状态机试运行中" if driver is None else "状态机正在发送真实输入")
        except (OSError, ValueError, RuntimeError, comhost.ComponentError) as error:
            self.app.fail(str(error))

    def _activate(self):
        self.app.validate_target()
        target = self.app.capture_page.selected
        if (target.hwnd, target.pid) != self.run_target or not win32util.activate_window(target.hwnd):
            raise RunError("无法激活本次运行的目标窗口")

    def pause(self):
        if self.active:
            try:
                self.engine.pause(time.monotonic())
                self.status.configure(text=f"已暂停 · {self.engine.machine} / {self.engine.node}")
            except (ValueError, RuntimeError, comhost.ComponentError) as error:
                self._failed(error)

    def stop(self):
        if self.engine is not None:
            try:
                self.engine.stop()
            except (ValueError, RuntimeError, comhost.ComponentError) as error:
                self.app.fail(str(error))
        self.step_once = False
        self.skip_break = None
        if self.engine is not None:
            self.status.configure(text=f"已停止 · {self.engine.machine} / {self.engine.node}")
        self._paint()

    def step(self):
        if self.active and self.engine.status == "running":
            self.pause()
        self.start()
        if self.active and self.engine.status == "running":
            self.step_once = True

    def breakpoint(self):
        if self.selected:
            if self.selected in self.breakpoints:
                self.breakpoints.remove(self.selected)
            else:
                self.breakpoints.add(self.selected)
            self._paint()

    def _failed(self, error):
        message = f"状态机停止。{error}"
        try:
            if self.engine is not None:
                self.engine.stop()
        except (ValueError, RuntimeError, comhost.ComponentError) as release_error:
            message += f"。按键释放异常。{release_error}"
        self.stop()
        self.app.fail(message)

    def poll(self):
        if not self.active or self.engine.status != "running":
            return
        try:
            now = time.monotonic()
            page = self.app.capture_page
            if page.service.state is not State.RUNNING:
                raise RunError("第一页的识别已经停止或目标窗口丢失")
            if self.owns_input:
                self._guard()
            result, valid = page.automation_result
            ttl = max(1.0, page.config.capture.interval_ms / 1000 * 3)
            valid = valid and result is not None and now - result.captured_at_monotonic <= ttl
            if valid:
                self.last_fresh = now
            elif now - self.last_fresh > ttl:
                raise RunError("长时间没有有效识别帧")
            self.engine.observe(result, valid, now)
            before = self.engine.machine, self.engine.node
            transition_count = self.engine.transitions
            if before != self.skip_break and before[0] == self.machine.id and before[1] in self.breakpoints:
                self.pause()
            else:
                self.engine.tick(now)
            after = self.engine.machine, self.engine.node
            if self.engine.transitions != transition_count or not self.active:
                self.skip_break = None
                if self.step_once:
                    self.step_once = False
                    self.pause()
            paint_key = (*after, self.engine.status)
            if paint_key != self.last_node:
                self.last_node = paint_key
                self._paint()
            track = self.engine.locked
            direction = {"left": "左", "right": "右"}.get(self.engine.direction, "-")
            labels = {"running": "运行中", "paused": "已暂停", "stopped": "已停止"}
            self.status.configure(text=f"{labels[self.engine.status]} · {after[0]} / {after[1]} · "
                                  f"地图 {self.engine.map or '未知'} · 锁定 {track if track is not None else '-'} · "
                                  f"方向 {direction} · "
                                  f"已运行 {now - self.engine.started:.1f}s")
        except Exception as error:
            log.exception("状态机执行出错")
            self._failed(error)
