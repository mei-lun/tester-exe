"""连接 TestBox.WindowCapture 组件（免注册激活），截图和窗口枚举两个模块共用。

COM 对象不跨线程共用：采样线程、界面线程、一次性的后台线程各用自己的对象，第一次用到时才建。
"""
from __future__ import annotations

import threading

import pythoncom

import comhost

_local = threading.local()


class ComponentUnavailable(RuntimeError):
    """组件加载不出来：DLL 还没有构建，或者清单有问题。说明里带着该怎么办。"""


def window_capture():
    """本线程用的 TestBox.WindowCapture 对象（晚绑定）。"""
    component = getattr(_local, "window_capture", None)
    if component is None:
        pythoncom.CoInitialize()  # 已经初始化过的线程再调用一次没有副作用
        try:
            component = comhost.capture_object()
        except comhost.ComponentError as error:
            raise ComponentUnavailable(error.text) from None
        _local.window_capture = component
    return component
