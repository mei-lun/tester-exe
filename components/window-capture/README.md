# TestBox.WindowCapture

窗口获取的 COM 组件（进程内 DLL，x64）：找进程、找窗口、核对句柄、三种后端把窗口截成像素。接口
`IWindowCapture` 是双接口：C++、C# 走 vtable 早绑定，Python 和脚本语言走 `IDispatch` 晚绑定。
截图不激活窗口、不改变前台焦点，也不需要驱动。

## 来源和范围

- 从 screenshot-recognition 的 `window_capture.py` 和 `process_picker.py` 移植，行为和原来一致（见“已验证和
  未验证”里的逐项对比）。原来的 `pillow_window` 后端改名为 `window_dc`，取法相同（`GetDC` + `BitBlt`，
  和 Pillow 13.0.0 的 `ImageGrab.grab(window=hwnd)` 逐像素一致），旧名仍然接受。
- 不再依赖 Pillow、NumPy、OpenCV：帧是原始的 BGR 字节，模板匹配等留给调用方。
- 没有移植的部分：采集器、模板识别和子进程/队列那一层应用逻辑，以及 `CaptureMapping`。
- 主体循环、测试用例的组织方式不在本组件范围内。

## 目录

```
TestBoxWindowCapture.idl   接口定义；build.cmd 用 MIDL 生成头文件和类型库
src/capture_core.*         核心：枚举、核对句柄、三种截图后端。不涉及 COM，单元测试直接链接
src/capture_object.*       COM 门面：值对象、IWindowCapture、帧
src/dll.cpp                DLL 导出；errors.h 错误码；version.h 版本
res/                       类型库资源、导出表
manifest/                  免注册用的清单
tests/                     C++ 测试、测试宿主清单、Python 冒烟测试
build.cmd                  构建脚本
../comlib/                 两个组件共用的 COM 样板（类工厂、IDispatch、错误信息、注册、DPI）
```

## 构建

```
build.cmd            :: DLL 和测试程序（也可以 build.cmd dll 或 build.cmd tests）
```

需要 Visual Studio 2022 的“使用 C++ 的桌面开发”工作负载和 Windows SDK（脚本用 vswhere 自动定位），只支持 x64。
构建不改系统：DLL 不会注册。测试会在屏幕上显示几个不抢焦点的小窗口（最短的几十毫秒，最长的两秒左右），
不改桌面上的任何内容。

产物：

| 文件 | 用途 |
| --- | --- |
| `bin\x64\TestBox.WindowCapture.dll` | 组件 |
| `bin\x64\TestBox.WindowCapture.manifest` | 免注册清单，必须和 DLL 放在同一目录 |
| `bin\x64\TestBoxWindowCapture_h.h`、`TestBoxWindowCapture_i.c` | C++ 宿主用的接口声明和 IID/CLSID 定义 |
| `build\tests\window_capture_tests.exe` | 测试程序（DLL 复制在它旁边） |
| `build\obj\dll\TestBox.WindowCapture.map` | 崩溃地址对照表 |

## 测试

| 命令 | 内容 |
| --- | --- |
| `build\tests\window_capture_tests.exe` | 核心（名字、进程、窗口、三种后端的像素）、COM 门面和晚绑定、免注册激活、跨单元调用、DLL 导出 |
| 同上，加 `--register` | 另外做一次“按用户登记 → 注销”的往返，会临时写 `HKCU\Software\Classes`，结束时恢复 |
| `python tests\python_smoke.py` | pywin32 冒烟：按 ProgID 激活、晚绑定、对象数组、取像素、失败时 `com_error` 里的内容 |
| `python tests\python_smoke.py --registered` | 同上，但走注册表（先按下面的办法登记） |

进程以非零码退出表示有断言失败，输出里以 `FAIL` 开头的行是失败项。被别的窗口盖住时 `screen_region` 的像素
检查会跳过，并打印一行 `skip`。

## 在宿主里使用

ProgID 是 `TestBox.WindowCapture`，CLSID 是 `{6D42D85A-E5F4-4E54-A8B1-A0C3D37C705C}`。
宿主用之前要先 `CoInitializeEx`，用完在 `CoUninitialize` **之前**放掉对象引用（见“生存期”）。

### 免注册（不改注册表）

清单 `manifest\TestBox.WindowCapture.manifest` 里的 `<file>` 和 `<comInterfaceExternalProxyStub>` 两段
有两种用法：

1. 合并进宿主程序自己的清单（`宿主.exe.manifest`，或嵌进 EXE 的 `RT_MANIFEST` 资源）。C++ 测试程序和
   C++ 宿主用这种。
2. 程序里用 `CreateActCtxW` 加载这个清单文件，`ActivateActCtx` 之后再激活。不能自带清单的宿主（Python）用这种。

### 注册

```
regsvr32 /s /n /i:user bin\x64\TestBox.WindowCapture.dll     :: 登记到当前用户，不需要管理员
regsvr32 /s /n /u /i:user bin\x64\TestBox.WindowCapture.dll  :: 注销（可以重复执行）
regsvr32 /s bin\x64\TestBox.WindowCapture.dll                :: 登记到本机，需要管理员
regsvr32 /s /u bin\x64\TestBox.WindowCapture.dll             :: 从本机注销
```

`/s` 是不弹提示框，结果看退出码。不加的话 regsvr32 会弹一个提示框并等人点确定，脚本会卡在那里。
登记的是 CLSID、ProgID 和类型库。DLL 移动或删除后要先注销，否则按 ProgID 激活会找不到服务器。
按用户登记和注销验证过；登记到本机需要管理员权限，没有验证。

### Python（pywin32）

激活上下文的写法和 TestBox.InputController 的 README 里的一样，`tests\python_smoke.py` 里有完整的。

```python
capture = win32com.client.Dispatch("TestBox.WindowCapture")

pids = capture.FindPidsByProcessName("UEMMO")          # 同名进程可能有多个实例，全部返回
windows = capture.ListWindowsForPid(pids[0])           # 每个元素是 IWindowInfo；一个进程可能有多个窗口
target = capture.CreateTarget(windows[0].Handle, pids[0])   # 记下进程身份，之后每次截图之前核对
target.Validate()                                      # 窗口没了、换了进程，就抛 com_error
frame = capture.Capture(target.Handle, "print_window", "client")
# frame.Pixels：bytes，自上而下，每行 frame.Stride 字节（补齐到 4 的倍数），前 frame.Width * 3 字节是 BGR
```

要 NumPy 数组的话：

```python
image = numpy.frombuffer(frame.Pixels, numpy.uint8).reshape(frame.Height, frame.Stride)[:, :frame.Width * 3]
```

失败时 pywin32 抛 `pywintypes.com_error`：`args[0]` 是 `DISP_E_EXCEPTION`，组件真正的错误码在
`args[2][5]`（`EXCEPINFO.scode`），`args[2][1]`、`args[2][2]` 是来源和原因说明。参数类型不对时类型库在调用
组件之前就拒绝，`args[0]` 是 `DISP_E_TYPEMISMATCH`，`args[3]` 指出是第几个参数。

### C++

```cpp
#include <objbase.h>
#include "TestBoxWindowCapture_h.h"
#include "TestBoxWindowCapture_i.c"   // IID、CLSID 的定义

::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
IWindowCapture* capture = nullptr;
::CoCreateInstance(CLSID_WindowCapture, nullptr, CLSCTX_INPROC_SERVER, IID_IWindowCapture,
                   reinterpret_cast<void**>(&capture));

SAFEARRAY* windows = nullptr;                       // SAFEARRAY(VARIANT)，元素是 VT_DISPATCH
capture->ListWindowsForPid(pid, &windows);
IWindowTarget* target = nullptr;
capture->CreateTarget(handle, pid, &target);        // 截图之前核对：target->Validate()
ICapturedFrame* frame = nullptr;
capture->Capture(handle, L"print_window", L"client", 0, VARIANT_TRUE, &frame);
SAFEARRAY* pixels = nullptr;                        // SAFEARRAY(BYTE)，每次调用复制一份
frame->get_Pixels(&pixels);

::SafeArrayDestroy(pixels);
frame->Release();
target->Release();
::SafeArrayDestroy(windows);
capture->Release();
::CoUninitialize();
```

## 接口

完整的定义在 `TestBoxWindowCapture.idl`（带每个成员的说明），下面是概要。后端名、区域名都不区分大小写。

### 找进程

| 成员 | 含义 |
| --- | --- |
| `FindPidsByProcessName(executableName)` | 可执行文件名（带不带 `.exe`、大小写都行）→ PID 数组。同名进程全部返回，不替调用方挑 |
| `ListProcessesWithWindows()` | 至少有一个可见、有标题、不小于 50×50 的窗口的进程 → `IProcessInfo` 数组，按名称排序 |
| `GetProcessName(pid)` | 可执行文件名；进程不存在或没权限时是空串 |
| `GetProcessCreateTime(pid)` | 进程创建时间，1970-01-01 起的秒数；读不到时是 0 |

### 找窗口

| 成员 | 含义 |
| --- | --- |
| `DesktopRect`（属性） | 整个虚拟桌面的范围：left、top、right、bottom，物理像素 |
| `ListWindowsForPid(pid)` | 该进程可见的、有尺寸的应用窗口 → `IWindowInfo` 数组，Z 序。输入法、提示等辅助窗口被排除 |
| `FindWindowsByTitle(pid, titleContains)` | 上面的结果里标题包含 `titleContains` 的（不区分大小写）；空串表示不过滤 |
| `GetWindowInfo(handle)` | 一个窗口的信息。句柄不是窗口时返回 `CAPTURE_E_WINDOW_LOST` |

### 核对句柄

HWND 只是编号，窗口销毁后会被系统复用，把旧句柄用到新窗口上会截到完全无关的画面。

| 成员 | 含义 |
| --- | --- |
| `ValidateWindow(handle, expectedPid = 0)` | 句柄仍然是窗口、并且仍属于 `expectedPid`（0 不核对）时返回当前所属的 PID，否则 `CAPTURE_E_WINDOW_LOST` |
| `CreateTarget(handle, pid)` | 记下句柄、PID 和进程创建时间，返回 `IWindowTarget`。`pid` 为 0 时取当前所属的进程 |

### 截图

| 成员 | 含义 |
| --- | --- |
| `Capture(handle, backend, area = "window", expectedPid = 0, fullContent = True)` | 截图，返回 `ICapturedFrame`。`backend` 是 `window_dc`、`print_window`、`screen_region` 之一，`area` 是 `window`（整个窗口）或 `client`（客户区） |

### 值对象

| 对象 | 成员 |
| --- | --- |
| `IWindowInfo` | `Handle`、`Pid`、`Title`（两端的空白已去掉）、`ClassName`、`Left`、`Top`、`Right`、`Bottom`、`Width`、`Height`、`DisplayTitle`（标题为空时是“类名 (hwnd=句柄)”） |
| `IProcessInfo` | `Pid`、`Name`、`WindowCount` |
| `IWindowTarget` | `Handle`、`Pid`、`CreateTime`、`Validate()` |
| `ICapturedFrame` | `Width`、`Height`、`Stride`、`Pixels`、`Left`、`Top`、`Right`、`Bottom`、`Backend`、`Area`、`SaveAsBmp(path)` |

这些对象只由 `WindowCapture` 交出来，不能自己创建。帧的 `Left`、`Top` 是图像原点在屏幕上的位置（物理像素），
切换后端时只要 `area` 不变，原点就不变。

## 截图后端

三种后端的坐标约定一致：图像原点是所截区域的左上角。像素是自上而下的 BGR 字节，每行 `Stride` 字节
（补齐到 4 的倍数），其中前 `Width * 3` 字节是像素。

| `backend` | 能截的区域 | 取的是什么 | 要求 |
| --- | --- | --- | --- |
| `window_dc`（旧名 `pillow_window`） | 只有 `client` | 窗口客户区的绘图表面 | 窗口可见、未最小化，并且客户区完整落在桌面范围内 |
| `print_window` | `window`、`client` | 桌面对这个窗口的合成结果（Win32 `PrintWindow`） | 任何位置都能截，包括屏幕外 |
| `screen_region` | `window`、`client` | 屏幕上那一块区域的像素 | 窗口可见、未最小化、完整落在桌面范围内，并且没有被别的窗口盖住 |

本机实测（Windows 11 build 26300）要知道的几件事：

- **截图成功不等于画面可用。** 不可见的窗口（从没显示过，或者显示后又隐藏了）用 `print_window` 照样返回
  一帧，但内容是整帧空白；`window_dc` 和 `screen_region` 对这种窗口直接报 `CAPTURE_E_NOT_CAPTURABLE`。
- **刚显示的窗口可能还没画出来。** 带 `fullContent` 截“整窗口”取的是桌面的合成结果，窗口刚显示时可能截到
  整帧黑。实测屏幕上的弹出窗口在创建之后调用一次 `DwmFlush` 就有了；屏幕外的弹出窗口在这之后仍然是黑的，
  过 300 毫秒再截才有。默认参数正好是这个组合，所以启动之后的第一帧要当心：稍后重试，或者先确认画面。
- **`print_window` 不向目标窗口发 `WM_PRINT`。** 这台机器上它带不带 `fullContent` 取的都是合成结果
  （窗口过程里收到的 `WM_PRINT`、`WM_PRINTCLIENT` 都是 0 次）。
- **`fullContent`**（`PW_RENDERFULLCONTENT`）的作用是在硬件加速的窗口（DirectX 等）上取到画面。对普通的
  GDI 窗口，带不带它的结果逐字节相同。它对具体的目标程序是否有效必须实测。

## 错误码

输出指针为空一律返回系统的 `E_POINTER`，`SaveAsBmp` 的路径为空返回 `E_INVALIDARG`。具体原因通过
`IErrorInfo` 给出（Python 的 `com_error`、C# 的 `COMException` 都能读到）。组件自己的错误码：

| 错误码 | 值 | 含义 |
| --- | --- | --- |
| `CAPTURE_E_UNSUPPORTED_BACKEND` | 0x80040300 | 不认识的后端名 |
| `CAPTURE_E_UNSUPPORTED_AREA` | 0x80040301 | 不认识的区域名，或者这个后端截不了这个区域 |
| `CAPTURE_E_WINDOW_LOST` | 0x80040302 | 句柄已经不是窗口，或者已经属于别的进程（或进程已重启） |
| `CAPTURE_E_NOT_CAPTURABLE` | 0x80040303 | 窗口当前截不了：隐藏、最小化，或者区域没有完整落在桌面范围内。说明里写了原因和出路 |
| `CAPTURE_E_FAILED` | 0x80040304 | 系统调用失败（`BitBlt`、`PrintWindow`、写文件） |
| `CAPTURE_E_INVALID_IMAGE` | 0x80040305 | 得到的图像尺寸不合法 |

## 坐标与 DPI

组件在创建对象时把宿主进程声明为 Per-Monitor V2 DPI 感知（宿主自己声明过则不动）。`DesktopRect`、窗口信息
和帧的位置都是虚拟桌面坐标系里的物理像素。`window_dc` 的图像尺寸例外：它按目标窗口自己的 DPI 上下文计量
（Pillow 也是这样）。缩放不是 100% 时的表现没有验证。

## 线程和生存期

- 线程模型是 Both：对象可以建在 STA 或 MTA 里。建在 STA 线程上时，其他线程经代理调用它需要 STA 线程泵消息。
  组件内部不起线程，`Capture` 是同步调用。
- 宿主应当在 `CoUninitialize` 之前放掉全部对象引用。没有做到的话也不会出问题，但要付出一点代价：
  本 DLL 加载后给自己留了一个模块引用，直到进程结束都不会被卸载。原因是实测（Windows 11 build 26300）
  宿主做完最后一次 `CoUninitialize` 之后，如果 COM 存活期间建出来的线程这时才退出，COM 会直接卸载进程内
  服务器 DLL，不再询问 `DllCanUnloadNow`；对象这时如果还在析构，剩下的代码就执行在已经解除映射的内存里
  （见 `comlib.h` 的 `pinModule`）。
- `DllCanUnloadNow` 回答“可以卸载”之前会先放掉缓存的类型信息。`DllMain` 里不做任何 COM 调用。

## 已验证和未验证

在本机（Windows 11 build 26300，单显示器 1920×1080，100% 缩放）验证过：

- C++ 编译和链接零警告（`/W4 /WX`）；同样的源码连续构建两次，DLL、清单和测试程序逐字节一致。
- C++ 测试全部通过：283 项；加 `--register` 302 项。
- Python 冒烟：免注册激活 63 项、按用户登记后经注册表激活 62 项，进程正常退出，注销后注册表里没有残留。
- 和原 Python 实现逐项对比（一次性的核对脚本，没有提交）：133 项全部一致。
  - 23 组截图逐字节相同：三种后端 × 两种区域 × 带不带 `fullContent`，窗口分别在屏幕上、屏幕外、带标题栏、
    从没显示过、显示后又隐藏。`window_dc` 对应 Pillow 的窗口截图，`screen_region` 对应 Pillow 的屏幕截图。
  - 窗口列表（内容和顺序）、按标题筛选、进程列表（内容和顺序）、进程名和创建时间、`DesktopRect` 相同。
  - 失败的场景一一对应：未知后端、未知区域、不支持的组合、句柄失效、PID 不符、隐藏和越界的窗口。

没有验证：

- 真实目标程序上的截图：`UEMMO.exe` 的 `print_window` 画面是否完整，`fullContent` 对它有没有用。
- 显示器缩放不是 100%、多显示器的环境（包括 `window_dc` 在缩放过的高 DPI 窗口上的图像尺寸）。
- 目标以更高权限（管理员）运行时的截图。

改动 `src/errors.h` 的错误码编号时，同步上面“错误码”一节。
