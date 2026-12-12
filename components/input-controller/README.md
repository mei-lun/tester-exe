# TestBox.InputController

鼠标和键盘模拟的 COM 组件（进程内 DLL，x64）。接口 `IInputController` 是双接口：C++、C# 走 vtable 早绑定，
Python 和脚本语言走 `IDispatch` 晚绑定。输入一律经 `SendInput` 发出，不需要驱动，也不需要改系统设置。

## 来源和范围

- 从 input-controller 的 C++ bridge 移植：键名表（`src/key_table.cpp`）、SendInput 后端（`src/sendinput_backend.cpp`）
  和核心状态机（`src/input_core.cpp`）原样搬来。原来靠标准输入输出传 JSON 行的 `BridgeCore` 换成带类型的
  `InputCore`，外面再包一层 COM 门面（`src/controller_object.cpp`）。
- 没有移植的部分：
  - HIDDriver 后端。`src/input_backend.h` 里的 `InputBackend` 接缝保留着，原实现在 `tester-exe-hiddriver-integration`
    工作树里。
  - Python 一侧的子进程/队列控制器，以及 `coordinates.py` 里的 `CaptureMapping`。
- 主体循环、测试用例的组织方式不在本组件范围内。

## 目录

```
TestBoxInput.idl        接口定义；build.cmd 用 MIDL 生成头文件和类型库
src/                    实现：键名表、SendInput 后端、核心、COM 门面、DLL 导出
res/                    类型库资源、版本信息、导出表
manifest/               免注册用的清单
tests/                  C++ 测试、测试宿主清单、Python 冒烟测试
build.cmd               构建脚本
../comlib/              两个组件共用的 COM 样板（类工厂、IDispatch、错误信息、注册、DPI）
```

## 构建

```
build.cmd            :: DLL 和测试程序（也可以 build.cmd dll 或 build.cmd tests）
```

需要 Visual Studio 2022 的“使用 C++ 的桌面开发”工作负载和 Windows SDK（脚本用 vswhere 自动定位），只支持 x64。
构建不改系统：DLL 不会注册，测试也不发真实输入（除非显式加参数）。

产物：

| 文件 | 用途 |
| --- | --- |
| `bin\x64\TestBox.InputController.dll` | 组件 |
| `bin\x64\TestBox.InputController.manifest` | 免注册清单，必须和 DLL 放在同一目录 |
| `bin\x64\TestBoxInput_h.h`、`TestBoxInput_i.c` | C++ 宿主用的接口声明和 IID/CLSID 定义 |
| `build\tests\input_controller_tests.exe` | 测试程序（DLL 复制在它旁边） |
| `build\obj\dll\TestBox.InputController.map` | 崩溃地址对照表 |

## 测试

| 命令 | 内容 |
| --- | --- |
| `build\tests\input_controller_tests.exe` | 键名表、SendInput 后端（假发送函数）、核心状态机、COM 门面和晚绑定、免注册激活、跨单元调用、DLL 导出。不向系统发送任何输入 |
| 同上，加 `--real-input` | 另外发几次**位移为零**的鼠标移动，确认真实 `SendInput` 路径是通的。光标不动，但别在没人守着的时候跑 |
| 同上，加 `--register` | 另外做一次“按用户登记 → 注销”的往返，会临时写 `HKCU\Software\Classes`，结束时恢复 |
| `python tests\python_smoke.py` | pywin32 冒烟：按 ProgID 激活、晚绑定、失败时 `com_error` 里的内容。同样不发输入 |
| `python tests\python_smoke.py --registered` | 同上，但走注册表（先按下面的办法登记） |

进程以非零码退出表示有断言失败，输出里以 `FAIL` 开头的行是失败项。

## 在宿主里使用

ProgID 是 `TestBox.InputController`，CLSID 是 `{545B62AE-5A1A-4387-9B7A-951740767E30}`。
宿主用之前要先 `CoInitializeEx`，用完在 `CoUninitialize` **之前**放掉对象引用（见“生存期”）。

### 免注册（不改注册表）

清单 `manifest\TestBox.InputController.manifest` 里的 `<file>` 和 `<comInterfaceExternalProxyStub>` 两段
有两种用法：

1. 合并进宿主程序自己的清单（`宿主.exe.manifest`，或嵌进 EXE 的 `RT_MANIFEST` 资源）。C++ 测试程序和
   C++ 宿主用这种。
2. 程序里用 `CreateActCtxW` 加载这个清单文件，`ActivateActCtx` 之后再激活。不能自带清单的宿主（Python）用这种。

### 注册

```
regsvr32 /s /n /i:user bin\x64\TestBox.InputController.dll     :: 登记到当前用户，不需要管理员
regsvr32 /s /n /u /i:user bin\x64\TestBox.InputController.dll  :: 注销（可以重复执行）
regsvr32 /s bin\x64\TestBox.InputController.dll                :: 登记到本机，需要管理员
regsvr32 /s /u bin\x64\TestBox.InputController.dll             :: 从本机注销
```

`/s` 是不弹提示框，结果看退出码。不加的话 regsvr32 会弹一个提示框并等人点确定，脚本会卡在那里。

登记的是 CLSID、ProgID 和类型库。DLL 移动或删除后要先注销，否则按 ProgID 激活会找不到服务器。
按用户登记和注销验证过；登记到本机需要管理员权限，没有验证。

### Python（pywin32）

```python
import ctypes, os
from ctypes import wintypes
import pythoncom
import win32com.client

class ACTCTXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("dwFlags", wintypes.DWORD), ("lpSource", wintypes.LPCWSTR),
                ("wProcessorArchitecture", wintypes.WORD), ("wLangId", wintypes.WORD),
                ("lpAssemblyDirectory", wintypes.LPCWSTR), ("lpResourceName", wintypes.LPCWSTR),
                ("lpApplicationName", wintypes.LPCWSTR), ("hModule", wintypes.HMODULE)]

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateActCtxW.restype = wintypes.HANDLE
kernel32.CreateActCtxW.argtypes = [ctypes.POINTER(ACTCTXW)]

manifest = os.path.abspath(r"bin\x64\TestBox.InputController.manifest")
activation = ACTCTXW(cbSize=ctypes.sizeof(ACTCTXW), lpSource=manifest)
context = kernel32.CreateActCtxW(ctypes.byref(activation))
cookie = ctypes.c_size_t()
kernel32.ActivateActCtx(context, ctypes.byref(cookie))       # 登记过的话，这一步和上一步都不需要

pythoncom.CoInitialize()
try:
    controller = win32com.client.Dispatch("TestBox.InputController")
    controller.MaxTextLength = 64        # 设置只能在 Arm 之前改
    controller.Arm("my scenario")
    controller.KeyTapWith("s", ("ctrl",))
    controller.TypeText("hello")
    if not controller.Disarm():          # False 表示无法确认按键都已释放
        raise RuntimeError(controller.LastError)
    del controller                       # 必须在 CoUninitialize 之前放掉
finally:
    pythoncom.CoUninitialize()
    kernel32.DeactivateActCtx(0, cookie)
    kernel32.ReleaseActCtx(context)
```

失败时 pywin32 抛 `pywintypes.com_error`：`args[0]` 是 `DISP_E_EXCEPTION`，组件真正的错误码在
`args[2][5]`（`EXCEPINFO.scode`），`args[2][1]`、`args[2][2]` 是来源和原因说明。参数类型不对时类型库在调用
组件之前就拒绝，`args[0]` 是 `DISP_E_TYPEMISMATCH`，`args[3]` 指出是第几个参数。

### C++

```cpp
#include <objbase.h>
#include "TestBoxInput_h.h"
#include "TestBoxInput_i.c"   // IID、CLSID 的定义

::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
IInputController* controller = nullptr;
::CoCreateInstance(CLSID_InputController, nullptr, CLSCTX_INPROC_SERVER, IID_IInputController,
                   reinterpret_cast<void**>(&controller));
VARIANT_BOOL released = VARIANT_FALSE;
controller->Arm(L"my scenario");
controller->Click(L"left");
controller->Disarm(&released);   // VARIANT_FALSE 表示无法确认按键都已释放
controller->Release();
::CoUninitialize();
```

## 接口

完整的定义在 `TestBoxInput.idl`（带每个成员的说明），下面是概要。键名不区分大小写。

### 只读状态

| 属性 | 含义 |
| --- | --- |
| `Version` | 组件版本，`0.1.0` |
| `KeyTableVersion` | 键名表版本 |
| `Armed` | 从 `Arm()` 成功到 `Disarm()`、`Abort()`、动作失败或 `Shutdown()` 之间为 True |
| `Connected` | 输入后端可以发送输入 |
| `ShuttingDown` | `Shutdown()` 之后为 True，对象不再接受动作 |
| `ReleaseConfirmed` | False 表示系统上可能还有按下的键或鼠标键 |
| `HeldKeys`、`HeldButtons` | 本对象当前按住的键、鼠标键（字符串数组） |
| `ArmContext` | `Arm()` 传进来的上下文，供日志用 |
| `LastError` | 最近一次后端失败的文字 |
| `ExpiredHoldCount`、`LastExpiredKeys`、`LastExpiredButtons` | 看门狗到期释放的次数和内容 |
| `SupportsRelativeMove`、`SupportsAbsoluteMove`、`SupportsScroll`、`SupportsKeyHold`、`SupportsModifiers` | 后端能力 |

### 设置（只能在未 Arm 时修改）

| 属性 | 范围 | 默认 |
| --- | --- | --- |
| `MaxTextLength` | 1..256 | 128 |
| `MaxHoldMs` | 1..60000 | 3000 |
| `PressDelayMs` | 0..1000 | 30 |
| `TypeCharDelayMs` | 0..1000 | 30 |
| `WatchdogTickMs` | 1..1000 | 10 |
| `MoveToEnabled` | True/False | False |

### 控制

| 方法 | 含义 |
| --- | --- |
| `Arm(context)` | 启用输入。成功之前所有动作都被拒绝。`context` 可省略 |
| `Disarm()` | 拒绝后续动作并释放全部按键和鼠标键。返回 False 表示无法确认释放 |
| `ReleaseAll()` | 不退出 Arm 状态，只释放全部按键和鼠标键 |
| `Abort()` | 停止接受动作，并让进行中的 `TypeText` 在下一个字符前停下。再 `Arm()` 可继续 |
| `Shutdown()` | 释放全部按键后永久关闭对象 |

### 鼠标

| 方法 | 含义 |
| --- | --- |
| `MoveRelative(dx, dy)` | 相对移动，`dx`、`dy` 各在 -127..127。受系统的指针速度和加速影响 |
| `MoveTo(x, y)` | 移到虚拟桌面上的像素坐标。需要 `MoveToEnabled = True` |
| `Click(button)` | `left`、`right`、`middle` |
| `ClickAt(button, x, y)` | 先 `MoveTo` 再 `Click`。需要 `MoveToEnabled = True` |
| `ButtonDown(button)`、`ButtonUp(button)` | 按住、松开 |

### 键盘

| 方法 | 含义 |
| --- | --- |
| `KeyTap(key)` | 敲一个键 |
| `KeyTapWith(key, modifiers)` | 按住修饰键再敲。`modifiers` 是字符串数组（Python 里直接传元组或列表），重复的只按一次 |
| `KeyDown(key)`、`KeyUp(key)` | 按住、松开 |
| `TypeText(text)` | 按 US 键盘布局输入文本：可打印的 ASCII、换行和制表符。返回实际输入的字符数 |

键名表在 `src/key_table.cpp`：字母、数字、标点、`ENTER`、`ESC`、`BACKSPACE`、`TAB`、`SPACE`、`F1`..`F12`、
方向键、编辑键、小键盘键，以及修饰键 `LEFTCTRL`、`LEFTSHIFT`、`LEFTALT`、`LEFTMETA`（Windows 键）和对应的
`RIGHT*`。不带左右的 `CTRL`、`SHIFT`、`ALT`、`META` 指左侧键。不认识的名字返回 `E_INVALIDARG`。

## 安全机制

- **先 Arm 才有输入。** 对象创建后什么都不发，`Arm()` 之前所有动作返回 `INPUT_E_NOT_ARMED`。
- **只释放自己按下的。** 释放时只发本对象按下的键和鼠标键的抬起事件，不碰用户自己按着的键。
- **看门狗。** 有键或鼠标键按住时，超过 `MaxHoldMs` 自动释放（`ButtonDown`、`KeyDown` 长按），并计入
  `ExpiredHoldCount`。没有按住的东西时看门狗不轮询。
- **释放确认。** `Disarm()`、`ReleaseAll()`、`Shutdown()` 返回 False（`INPUT_E_RELEASE_UNCONFIRMED`）
  表示没法确认按键已经全部松开，调用方应该把这个当成严重错误。
- **动作失败即退出 Arm 状态。** 发送失败（常见原因是 UIPI：目标以更高权限运行）之后 `Armed` 变回 False。
- **`Abort()` 可打断。** `TypeText` 每个字符之前检查一次。

## 错误码

参数不合法一律返回系统的 `E_INVALIDARG`，具体原因通过 `IErrorInfo` 给出（Python 的 `com_error`、C# 的
`COMException` 都能读到）。组件自己的错误码：

| 错误码 | 值 | 含义 |
| --- | --- | --- |
| `INPUT_E_NOT_ARMED` | 0x80040200 | 还没有 `Arm()` |
| `INPUT_E_DRIVER_UNAVAILABLE` | 0x80040201 | 输入后端不可用 |
| `INPUT_E_DRIVER_ERROR` | 0x80040202 | 系统拒绝了输入（常见原因是 UIPI） |
| `INPUT_E_MOVE_FAILED` | 0x80040203 | 光标到不了目标位置 |
| `INPUT_E_UNSUPPORTED_OPERATION` | 0x80040204 | 绝对移动还没有启用 |
| `INPUT_E_ROLLOVER_FULL` | 0x80040205 | 同时按住的键超过 6 个 |
| `INPUT_E_INVALID_STATE` | 0x80040206 | 当前状态不允许这个动作（比如已 Arm 时改设置、按住的键再敲） |
| `INPUT_E_UNSUPPORTED_CHARACTER` | 0x80040207 | 文本里有无法键入的字符 |
| `INPUT_E_SHUTTING_DOWN` | 0x80040208 | 对象已经 `Shutdown()` |
| `INPUT_E_ABORTED` | 0x80040209 | 动作被 `Abort()` 中止 |
| `INPUT_E_RELEASE_UNCONFIRMED` | 0x8004020A | 无法确认按键已经全部释放 |
| `INPUT_E_INTERNAL_ERROR` | 0x8004020B | 组件内部的未预期错误 |

## 坐标与 DPI

组件在创建对象时把宿主进程声明为 Per-Monitor V2 DPI 感知（宿主自己声明过则不动）。坐标一律是虚拟桌面上
的物理像素，鼠标操作期间线程按“DPI 感知”执行，所以截图和点击用的是同一套像素坐标。

## 线程和生存期

- 线程模型是 Both：对象可以建在 STA 或 MTA 里，也可以从多个线程调用（内部有互斥锁）。建在 STA 线程上时，
  其他线程经代理调用它需要 STA 线程泵消息。
- 宿主应当在 `CoUninitialize` 之前放掉全部对象引用。没有做到的话也不会出问题，但要付出一点代价：
  本 DLL 加载后给自己留了一个模块引用，直到进程结束都不会被卸载。原因是实测（Windows 11 build 26300）
  宿主做完最后一次 `CoUninitialize` 之后，COM 会在对象的看门狗线程退出时直接卸载进程内服务器 DLL，
  不再询问 `DllCanUnloadNow`；对象这时如果还在析构，剩下的代码就执行在已经解除映射的内存里
  （见 `comlib.h` 的 `pinModule`）。
- `DllCanUnloadNow` 回答“可以卸载”之前会先放掉缓存的类型信息。`DllMain` 里不做任何 COM 调用。

## 已验证和未验证

在本机（Windows 11 build 26300）验证过：

- C++ 编译和链接零警告（`/W4 /WX`）；同样的源码连续构建两次，DLL 和测试程序逐字节一致。
- C++ 测试全部通过：不发送输入 1509 项；加 `--real-input` 1518 项；加 `--register` 1530 项。
- Python 冒烟：免注册激活 26 项、按用户登记后经注册表激活 25 项，进程正常退出。

没有验证：

- 通过 COM 接口向真实目标程序点击、输入（目标程序 `UEMMO.exe` 的验收还没有做）。
- 显示器缩放不是 100%、多显示器的环境。
- `TypeText` 依赖目标线程使用 US 键盘布局。

改动 `src/errors.h` 的错误码编号时，同步上面“错误码”一节。
