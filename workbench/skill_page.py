"""工作台第四页。编辑移动动作、技能及技能组。"""

from pathlib import Path
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from state_machine.models import StateMachineError
from state_machine.skills import LABELS, SkillBook


FIELDS = {
    "actions": (("keys", "按键组合", "F"), ("hold_ms", "按住 ms", 60)),
    "skills": (("name", "显示名称", ""), ("keys", "按键组合", "J"), ("hold_ms", "按住 ms", 60),
               ("cooldown_ms", "冷却 ms", 300), ("recovery_ms", "后摇 ms", 200),
               ("range_px", "范围 px", 80), ("priority", "优先级", 0), ("enabled", "启用", True)),
    "groups": (("name", "显示名称", ""), ("skills", "技能 ID（英文逗号分隔）", []),
               ("mode", "模式", "priority")),
}


class EntryDialog(simpledialog.Dialog):
    def __init__(self, parent, fields, item_id, item):
        self.spec, self.item_id, self.item = fields, item_id, item
        self.result = None
        super().__init__(parent, "编辑配置")

    def body(self, master):
        self.entries = {}
        for row, (key, label, default) in enumerate((("id", "引用 ID", ""), *self.spec)):
            value = self.item_id if key == "id" else self.item.get(key, default)
            ttk.Label(master, text=label).grid(row=row, column=0, sticky="w", padx=6, pady=3)
            if isinstance(default, bool):
                var = tk.BooleanVar(master, value=value)
                field = ttk.Checkbutton(master, variable=var)
            else:
                var = tk.StringVar(master, value=", ".join(value) if isinstance(value, list) else value or "")
                if key == "hold_ms" and value == 0:
                    var.set("0")
                field = (ttk.Combobox(master, textvariable=var, state="readonly",
                                      values=("priority", "sequence", "combo")) if key == "mode"
                         else ttk.Entry(master, textvariable=var, width=38))
                if key == "id" and self.item_id:
                    field.configure(state="readonly")
                if isinstance(value, int) and not isinstance(value, bool):
                    var.set(str(value))
            field.grid(row=row, column=1, sticky="ew", padx=6, pady=3)
            self.entries[key] = var
        return master

    def validate(self):
        try:
            key = self.entries["id"].get().strip()
            if not key:
                raise ValueError("请填写引用 ID")
            data = {}
            for name, _label, default in self.spec:
                value = self.entries[name].get()
                if isinstance(default, list):
                    value = [member.strip() for member in value.split(",") if member.strip()]
                elif type(default) is int:
                    value = int(value)
                data[name] = value or key if name == "name" else value
            self.result = key, data
            return True
        except ValueError as error:
            messagebox.showerror("配置有误", str(error), parent=self)
            return False


class SkillPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=8)
        self.app = app
        self.path = Path(app.config.storage.root) / "skills" / "bindings.json"
        self.load_error = None
        try:
            self.book = SkillBook.load(self.path)
        except (OSError, ValueError) as error:
            self.book = SkillBook.defaults()
            self.load_error = str(error)
        ttk.Label(self, text="组合键使用 +，例如 S+SPACE。技能释放前使用“面向左”或“面向右”的配置。").pack(anchor="w")
        tabs = ttk.Notebook(self)
        tabs.pack(expand=True, fill="both", pady=6)
        self.trees = {}
        for name, label in (("actions", "操作与转向"), ("skills", "技能"), ("groups", "技能组")):
            frame = ttk.Frame(tabs, padding=5)
            tabs.add(frame, text=label)
            buttons = ttk.Frame(frame)
            buttons.pack(fill="x")
            for title, command in (("新增", lambda n=name: self.edit(n, True)),
                                   ("编辑", lambda n=name: self.edit(n)),
                                   ("删除", lambda n=name: self.remove(n))):
                ttk.Button(buttons, text=title, command=command).pack(side="left", padx=(0, 4))
            tree = ttk.Treeview(frame, columns=("id", "details"), show="headings", selectmode="browse")
            tree.heading("id", text="引用 ID")
            tree.column("id", width=150, stretch=False)
            tree.heading("details", text="配置")
            tree.pack(fill="both", expand=True, pady=4)
            tree.bind("<Double-1>", lambda _event, n=name: self.edit(n))
            self.trees[name] = tree
        notice = "更改验证通过后自动保存。冷却按本地计时。技能组模式为 priority、sequence、combo。"
        if self.load_error:
            notice = f"无法读取配置，文件已保留。{self.load_error}"
        ttk.Label(self, text=notice, wraplength=770).pack(anchor="w")
        self.refresh()

    def refresh(self):
        raw = self.book.to_dict()
        for name, tree in self.trees.items():
            tree.delete(*tree.get_children())
            for key, item in raw[name].items():
                values = []
                if name == "actions" and key in LABELS:
                    values.append(LABELS[key])
                for field, label, _ in FIELDS[name]:
                    value = item[field]
                    values.append(f"{label} {', '.join(value) if isinstance(value, list) else value}")
                tree.insert("", "end", iid=key, values=(key, "  ·  ".join(values)))

    def _save(self, raw):
        try:
            book = SkillBook.from_dict(raw)
            if self.load_error and not messagebox.askyesno("替换损坏的技能配置",
                    "现有技能配置无法读取。要用当前配置替换它吗？", parent=self):
                return
            book.save(self.path)
        except (OSError, ValueError) as error:
            self.app.fail(str(error))
            return
        self.book, self.load_error = book, None
        self.refresh()
        self.app.set_banner("技能与按键配置已保存")

    def _editable(self):
        if self.app.state_page.active:
            self.app.fail("请先停止状态机，再修改技能配置")
            return False
        return True

    def edit(self, table, new=False):
        if not self._editable():
            return
        selected = self.trees[table].selection()
        if not selected and not new:
            return
        raw = self.book.to_dict()
        key = "" if new else selected[0]
        dialog = EntryDialog(self, FIELDS[table], key, raw[table].get(key, {}))
        if not dialog.result:
            return
        item_id, item = dialog.result
        if new and item_id in raw[table]:
            self.app.fail(f"引用 ID {item_id!r} 已存在")
            return
        raw[table][item_id] = item
        self._save(raw)

    def remove(self, table):
        if not self._editable():
            return
        selected = self.trees[table].selection()
        if selected:
            raw = self.book.to_dict()
            del raw[table][selected[0]]
            self._save(raw)
