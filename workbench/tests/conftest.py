"""pytest 公共设置。"""
from __future__ import annotations

import importlib.util
import sys
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

import pytest

WORKBENCH = Path(__file__).resolve().parents[1]

# 工作台的模块都是顶层模块（workbench.py 是用 python workbench\\workbench.py 直接运行的），
# 测试按同样的方式导入它们：把工作台目录放进 sys.path。这个目录（合成场景生成器、共用夹具）由 pytest 自己加进去。
sys.path.insert(0, str(WORKBENCH))


@pytest.fixture(scope="module")
def tk_root():
    """每个测试文件共用一个隐藏的 Tk 根解释器，文件跑完就销毁。

    反复创建、销毁 Tk 根解释器会间歇性地初始化失败（读取 tk.tcl 报文件不存在），共用一个可以避开它；
    按文件共用是为了同一时刻进程里只有一个。
    """
    import win32util

    win32util.enable_dpi_awareness()
    application = tk.Tk()
    application.withdraw()
    yield application
    application.destroy()


@pytest.fixture(scope="session")
def smoke():
    """窗口获取冒烟测试的模块：借用它的四色测试窗口。按路径加载，那个模块导入时没有副作用。"""
    import comhost

    path = Path(comhost.COMPONENTS) / "window-capture" / "tests" / "python_smoke.py"
    spec = importlib.util.spec_from_file_location("testbox_window_capture_smoke", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _offscreen(smoke, title: str, in_taskbar: bool) -> SimpleNamespace:
    """在桌面范围之外建一个四色测试窗口：不抢焦点。in_taskbar 为 False 时是工具窗口，不出现在任务栏里。

    给出的是 holder：holder.handle 在关窗以后还留着那个编号，方便测“窗口没了”；holder.close() 负责关窗。
    """
    import win32util

    left, top, right, bottom = win32util.desktop_rect()
    window = smoke.TestWindow(right + 100, bottom + 100, title, in_taskbar=in_taskbar)
    return SimpleNamespace(handle=window.handle, close=window.close, title=title, rect=(right + 100, bottom + 100, right + 302, bottom + 250))


@pytest.fixture
def offscreen_window(smoke):
    """桌面范围之外的测试窗口，工具窗口（不出现在任务栏里，也不算候选窗口）。"""
    holder = _offscreen(smoke, "TestBox offscreen target", in_taskbar=False)
    yield holder
    holder.close()


@pytest.fixture
def listed_window(smoke):
    """桌面范围之外的测试窗口，算应用窗口：会出现在 ListWindowsForPid 的候选里（任务栏上会有一瞬间多出一项）。"""
    holder = _offscreen(smoke, "TestBox listed target", in_taskbar=True)
    yield holder
    holder.close()
