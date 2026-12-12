# TestBox 组件

计划见 [docs/testbox-plan.md](../docs/testbox-plan.md)。这里是可以单独构建的 COM 组件（进程内 DLL，x64）。
主体循环和用例的组织方式还没有定，不在这些组件里。

| 目录 | 组件 | 做什么 |
| --- | --- | --- |
| `input-controller/` | `TestBox.InputController` | 鼠标和键盘模拟，经 `SendInput` 发出 |
| `window-capture/` | `TestBox.WindowCapture` | 找进程、找窗口、核对句柄、三种后端截图 |
| `comlib/` | — | 两个组件共用的 COM 样板：类工厂、`IDispatch`、错误信息、注册、DPI |

两个组件都是双接口（C++、C# 早绑定，Python 和脚本语言晚绑定），可以免注册使用，也可以用 `regsvr32` 登记。
接口、宿主写法、错误码和验证情况见各自目录里的 README。

```
components\input-controller\build.cmd     :: 构建一个组件：DLL 和测试程序
components\window-capture\build.cmd
```

需要 Visual Studio 2022 的“使用 C++ 的桌面开发”工作负载和 Windows SDK。构建不改系统。

仓库根目录的 `workbench/` 是这两个组件的第一个宿主程序：双击根目录的 `start.cmd` 打开，
见 [workbench/README.md](../workbench/README.md)。

原来的实现（input-controller 的 C++ bridge、screenshot-recognition 的 Python 程序）保留在 git 历史里，
见提交 `a4db0c9`；工作树里不再保留。
