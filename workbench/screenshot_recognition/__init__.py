"""截图模板识别的引擎：按 PID 截取目标窗口，手工建模板并实时识别。

原来是独立程序，现在是 TestBox 工作台（上一级目录）第一页“窗口获取”背后的引擎，代码原样搬过来。
截图和找窗口不再自己调用 Win32，改走 TestBox.WindowCapture 组件：见 window_capture 和 process_picker。
主窗口在上一级目录的 capture_page.py 里。
"""

__version__ = "0.1.0"
