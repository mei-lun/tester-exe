"""统一调用现有输入组件，将状态机的按键保持在短时间窗口内。"""

from .engine import RunError


class KeyOutput:
    def __init__(self, invoke, controller, guard, log, mapping=None):
        self.invoke, self.controller, self.guard, self.log = invoke, controller, guard, log
        self.mapping = mapping
        self.keys = ()
        self.button = None
        self.until = 0

    def press(self, binding, now, *, extra=(), cap_ms=None):
        if self.keys or self.button:
            raise RunError("上一组按键还未释放")
        self.guard()
        keys = tuple(dict.fromkeys((*extra, *binding.keys)))
        duration = binding.hold_ms if cap_ms is None else min(binding.hold_ms, cap_ms)
        self.keys = keys
        self.until = now + duration / 1000
        self.log(f"按键 {'+'.join(keys)}（{duration} ms）")
        if self.controller is not None:
            for key in keys:
                self.invoke("状态机按下", self.controller.KeyDown, key)

    def poll(self, now):
        if (self.keys or self.button) and now >= self.until:
            self.release()
        return not (self.keys or self.button)

    def mouse(self, kind, button, x, y, hold_ms, now):
        self.guard()
        self.log(f"鼠标 {kind} {button}（截图坐标 {x}, {y}）")
        if self.controller is None:
            if kind == "hold":
                self.button, self.until = button, now + hold_ms / 1000
            return
        screen_x, screen_y = self.mapping().to_screen(x, y)
        if kind == "click":
            self.invoke("状态机鼠标点击", self.controller.ClickAt, button, screen_x, screen_y)
        else:
            self.invoke("状态机鼠标移动", self.controller.MoveTo, screen_x, screen_y)
            if kind == "hold":
                self.guard()
                self.button, self.until = button, now + hold_ms / 1000
                self.invoke("状态机鼠标按下", self.controller.ButtonDown, button)

    def release(self):
        if not (self.keys or self.button):
            return
        if self.controller is not None:
            released = self.invoke("状态机释放键鼠", self.controller.ReleaseAll)
            if released is False:
                raise RunError("无法确认状态机按键已释放，请检查输入组件")
        self.keys = ()
        self.button = None
