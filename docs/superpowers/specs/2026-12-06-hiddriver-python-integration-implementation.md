# HIDDriver 虚拟 HID 自动控制组件：详细技术实现方案

- **状态：** 待审核的实现方案
- **版本：** 0.1
- **日期：** 2026-12-06
- **目标平台：** Windows；先做本机原型
- **基础项目：** [dengqizhou30/HIDDriver](https://github.com/dengqizhou30/HIDDriver)
- **运行拓扑假设：** Python 程序和被操作的桌面运行在同一台 Windows 电脑

## 1. 方案摘要

第一阶段复用 HIDDriver 创建的 Windows 虚拟键盘/鼠标设备，并将其封装为本项目内部可调用的 Python 自动控制组件。Python 负责动作 API、串行队列、参数校验、超时和日志；一个独立的 C++ 桥接进程调用 HIDDriverLib；内核驱动向 Windows HID 输入栈提交键鼠报告。这是本项目中的后台组件，不创建或管理图形界面。

```text
项目中的 Python 自动化模块
  ├─ InputController 组件 API
  ├─ 串行化动作队列、超时和日志
  └─ 子进程 stdin/stdout：本机 JSON Lines 协议
                         │
                         ▼
                 HIDDriverBridge.exe（C++）
                         │
                         ▼
                   HIDDriverLib
                         │
                         ▼
                HIDDriver 虚拟 HID 驱动
                         │
                         ▼
              Windows 输入栈处理键鼠报告
```

HIDDriver 是**软件创建的虚拟 HID 设备**，不是外接 USB 键鼠硬件。它满足“避开 PyAutoGUI/SendInput 用户态桌面模拟、经 HID 驱动路径产生系统输入”的原型目标；如果“必须由独立 USB 控制板发出物理 HID 报告”仍是硬性要求，本方案不满足。

仓库提供驱动、C++ 用户态库和测试程序，没有现成 Python API。本文推荐用独立 C++ 子进程作为桥，避免 Python 进程直接加载并承担原生库崩溃风险。具体 C++ 方法、鼠标坐标语义、驱动安装条件和当前 Windows 兼容性，必须在实现第一阶段从仓库源码及测试机验证，本文不臆造未核实的函数签名或兼容性保证。

## 2. 目标与非目标

### 2.1 目标

- 在 Windows 桌面上通过 HIDDriver 虚拟设备产生鼠标移动、按钮、滚轮和键盘输入。
- 让 Python 使用清晰的高层接口，例如 `move_to`、`click`、`press_key`、`type_text`。
- 与屏幕识别模块分离：识别器输出目标及坐标，输入控制器负责坐标映射与执行。
- 操作串行执行，命令有请求 ID、确认响应、超时和错误记录。
- 组件启动后默认 DISARMED，由调用方通过 API 显式调用 `arm()`；提供程序化停止、释放所有键/按钮和故障保护。
- 先在隔离测试 Windows 环境完成兼容性验证，再决定是否继续。

### 2.2 非目标

- 不使用 Arduino、Microcontroller 或独立 USB HID 硬件。
- 不保证向后台、被遮挡、锁屏、安全桌面或更高权限进程发送输入。
- 不绕过目标软件自身的权限、访问控制或输入策略。
- 不在首版实现复杂动作录制器、视觉规划、OCR、跨平台驱动或多设备并发。
- 不承诺在当前 Windows 版本、HVCI/内存完整性配置或未测试环境中可安装。

## 3. 关键技术判断与项目现状

HIDDriver 仓库包含驱动、`HIDDriverLib` 和 `HIDDriverLibTest`。测试程序演示了初始化键盘/鼠标对象并发出操作；头文件展示了 C++ 接口。仓库没有可直接从 Python `import` 的模块，因此 Python 接入必须新增桥接层。

项目 README 写明驱动使用测试证书，并将运行要求描述为 Windows 10 测试模式；README 推荐 Visual Studio 2019。仓库标记 Apache-2.0。以上信息只证明项目文档所描述的目标，不代表它已验证当前机器的 Windows 版本、WDK、HVCI 或 Secure Boot 配置。

实现前应固定仓库 commit SHA，而不是直接追踪会变化的 `main` 分支。检查并记录：
- 驱动、C++ 库和测试程序的构建配置及 x86/x64 架构。
- 驱动 INF、硬件/软件 ID、HID report descriptor 及安装/卸载脚本。
- C++ 公共头文件、对象生命周期、错误码和测试程序实际调用。
- 鼠标函数参数是相对位移、绝对屏幕坐标还是其他映射；屏幕范围、多屏和 DPI 如何处理。
- 键盘字符编码、虚拟键/扫描码语义、组合键、按下/释放状态和 rollover 限制。
- 测试签名要求、Windows 版本、管理员权限、HVCI/内存完整性和重启要求。

### 3.1 方案比较

| 方案 | 优点 | 代价 | 本方案选择 |
|---|---|---|---|
| Python 直接使用 PyAutoGUI/SendInput | 快速、安装容易 | 不满足当前希望走 HID 驱动路径的方向 | 不采用 |
| Python 直接用 ctypes 加载 HIDDriver C++ 库 | 少一个进程 | C++ 类不是稳定 C ABI；ABI、崩溃和依赖问题容易进入 Python 主进程 | 不作为首选 |
| Python 启动 C++ 桥接子进程 | 进程边界清楚；可用标准输入输出通讯；桥接崩溃可隔离 | 需要维护一个小型 C++ executable | **首选** |
| 另写 Windows 服务或命名管道服务 | 后续可跨多个客户端复用 | 服务权限、安装、管道 ACL 和生命周期增加复杂度 | 原型阶段不做 |

## 4. 部署与构建前提

### 4.1 开发环境

- Windows 专用开发机或专用虚拟机；首轮优先使用可快照/可恢复的 Windows 测试环境。
- 按上游 README 安装所需 Visual Studio 工具链；项目文档推荐 Visual Studio 2019。
- 安装与目标 Windows SDK/WDK 匹配的驱动开发组件。README 未明确的版本须通过实际构建确认。
- 构建 C++ library/test/bridge 与驱动时保持同一目标架构，建议 x64。
- Python 端使用 Python 3.11+；桥接通过进程管道传输，不需要 pyserial。Python 侧只需标准库 `subprocess`、`json`、`queue`、`threading`、`time` 和 `logging`。
- 将上游仓库 SHA、工具链版本、Windows build、驱动 hash、配置和安装/卸载结果记录到测试报告。

不要把驱动二进制来源、签名状态或安装脚本藏在普通应用安装器里；虚拟驱动必须作为独立、明确的部署前置条件。

### 4.2 驱动安装环境门槛

驱动安装和启动模式更改均是管理员级系统配置。上游 README 描述测试签名模式及测试证书安装流程。原型仅在专用测试系统进行，并在操作前记录系统当前启动设置、BitLocker/恢复密钥状态及回滚方式；不要直接把 README 中的启动配置命令当作普通软件安装步骤在主力系统执行。

开始任何驱动安装前，先完成兼容性门禁：
1. 确认实际 Windows 版本和 build 是否在该项目验证范围内。
2. 确认系统是否开启 Secure Boot、内存完整性/HVCI 或组织设备策略。
3. 确认测试模式是否可用以及是否需要重启。
4. 若不能接受修改启动策略、重启或测试签名，停止 HIDDriver 路线，转回 Arduino 外接硬件方案或其他已签名解决方案。
5. 驱动安装后验证设备是否出现、C++ 测试程序能否通信；卸载后恢复原系统配置并重启验证。

## 5. 进程和模块边界

### 5.1 Python 控制组件

职责：
- 对外提供稳定的输入动作 API。
- 验证动作、字符、按键名、坐标、超时和动作范围。
- 一次只向桥接进程发送一个动作，使用单调递增 request ID。
- 将 bridge 响应映射为 Python 异常或结构化结果。
- 处理连接、启动、关闭、用户停止和桥接崩溃。
- 暴露可供项目其他模块调用的同步/异步动作 API；建议异步任务/结果 Future 与唯一动作队列。
- 接收调用方或识别模块的动作意图；组件执行参数、状态和坐标校验，不自行做视觉决策。

Python 层不直接操作驱动对象，不把任意 C++ 指针暴露给业务代码。

### 5.2 C++ 桥接层

职责：
- 启动后初始化 HIDDriverLib 并验证设备可用。
- 从 stdin 逐行读取受限命令，解析后调用上游 C++ API。
- 对每条命令返回一条 JSON 响应。
- 将诊断日志写到 stderr，stdout 只承载协议。
- 在收到 `release_all`、`shutdown`、stdin EOF 或异常路径时尽力释放键盘/鼠标按键并销毁对象。
- 设置输入参数上限、命令长度上限和动作超时。
- 不直接执行任意程序、加载用户指定 DLL 或解释任意原始 HID report。

### 5.3 HIDDriverLib / 驱动层

仅复用上游提供的设备发现、报告构造和报告发送能力。桥接层不重写 HID report descriptor，除非后续审查发现必要且另行评估驱动改动。上游函数的语义与坐标单位必须以固定 commit 的源码和测试验证为准。

### 5.4 调用方与动作编排边界

本组件没有 UI。调用方通过 Python 方法、Future/回调、状态快照和日志接入。组件只负责：
- 单一动作队列，避免并发按键状态冲突。
- 可选调用方 guard，在执行前进行只读条件检查；guard 不执行动作，也不等待人工交互。
- 桥接超时、驱动状态未知或组件未 ARMED 时 fail closed，不执行新输入。
- 通过 `stop_and_release()`、`disarm()` 和线程安全停止事件提供程序化停止；实体急停不属于此软件组件。

## 6. Python—C++ 桥接协议
组件不直接依赖识别模块。识别/策略模块可调用动作 API，但由调用方决定何时提交动作；本组件负责校验和执行，不负责判断画面语义。

### 6.1 Python 组件公共 API

项目其他模块不应直接接触子进程协议。公共 API 使用一个长期存活的 `InputController` 实例：

~~~python
class InputController:
    def start(self) -> None: ...
    def arm(self) -> None: ...
    def disarm(self) -> None: ...
    def move_relative(self, dx: int, dy: int): ...  # Future[ActionResult]
    def click(self, button: str = "left", x: int | None = None,
              y: int | None = None): ...
    def key_tap(self, key: str, modifiers: tuple[str, ...] = ()): ...
    def type_text(self, text: str): ...
    def stop_and_release(self) -> None: ...
    def close(self) -> None: ...
~~~

动作方法进入唯一队列并返回 `concurrent.futures.Future[ActionResult]`。调用方可用 `future.result(timeout=...)` 等待，也可注册 done callback。同步便利方法只能封装 Future，不得绕过动作队列。ActionResult 至少包含 action_id、status（COMPLETED/REJECTED/FAILED/UNKNOWN）、开始/结束单调时间、驱动错误码及可选返回数据。

状态读取 API 返回不可变快照，例如 `ControllerStatus(state, driver_connected, queue_depth, last_error)`；状态订阅使用 callback，不要求组件创建状态窗口。建议异常包括 DriverUnavailable、ControllerDisarmed、QueueFull、ActionTimeout、BridgeProtocolError 和 ActionOutcomeUnknown。

队列默认有界且采用 `reject_new`：满时立即返回 QueueFull，不能阻塞识别线程，也不能静默覆盖动作。stop_and_release() 取消尚未开始的 Future 并尽力执行 release_all；正在执行的同步动作无法安全强制中断，结束或超时后准确返回 COMPLETED/FAILED/UNKNOWN。

### 6.2 通信选型

原型使用 Python `subprocess.Popen` 启动常驻的 `HIDDriverBridge.exe`：
- Python 写 JSON Lines 到子进程 stdin。
- C++ 每收到一行命令，最多产生一行 JSON 响应到 stdout。
- 子进程 stderr 用单独读取线程写入 Python logger，避免缓冲区塞满导致进程死锁。
- stdin EOF 视作 Python 客户端断开，桥接执行释放动作后退出。
- 不开 TCP 端口，不暴露局域网控制入口。

### 6.3 消息格式

请求：

```json
{"id":42,"op":"click","args":{"button":"left"}}
```

成功响应：

```json
{"id":42,"ok":true,"result":{"completed":true}}
```

失败响应：

```json
{"id":42,"ok":false,"error":{"code":"INVALID_ARGUMENT","message":"unsupported button"}}
```

初始化握手：

```json
{"event":"ready","protocol":1,"bridge_version":"0.1","driver_connected":true}
```

协议规则：
- UTF-8；一行一个 JSON 对象，以 LF 结束。
- 每条请求必须有整数 `id`、字符串 `op` 和对象 `args`；所有操作参数统一放在 `args` 中，不采用字段扁平化的第二种形式。
- 单行长度限制，例如 4096 bytes；过长、JSON 错误、未知字段或未知命令返回错误，不执行操作。
- 响应 ID 必须匹配请求 ID；未匹配行不能当作当前命令成功。
- 一条请求最多一个动作，单桥接进程串行处理。
- `click`、`type_text` 等非幂等命令如果响应丢失，Python 不得自动重发；否则可能重复点击或重复输入。将动作结果标记为 `UNKNOWN` 并返回调用方，由项目策略决定后续处理。
- `ping`、`status` 可安全重试；命令序号可帮助诊断，但不能只靠序号假定驱动已执行/未执行。

### 6.4 命令白名单

首版公共动作 API：

| 操作 | 参数 | 语义 |
|---|---|---|
| `status` | 无 | 返回桥接、驱动连接和 armed 状态 |
| `arm` | 调用方发起；可选的策略令牌/运行上下文 | 切换到允许输入状态 |
| `disarm` | 无 | 停止新动作并释放所有按键/按钮 |
| `move_relative` | `dx, dy` | 相对移动；范围/单位由已验证驱动实现决定 |
| `move_to` | `x, y, coordinate_space` | 绝对位置意图；仅在确认上游接口坐标语义后启用 |
| `click` | `button`、可选坐标 | 单击；先移到位置再按下/释放 |
| `button_down/up` | `button` | 按住/释放；设置最长 hold timeout |
| `scroll` | `delta_x, delta_y` | 滚轮；只启用驱动已支持的方向/范围 |
| `key_tap` | `key`、可选 modifiers | 单次按键/组合键，按键名映射到经过验证的库常量 |
| `key_down/up` | `key` | 长按/释放；被 watchdog 管理 |
| `type_text` | `text`、字符策略 | 首版限制 ASCII/可映射字符和最大长度 |
| `release_all` | 无 | 释放所有已记录按键和鼠标键 |
| `shutdown` | 无 | 释放输入、关闭设备对象并退出桥接进程 |

不能接收任意报告字节、任意设备路径或任意 C++ 表达式。允许的 key/button 集合必须由 Python 与 bridge 共用版本化表定义。

### 6.5 Python 客户端示例

以下展示管道封装形态；错误读取线程、启动握手和关闭逻辑在生产版需补齐：

```python
import json
import subprocess
import threading


class HidBridgeClient:
    def __init__(self, executable: str):
        self._process = subprocess.Popen(
            [executable, "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._lock = threading.Lock()
        self._next_id = 1

    def call(self, op: str, **args):
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            request = {"id": request_id, "op": op, "args": args}
            self._process.stdin.write(
                json.dumps(request, ensure_ascii=False) + "\n"
            )
            self._process.stdin.flush()

            line = self._process.stdout.readline()
            if not line:
                raise ConnectionError("HID bridge exited without response")

            response = json.loads(line)
            if response.get("id") != request_id:
                raise RuntimeError("HID bridge response ID mismatch")
            if not response.get("ok"):
                error = response.get("error", {})
                raise RuntimeError(
                    f"{error.get('code')}: {error.get('message')}"
                )
            return response.get("result")
```

Python 客户端还需要为每次读取设置超时。标准 `readline()` 对匿名 pipe 默认可能永久等待；可用专门 stdout 读取线程 + 有界响应队列实现 deadline，或在 bridge 协议层增加明确超时与进程退出检测。命令调用锁只保护一个同步请求；上层动作仍应进入唯一的 ActionQueue。

## 7. 安全状态机与故障处理

### 7.1 状态机

```text
STOPPED
  └─ start bridge ─> CONNECTING
                       ├─ driver ready ─> DISARMED
                       └─ error/timeout ─> FAULTED

DISARMED ── caller invokes arm() ─> ARMED
ARMED ── stop/disconnect/timeout/error ─> DISARMED
任何状态 ── shutdown ─> STOPPED
```

- 程序启动后默认 `DISARMED`；驱动连接成功不自动启用输入。
- `arm()` 由项目调用方在其策略检查通过后显式调用；本组件不弹窗、不等待人工 UI 确认。
- `disarm` 立即拒绝后续动作并调用 `release_all`。
- 任意协议错误、驱动错误、桥接失联或无法确认命令结果时进入 `FAULTED/DISARMED`，不继续执行动作。

### 7.2 卡键保护

- 点击由桥接封装成完整的按下—短延迟—释放序列，不由 Python 分开维护状态。
- 长按只作为显式能力；记录当前按住的键和按钮集合。
- 每个长按都设最大持续时间；到期自动释放。
- 处理异常、shutdown、stdin EOF、进程退出和驱动断开时调用释放全部状态。
- 驱动失联时上层把设备状态标记为未知；是否能由系统自动清除 HID 按下状态必须在测试机验证，不能承诺仅靠 Python 释放有效。

### 7.3 程序化急停

组件至少提供 `disarm()`（拒绝新动作并尝试释放全部状态）、`stop_and_release()`（取消尚未开始的队列动作、释放状态）和 `close()`（释放并退出 bridge）。这些 API 可由项目的取消令牌、进程关闭处理或上层 watchdog 调用。可选的全局快捷急停属于上层能力，不由本组件默认注册。HIDDriver 是软件驱动，没有独立硬件急停；若要求不依赖主机程序调度的物理急停，应重新评估硬件路线。

退出顺序：停止接收新动作 → 标记队列停止并取消尚未执行动作 → 请求 `release_all` → 请求 bridge `shutdown` → 等待子进程退出；若超时或驱动失联，返回明确的状态未知错误，不显示 UI 弹窗。

### 7.4 速率和参数边界

- 所有输入操作通过一个动作队列串行执行。
- 每条 move、scroll、text 命令限制最大参数和最大文本长度；阈值从库实现和目标应用测试确认。
- 对连续点击、长按和重复按键设置最小动作间隔/最大持续时间。
- Python 和 C++ bridge 都校验输入；不能只信任调用方校验。
- 日志记录动作 ID、类型、起止时间、成功/失败、目标坐标、驱动状态；默认不完整记录用户输入的文本内容。

## 8. 鼠标动作和坐标方案

### 8.1 坐标语义先行验证

仓库测试程序中的鼠标调用不足以直接确定所有坐标参数的含义。实施第一阶段必须读取固定 commit 的鼠标头文件和实现，再用测试程序实测：
- `moveCursor` 是绝对屏幕坐标、归一化坐标还是起点/终点移动参数。
- 原点位置、桌面宽高、虚拟桌面、多屏负坐标、DPI 缩放和边界行为。
- 是否能设置曲线路径/移动速度，以及返回值是否代表完成。
- 移动和点击操作是否原子，坐标按客户区还是整个桌面解释。

Bridge API 对 Python 应统一暴露 desktop coordinate 语义；底层转换封装在 bridge adapter 中。上游坐标语义不明确时，首版只开放已验证的相对移动，不提供猜测的 `move_to`。

### 8.2 与窗口截图坐标衔接

识别模块输出相对捕获图像的 bbox；点击中心点前需要转换到 Windows 桌面坐标：
1. 截图帧元数据记录所捕获 HWND、窗口矩形、客户区原点、捕获尺寸及 DPI 状态。
2. 取目标 bbox 中心点。
3. 根据捕获区域映射到桌面坐标：`screen_x = capture_origin_x + round(local_x * scale_x)`，`screen_y = capture_origin_y + round(local_y * scale_y)`。
4. 在 Per-Monitor DPI-aware 坐标上下文中检查转换结果和目标窗口边界。
5. 调用桥接层的 `move_to` 再 click；若只支持相对移动，则需要经验证的屏幕坐标映射和光标位置反馈闭环。

对窗口截图后端，截图像素尺寸不一定与 GetWindowRect 的逻辑坐标差值一比一。必须通过集成测试中的已知点标定，不能只做 offset 加法。目标窗口移动/缩放后，应由截图模块刷新窗口矩形和坐标转换参数。

### 8.3 多显示器

- 识别目标统一使用 Windows virtual desktop 桌面坐标；多显示器可能出现负坐标。
- 明确验证 HIDDriver 是否支持虚拟桌面全部范围。若只支持主显示器，初版明确限制在主显示器，不静默裁剪到错误位置。
- 测试分辨率变更、显示器排列变更、缩放比例改变和远程桌面连接/断开；这些变化使已校准坐标失效。

## 9. 键盘、文本和组合键

- Bridge API 使用规范化键名（例如 `ENTER`、`ESC`、`TAB`、`A`、`CTRL`），在 C++ adapter 中映射到 HIDDriverLib 接受的枚举/扫描码。
- 键盘对象报告格式和 rollover 能力以仓库 report definition 为准；测试程序需覆盖普通键、修饰键、组合键、长按和释放。
- 默认把 tap 实现为 press 然后 release；组合键先按 modifier、再按主键，释放时逆序释放，错误路径仍调用 release_all。
- 文本输入明确字符策略。库的键盘报告不一定直接支持 Unicode 字符；首版定义 ASCII 范围和映射规则，非支持字符返回 `UNSUPPORTED_CHARACTER`，不做隐式剪贴板注入。
- 若需要中文/Unicode，先确认是通过目标应用的 IME 组合序列输入，还是允许另行使用剪贴板粘贴；剪贴板粘贴不是键盘 HID 字符输入，必须作为不同能力明确设计。
- 不能将任意用户字符串直接传给上游 `type` 函数而不校验长度、控制字符与字符映射。

## 10. 截图识别和输入执行之间的接口

识别模块不直接操作 HIDDriver。定义中间动作对象：

```python
from dataclasses import dataclass


@dataclass(frozen=True)
class InputAction:
    action_id: str
    kind: str                 # click / key_tap / type_text / move_to
    target_category: str | None
    screen_x: int | None
    screen_y: int | None
    key: str | None
    text: str | None
    deadline_monotonic: float | None = None
```

动作编排顺序：
1. 接收本帧识别结果，确认类别、分数、bbox 和帧时间有效。
2. 把捕获帧坐标转换成 desktop 坐标，验证仍位于目标区域。
3. 调用方可在自己的策略层检查后，将 InputAction 提交给唯一动作队列。
4. ActionQueue 检查控制器状态为 ARMED、动作未过期、参数有效及可选 guard 通过，再调用 bridge。
5. 收到匹配 request ID 的 ACK 后记录完成；超时后状态标记为未知，不自动重放 click/type。
6. 通过 Future/回调/结果队列把结构化执行结果返回调用方；下一动作串行等待前一个动作收尾。

这是为了保持截图识别、项目策略和系统输入的职责分离。该输入组件不依赖截图识别模块；项目可以单独调用它，也可以由识别/策略模块调用它。组件本身不包含 UI 或人工确认流程。

## 11. 配置和日志

建议配置：

```json
{
  "bridge": {
    "executable": "bin/HIDDriverBridge.exe",
    "startup_timeout_ms": 5000,
    "command_timeout_ms": 1500
  },
  "input": {
    "start_armed": false,
    "queue_capacity": 64,
    "queue_policy": "reject_new",
    "max_mouse_delta": 5000,
    "max_text_length": 128,
    "max_key_hold_ms": 3000,
    "min_action_interval_ms": 80
  },
  "coordinate": {
    "mode": "unverified",
    "display": "primary",
    "dpi_aware": true
  },
  "logging": {
    "record_text_payload": false
  }
}
```

示例数值为安全起点，不是最终性能指标；根据桥接调用耗时、驱动限制和目标软件逐项验证。`start_armed` 默认为 false，调用方须通过 `arm()` 激活组件。队列达到容量时默认拒绝新动作并返回 `QueueFull`，不得静默丢弃或无限增长。未验证坐标模式下 `move_to` 应禁用，不可悄悄按默认分辨率推断。

日志只记录必要的动作元数据：
- action_id/request_id、操作类型和目标窗口。
- 请求/响应时间、桥接状态、驱动错误码。
- 参数经过限幅后的范围；默认不存入完整文本和敏感内容。
- 驱动安装/卸载与版本信息记录在独立诊断日志中，不记录不必要的系统信息。

配置原子写入，路径固定在程序配置目录；bridge executable 路径只允许来自受信任安装目录，不允许用户通过动作协议指定可执行文件。

## 12. 版本、依赖和许可证

- 固定 HIDDriver 仓库 commit SHA 和构建产物 hash，记录上游修改 patch。
- Python 侧只新增本机控制客户端；桥接通过 subprocess/stdin/stdout，首版不依赖 pyserial、PyAutoGUI、pynput 或 ctypes。
- C++ bridge 可使用标准库解析简单消息，或固定一个已审计的 JSON header-only 解析库；明确其版本/许可证。
- 仓库标记 Apache-2.0。复用、修改或分发上游源码/二进制前，保留许可证、版权和 NOTICE（如有），并检查依赖各自许可。
- 驱动签名证书、私钥不得提交到仓库、配置或日志；不要把开发测试证书当作正式发布签名。

## 13. 分阶段实现计划

### 阶段 0：源码与环境可行性门禁
- 固定仓库 commit。
- 检查 README、INF、report descriptor、构建配置和 C++ API。
- 确认目标 Windows build、测试签名需求、管理员权限、Secure Boot/HVCI 状态及可回滚环境。
- 在不安装驱动的情况下先编译 C++ 测试程序和 bridge。
- 形成一页验证记录：构建通过/失败原因、工具链、系统版本和风险。

### 阶段 1：驱动和上游 C++ 测试
- 在隔离 Windows 测试系统按上游步骤安装驱动。
- 确认虚拟设备枚举与状态。
- 运行上游 C++ 测试程序，逐项验证鼠标移动/点击、键盘 tap 和 release。
- 记录坐标行为、焦点、DPI、多屏及错误返回。
- 测试完成后验证卸载和启动设置恢复流程。

### 阶段 2：C++ bridge
- 实现 stdio JSONL 握手、status、ping、arm、disarm、release_all、shutdown。
- 包装最小鼠标/键盘动作，严格参数校验。
- 令 stderr 仅输出诊断，stdout 仅输出协议。
- 实现 EOF 和异常时释放状态。
- 以 C++ 单元测试覆盖 JSON 格式、输入边界、未知 op 和请求 ID。

### 阶段 3：Python 控制组件与动作队列
- Python 启动 bridge 子进程并处理 READY 握手。
- 实现串行请求/响应、超时、桥接退出、日志读取线程和停止流程。
- 暴露无 UI 的 InputController API、结构化结果对象和状态机。
- 完成显式 arm/disarm、安全停止和 release_all。
- 建立模拟 bridge 测试，以不安装驱动的方式验证 Python 客户端。

### 阶段 4：坐标和识别模块适配
- 确定上游鼠标接口坐标语义。
- 建立捕获坐标到桌面坐标映射和 DPI 测试。
- 由项目调用方在策略检查通过后提交动作；以测试桩验证坐标映射，不依赖 UI 预览流程。
- 若 driver 不支持可靠绝对坐标，明确限制使用场景，不以未经验证的相对偏移冒充绝对点击。

### 阶段 5：可靠性与打包评估
- 测试驱动断开、bridge crash、Python crash、设备不可用、动作 ACK 丢失和系统休眠/唤醒。
- 验证在所有故障路径中释放键鼠状态或明确提示状态未知。
- 评估当前 Windows 版本和系统安全策略兼容性。
- 决定原型结束、迁移 Arduino 硬件路线，或再设计签名/分发方案。

## 14. 测试矩阵和验收条件

| 场景 | 预期 |
|---|---|
| Python 启动 bridge，driver 不存在 | 状态为 DRIVER_UNAVAILABLE；不允许 arm |
| Bridge READY 与 PING | 对应 ID 收到 OK，状态信息正确 |
| 默认启动 | DISARMED；任何输入 op 被拒绝 |
| arm 后点击记事本/画图测试窗口 | 只产生一个按下和释放，前台应用收到一次点击 |
| 键盘 tap/组合键 | 目标应用收到正确键；所有 modifier 最后释放 |
| 非法 key/button/超限坐标 | bridge 返回 INVALID_ARGUMENT，不发输入 |
| bridge stdin EOF / Python 退出 | bridge 释放所有状态并退出；如果 driver 不支持确认，组件状态为 UNKNOWN 并向调用方报告 |
| 丢失 click ACK | Python 不自动重发；事件标记结果未知 |
| `stop_and_release()` | 立即暂停队列、发送 disarm 和 release_all |
| DPI/多屏/窗口移动 | 坐标映射通过已知点测试；未支持的显示布局明确禁用 move_to |
| Windows 更新/安全功能开启 | 记录驱动是否可安装/加载；未验证前不宣称兼容 |

正式验收：
1. 固定版本的驱动、库和 bridge 可在声明的隔离测试系统构建。
2. 上游测试程序通过后，Python 经 bridge 完成单击与按键，不调用 PyAutoGUI/SendInput。
3. 默认禁用，必须显式启用。
4. 未知命令和超限参数全部拒绝。
5. 断连、异常和退出路径调用释放操作；无法确认时明确显示错误。
6. 坐标 API 仅在坐标语义、DPI 和显示布局通过测试后开放。
7. 驱动部署要求、回滚、许可证和兼容范围完整记录。
8. 如果签名/测试模式要求不能接受，则不满足部署验收，转回外接 USB HID 硬件方案。

## 15. 主要风险和停止条件

- **测试签名/安全启动策略：** 上游 README 描述测试模式。若组织策略或系统安全要求不允许，不尝试绕过，停止此方案。
- **Windows 兼容性未知：** 文档指向 Windows 10；当前 Windows 版本、WDK、HVCI、内存完整性须测试。无法构建或加载时，先记录原因，不直接改安全设置。
- **项目维护状态和 ABI：** 仓库没有 Python API；上游 C++ 接口变更需通过 bridge 隔离，固定 commit。
- **驱动级故障：** 内核代码错误可能导致系统不稳定或蓝屏。先隔离验证，未确认稳定前不常驻运行。
- **绝对坐标语义未知：** 不知道驱动坐标定义前，不可接自动点击识别结果。
- **HID 并非机械外设：** Windows 可看到虚拟 HID 输入源，但不是外接 USB 设备。若用户需要物理 USB 输入，则切换 Arduino/兼容板方案。
- **前台焦点：** 该系统输入通常进入当前 Windows 输入目标，不能据此承诺任意后台窗口控制。
- **恢复能力：** 测试签名配置更改需有系统恢复步骤；若启用/恢复流程无法验证，停止部署。

## 16. 上游参考

以下链接指向用户提供的上游仓库；实施时应以固定 commit 的文件内容为准。

- [HIDDriver 仓库](https://github.com/dengqizhou30/HIDDriver) — 项目结构、README 和版本信息。
- [README](https://github.com/dengqizhou30/HIDDriver/blob/main/README.md) — 上游构建、测试签名和安装说明。
- [HIDDriverLib 鼠标接口](https://github.com/dengqizhou30/HIDDriver/blob/main/HIDDriverLib/mouse.h) — 鼠标公开接口；具体签名和坐标语义需要在选定 commit 中核对。
- [HIDDriverLib 键盘接口](https://github.com/dengqizhou30/HIDDriver/blob/main/HIDDriverLib/keyboard.h) — 键盘公开接口；字符映射需实测。
- [HIDDriverLib 设备接口](https://github.com/dengqizhou30/HIDDriver/blob/main/HIDDriverLib/device.h) — 用户态设备发现/通信接口。
- [上游测试程序](https://github.com/dengqizhou30/HIDDriver/blob/main/HIDDriverLibTest/HIDDriverLibTest.cpp) — 初始化和操作示例。
- [上游许可证](https://github.com/dengqizhou30/HIDDriver/blob/main/LICENSE) — Apache-2.0。
- [Python subprocess](https://docs.python.org/3/library/subprocess.html) — 子进程启动、stdin/stdout/stderr 管道。
- [Python threading](https://docs.python.org/3/library/threading.html) — 线程和同步原语。

