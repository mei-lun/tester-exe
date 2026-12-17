"""第二页：鼠标控制。输入坐标，用 TestBox.InputController 模拟鼠标。

目标窗口就是第一页“窗口获取”里选中的那个；相对坐标按第一页截到的画面计算。
"""

from __future__ import annotations

import logging
import tkinter as tk
from tkinter import ttk

import comhost
from coordinates import parse_coordinate
import win32util

logger = logging.getLogger("screenshot_recognition.mouse_page")  # 挂在引擎的日志器下面：级别跟着“日志”框走

# (下拉框里显示的名字, 说明)
COORDINATE_SYSTEMS = (
    ("相对目标窗口", "以第一页画面的左上角为 (0, 0)"),
    ("屏幕绝对坐标", "以整个桌面的左上角为 (0, 0)，物理像素"),
)
RELATIVE, ABSOLUTE = 0, 1
BUTTONS = (("left", "左键"), ("right", "右键"), ("middle", "中键"))

ARM_CONTEXT = "TestBox 工作台"
ARMED_COLOR = "#b00020"
ERROR_COLOR = "#b00020"
HINT_COLOR = "#666666"
ENTRY_FONT = ("Consolas", 10)
CURSOR_INTERVAL_MS = 100


class MousePage(ttk.Frame):
    """组件在 Arm() 之前拒绝一切输入，所以按钮在启用以前都是灰的；每次动作前再核对一次 Armed。"""

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent, padding=(8, 6))
        self.app = app
        self._armed = False
        self._button = tk.StringVar(value="left")
        self._system = RELATIVE
        self._closing = False
        self._build()
        self._update_controls()
        self._update_labels()
        self.after(CURSOR_INTERVAL_MS, self._tick)

    @property
    def armed(self) -> bool:
        return self._armed

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)

        arm = ttk.LabelFrame(self, text="启用", padding=(8, 4))
        arm.grid(row=0, column=0, sticky="ew")
        self.arm_button = ttk.Button(arm, text="启用模拟输入", command=self.toggle_arm)
        self.arm_button.pack(side="left")
        self.arm_label = ttk.Label(arm, text="", padding=(10, 0))
        self.arm_label.pack(side="left")

        coord = ttk.LabelFrame(self, text="坐标", padding=(8, 4))
        coord.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(coord, text="坐标系").grid(row=0, column=0, sticky="w")
        self.system_box = ttk.Combobox(coord, state="readonly", width=12, values=[name for name, _hint in COORDINATE_SYSTEMS])
        self.system_box.current(RELATIVE)
        self.system_box.grid(row=0, column=1, sticky="w", padx=(6, 10))
        self.system_hint = ttk.Label(coord, text=COORDINATE_SYSTEMS[RELATIVE][1], foreground=HINT_COLOR)
        self.system_hint.grid(row=0, column=2, columnspan=4, sticky="w")
        ttk.Label(coord, text="目标窗口").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.target_label = ttk.Label(coord, text="")
        self.target_label.grid(row=1, column=1, columnspan=5, sticky="w", padx=(6, 0), pady=(4, 0))
        ttk.Label(coord, text="X").grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.x_entry = ttk.Entry(coord, width=9, font=ENTRY_FONT)
        self.x_entry.grid(row=2, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        ttk.Label(coord, text="Y").grid(row=2, column=2, sticky="w", padx=(10, 0), pady=(6, 0))
        self.y_entry = ttk.Entry(coord, width=9, font=ENTRY_FONT)
        self.y_entry.grid(row=2, column=3, sticky="w", padx=(6, 10), pady=(6, 0))
        self.screen_label = ttk.Label(coord, padding=(0, 4))
        self.screen_label.grid(row=2, column=4, columnspan=2, sticky="w", pady=(6, 0))
        self.cursor_button = ttk.Button(coord, text="取当前鼠标位置", command=self.take_cursor)
        self.cursor_button.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.cursor_label = ttk.Label(coord, foreground=HINT_COLOR)
        self.cursor_label.grid(row=3, column=2, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(coord, text="在第一页的画面上点一下，那个点会填进 X、Y。", foreground=HINT_COLOR).grid(
            row=4, column=0, columnspan=6, sticky="w", pady=(6, 0)
        )
        for entry in (self.x_entry, self.y_entry):
            # 输入框里的内容一变（打字、粘贴、程序填入）就重算。校验回调在改动生效之前调用，所以推到空闲时再算。
            entry.configure(validate="key", validatecommand=self._edited)
        self.system_box.bind("<<ComboboxSelected>>", lambda _event: self._system_changed())

        action = ttk.LabelFrame(self, text="动作", padding=(8, 4))
        action.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(action, text="鼠标键").grid(row=0, column=0, sticky="w")
        column = 1
        for value, text in BUTTONS:
            ttk.Radiobutton(action, text=text, value=value, variable=self._button).grid(
                row=0, column=column, sticky="w", padx=(6, 0)
            )
            column += 1
        ttk.Separator(action, orient="vertical").grid(row=0, column=column, sticky="ns", padx=(14, 12))
        column += 1
        self.action_buttons: dict[str, ttk.Button] = {}
        for name, callback in (
            ("移动到", self.move_to),
            ("单击", self.click),
            ("按下", self.button_down),
            ("松开", self.button_up),
        ):
            button = ttk.Button(action, text=name, width=8, command=callback)
            button.grid(row=0, column=column, sticky="w", padx=(0, 6))
            column += 1
            self.action_buttons[name] = button
        self.release_button = ttk.Button(action, text="全部松开", command=self.release_all)
        self.release_button.grid(row=0, column=column, sticky="w", padx=(18, 0))
        keyboard = ttk.LabelFrame(self, text="键盘", padding=(8, 4))
        keyboard.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(keyboard, text="按键名").grid(row=0, column=0, sticky="w")
        self.key_entry = ttk.Entry(keyboard, width=14)
        self.key_entry.insert(0, "ENTER")
        self.key_entry.grid(row=0, column=1, sticky="w", padx=(6, 10))
        self.modifier_vars = {name: tk.BooleanVar(value=False) for name in ("ctrl", "shift", "alt", "meta")}
        ttk.Label(keyboard, text="组合键").grid(row=0, column=2, sticky="w")
        for column, (name, label) in enumerate((("ctrl", "Ctrl"), ("shift", "Shift"), ("alt", "Alt"), ("meta", "Win")), start=3):
            ttk.Checkbutton(keyboard, text=label, variable=self.modifier_vars[name]).grid(row=0, column=column, sticky="w", padx=(6, 0))
        self.key_tap_button = ttk.Button(keyboard, text="敲一下", command=self.key_tap)
        self.key_tap_button.grid(row=0, column=7, sticky="w", padx=(12, 4))
        self.key_down_button = ttk.Button(keyboard, text="按住", command=self.key_down)
        self.key_down_button.grid(row=0, column=8, sticky="w", padx=4)
        self.key_up_button = ttk.Button(keyboard, text="松开按键", command=self.key_up)
        self.key_up_button.grid(row=0, column=9, sticky="w", padx=4)
        ttk.Label(keyboard, text="文本").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.text_entry = ttk.Entry(keyboard, width=48)
        self.text_entry.grid(row=1, column=1, columnspan=5, sticky="ew", padx=(6, 10), pady=(6, 0))
        self.type_text_button = ttk.Button(keyboard, text="输入文本", command=self.type_text)
        self.type_text_button.grid(row=1, column=7, sticky="w", padx=(12, 4), pady=(6, 0))
        ttk.Label(keyboard, text="按键名见组件说明；文本最多 128 个 ASCII 字符，按 US 键盘布局发送。", foreground=HINT_COLOR).grid(
            row=2, column=0, columnspan=10, sticky="w", pady=(6, 0)
        )
        ttk.Label(
            action,
            text="移动到、单击用上面的坐标；按下、松开在鼠标当前位置进行。按住超过 3 秒会被看门狗自动松开。",
            foreground=HINT_COLOR,
        ).grid(row=1, column=0, columnspan=column + 1, sticky="w", pady=(6, 0))

    # ---- 坐标换算 ----

    def _edited(self) -> bool:
        self.after_idle(self._update_labels)
        return True  # 回调必须返回布尔值，表示接受这次输入

    def _relative(self) -> bool:
        return self._system != ABSOLUTE

    def screen_point(self, system: int | None = None) -> tuple[int, int]:
        """输入框里的点在屏幕上的位置。坐标系是相对的而没有目标窗口时抛 ValueError。"""
        system = self._system if system is None else system
        x = parse_coordinate(self.x_entry.get(), "X")
        y = parse_coordinate(self.y_entry.get(), "Y")
        if system == ABSOLUTE:
            return x, y
        return self.app.current_mapping().to_screen(x, y)

    def entry_point(self, screen_x: int, screen_y: int, system: int | None = None) -> tuple[int, int]:
        """屏幕上的一个点，按坐标系写成输入框里的 X、Y。"""
        system = self._system if system is None else system
        if system == ABSOLUTE:
            return screen_x, screen_y
        return self.app.current_mapping().to_image(screen_x, screen_y)

    def fill_point(self, x: int, y: int, screen_x: int, screen_y: int) -> None:
        """第一页取来的点：按当前的坐标系填进输入框。"""
        self._fill(*self.entry_point(screen_x, screen_y))

    def _fill(self, x: int, y: int) -> None:
        for entry, value in ((self.x_entry, x), (self.y_entry, y)):
            entry.delete(0, "end")
            entry.insert(0, str(value))
        self._update_labels()

    def _system_changed(self) -> None:
        # 换了坐标系，输入框里的点还是屏幕上的同一个点，只是换一种写法。
        previous, self._system = self._system, self.system_box.current()
        self.system_hint.configure(text=COORDINATE_SYSTEMS[self._system][1])
        try:
            screen_x, screen_y = self.screen_point(previous)
            x, y = self.entry_point(screen_x, screen_y)
        except ValueError:
            self._update_labels()
            return
        self._fill(x, y)

    def take_cursor(self) -> None:
        screen_x, screen_y = win32util.cursor_pos()
        try:
            x, y = self.entry_point(screen_x, screen_y)
        except ValueError as error:
            self.app.fail(str(error))
            return
        self._fill(x, y)
        logger.info("取当前鼠标位置：屏幕 (%d, %d)", screen_x, screen_y)

    def target_changed(self) -> None:
        self._update_labels()

    def _update_labels(self) -> None:
        selected = self.app.capture_page.selected
        if selected is None:
            self.target_label.configure(text="还没有选择（在“窗口获取”页里选）", foreground=HINT_COLOR)
        else:
            self.target_label.configure(
                text="%s（句柄 %d）" % (selected.display_title, selected.hwnd), foreground=self.app.text_color
            )
        try:
            screen_x, screen_y = self.screen_point()
        except ValueError as error:
            if not self.x_entry.get().strip() and not self.y_entry.get().strip():
                # 还没填：不算错，给一句提示就行。
                self.screen_label.configure(text="填入 X、Y 后显示对应的屏幕坐标", foreground=HINT_COLOR)
            else:
                self.screen_label.configure(text=str(error), foreground=ERROR_COLOR)
        else:
            self.screen_label.configure(text="→ 屏幕坐标 (%d, %d)" % (screen_x, screen_y), foreground=self.app.text_color)
        self._update_cursor()

    def _update_cursor(self) -> None:
        screen_x, screen_y = win32util.cursor_pos()
        text = "当前光标：屏幕 (%d, %d)" % (screen_x, screen_y)
        try:
            x, y = self.entry_point(screen_x, screen_y)
        except ValueError:
            pass
        else:
            text += "，窗口 (%d, %d)" % (x, y)
        self.cursor_label.configure(text=text)

    def _tick(self) -> None:
        if self._closing:
            return
        self._update_cursor()
        self.after(CURSOR_INTERVAL_MS, self._tick)

    # ---- 启用、停用 ----

    def toggle_arm(self) -> None:
        if self._armed:
            self.disarm()
        else:
            self.arm()

    def arm(self) -> bool:
        controller = self.app.controller
        if controller is None:
            self.app.fail("输入模拟组件不可用，没法启用。")
            return False
        try:
            self.app.com_call_input("启用模拟输入", lambda: setattr(controller, "MoveToEnabled", True))
            self.app.com_call_input("启用模拟输入", controller.Arm, ARM_CONTEXT)
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            return False
        self._armed = True
        self._update_controls()
        logger.info("模拟输入已启用：下面的按钮会真的操作鼠标。")
        return True

    def disarm(self) -> bool:
        if getattr(self.app, "state_page", None) is not None and self.app.state_page.owns_input:
            self.app.state_page.stop()
        self._armed = False
        self._update_controls()
        if self.app.controller is None:
            return False
        try:
            released = self.app.com_call_input("停用模拟输入", self.app.controller.Disarm)
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            return False
        if released is False:
            self.app.fail("模拟输入已停用，但组件无法确认鼠标键和按键都已经松开。")
            return False
        logger.info("模拟输入已停用。")
        return True

    def _sync_armed(self) -> None:
        """动作失败后组件会自己停用，按组件的实际状态改界面。"""
        armed = False
        if self.app.controller is not None:
            try:
                armed = bool(self.app.com_call_input("查询模拟输入状态", lambda: self.app.controller.Armed))
            except comhost.ComponentError:
                armed = False
        self._armed = armed
        self._update_controls()

    def _ensure_armed(self) -> bool:
        """每次动作前问组件一次；没有启用就说明原因，不发任何东西。"""
        if getattr(self.app, "state_page", None) is not None and self.app.state_page.owns_input:
            self.app.fail("请先停止状态机，再手动发送输入")
            return False
        if self.app.controller is None:
            self.app.fail("输入模拟组件不可用，见日志。")
            return False
        try:
            armed = bool(self.app.com_call_input("查询模拟输入状态", lambda: self.app.controller.Armed))
        except comhost.ComponentError as error:
            self._armed = False
            self._update_controls()
            self.app.fail(error.text)
            return False
        self._armed = armed
        if not armed:
            self._update_controls()
            self.app.fail("模拟输入还没有启用。先点“启用模拟输入”。")
            return False
        return True

    # ---- 动作 ----

    def _perform(self, name: str, action, uses_point: bool) -> None:
        """做一个动作并写日志。带坐标的动作调 action(x, y)，不带坐标的调 action()。"""
        if not self._ensure_armed():
            return
        button = self._button.get()
        try:
            if uses_point:
                x = parse_coordinate(self.x_entry.get(), "X")
                y = parse_coordinate(self.y_entry.get(), "Y")
                if self._relative():
                    self.app.validate_target()
                    screen_x, screen_y = self.app.current_mapping().to_screen(x, y)
                    where = "窗口 (%d, %d)，屏幕 (%d, %d)" % (x, y, screen_x, screen_y)
                else:
                    screen_x, screen_y = x, y
                    where = "屏幕 (%d, %d)" % (screen_x, screen_y)
                action(screen_x, screen_y)
            else:
                where = "鼠标当前位置"
                action()
        except ValueError as error:
            self.app.fail(str(error))
            return
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            self._sync_armed()
            return
        logger.info("%s%s：%s", name, "" if name == "移动到" else "（%s）" % button, where)

    def move_to(self) -> None:
        self._perform("移动到", lambda x, y: self.app.com_call_input("移动鼠标", self.app.controller.MoveTo, x, y), True)

    def click(self) -> None:
        self._perform("单击", self._click_at, True)

    def _click_at(self, x: int, y: int) -> None:
        self.app.com_call_input("单击", self.app.controller.ClickAt, self._button.get(), x, y)

    def button_down(self) -> None:
        self._perform("按下", lambda: self.app.com_call_input("按下鼠标键", self.app.controller.ButtonDown, self._button.get()), False)

    def button_up(self) -> None:
        self._perform("松开", lambda: self.app.com_call_input("松开鼠标键", self.app.controller.ButtonUp, self._button.get()), False)

    def _key_name(self) -> str:
        key = self.key_entry.get().strip()
        if not key:
            raise ValueError("请填写按键名，例如 A、ENTER、SPACE 或 F1。")
        return key.upper()

    def _modifiers(self) -> tuple[str, ...]:
        return tuple(name for name, selected in self.modifier_vars.items() if selected.get())

    def _focus_keyboard_target(self) -> None:
        self.app.validate_target()
        selected = self.app.capture_page.selected
        if not win32util.activate_window(selected.hwnd):
            raise ValueError("无法激活第一页选中的目标窗口，请检查窗口状态和权限。")

    def key_tap(self) -> None:
        if not self._ensure_armed():
            return
        try:
            key, modifiers = self._key_name(), self._modifiers()
            self._focus_keyboard_target()
            self.app.com_call_input("敲击按键", self.app.controller.KeyTapWith, key, modifiers)
        except ValueError as error:
            self.app.fail(str(error))
            return
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            self._sync_armed()
            return
        logger.info("敲击按键 %s", "+".join((*modifiers, key)))

    def key_down(self) -> None:
        if not self._ensure_armed():
            return
        try:
            key = self._key_name()
            self._focus_keyboard_target()
            self.app.com_call_input("按住按键", self.app.controller.KeyDown, key)
        except ValueError as error:
            self.app.fail(str(error))
            return
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            self._sync_armed()
            return
        logger.info("按住按键 %s", key)

    def key_up(self) -> None:
        if not self._ensure_armed():
            return
        try:
            key = self._key_name()
            self._focus_keyboard_target()
            self.app.com_call_input("松开按键", self.app.controller.KeyUp, key)
        except ValueError as error:
            self.app.fail(str(error))
            return
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            self._sync_armed()
            return
        logger.info("松开按键 %s", key)

    def type_text(self) -> None:
        if not self._ensure_armed():
            return
        text = self.text_entry.get()
        try:
            self._focus_keyboard_target()
            typed = self.app.com_call_input("输入文本", self.app.controller.TypeText, text)
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            self._sync_armed()
            return
        except ValueError as error:
            self.app.fail(str(error))
            return
        logger.info("输入文本 %d 个字符", typed)

    def release_all(self) -> None:
        if not self._ensure_armed():
            return
        try:
            released = self.app.com_call_input("全部松开", self.app.controller.ReleaseAll)
        except comhost.ComponentError as error:
            self.app.fail(error.text)
            self._sync_armed()
            return
        if released is False:
            self.app.fail("组件无法确认鼠标键和按键都已经松开。")
        else:
            logger.info("全部松开：完成")

    # ---- 界面状态 ----

    def _update_controls(self) -> None:
        state = "normal" if self._armed else "disabled"
        for button in self.action_buttons.values():
            button.configure(state=state)
        self.release_button.configure(state=state)
        for button in (self.key_tap_button, self.key_down_button, self.key_up_button, self.type_text_button):
            button.configure(state=state)
        self.arm_button.configure(text="停用模拟输入" if self._armed else "启用模拟输入")
        if self._armed:
            text, color = "● 已启用：下面的按钮会真的操作桌面上的鼠标。", ARMED_COLOR
        else:
            text, color = "未启用：不会发出任何鼠标输入。", HINT_COLOR
        self.arm_label.configure(text=text, foreground=color)
        self.app.update_status()

    def close(self) -> None:
        self._closing = True
