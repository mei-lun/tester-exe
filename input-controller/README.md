# 输入控制组件（input-controller）

产生鼠标和键盘输入的 Python 组件。Python 把结构化命令交给一个 C++ 桥接进程（`HIDDriverBridge.exe`），
由桥接进程里可替换的“输入后端”落到系统上。本组件没有界面，只负责校验和执行，不做任何视觉决策。

| 后端 | 怎么产生输入 | 需要什么 |
| --- | --- | --- |
| `sendinput`（默认） | Windows 自带的 `SendInput`，不经过 PyAutoGUI | 什么都不用装 |
| `hiddriver` | [HIDDriver](https://github.com/dengqizhou30/HIDDriver) 创建的 Windows 虚拟 HID 设备，内核驱动把键鼠报告提交给 HID 输入栈 | 测试签名的内核驱动，见 [docs/driver-deployment.md](docs/driver-deployment.md) |

两个后端的协议、安全状态机和 Python 接口完全相同，区别只在系统看到的是“带注入标记的软件输入”还是“一套虚拟 HID 设备”。

设计文档是仓库里的 `docs/superpowers/specs/2026-12-06-hiddriver-python-integration-implementation.md`
（HIDDriver 虚拟 HID 自动控制组件：详细技术实现方案）。SendInput 后端沿用这份文档的协议和安全设计，
是为了不装驱动、不开测试签名而加的默认实现。

## 当前状态

**已验证：默认的 SendInput 后端（2026-12-12，不需要驱动）**

- 真实输入在这台机器上发出过并核对过：绝对移动到 9 个已知坐标偏差 0 像素；端到端验收 6 项全部通过
  （绝对移动、单击只产生一次按下、文本输入、按键与组合键、长按到期自动释放、结束没有遗留的按下状态）。
- 协议、命令白名单、参数校验、默认 DISARMED、显式 arm、唯一动作队列、超时、迟到响应、桥接崩溃、
  安全停止和释放路径，全部有自动化测试：C++ 713 项检查，Python 108 个测试。这些测试都不发送真实输入。
- 扫描码表用系统自带的美式键盘布局逐键核对过。

**已知限制**

- 注入的输入带标记：低级钩子里是 `LLMHF_INJECTED`，Raw Input 里的设备句柄为空。目标程序如果丢弃注入输入，这个后端就无效。
- 输入进入当前的前台窗口。前台窗口的权限高于 bridge 时，`SendInput` 被系统拒绝（UIPI），
  动作报 `FAILED`、控制器解除 arm；游戏以管理员运行时，bridge 也要以管理员运行。
- 中文输入法处于中文模式时会截走字母键，和手敲键盘时一样；目标窗口需要处在英文模式。
- `move_to` 和带坐标的 `click` 默认禁用，把 `coordinate.mode` 设为 `desktop` 才开放。
- 多显示器、非 100% 缩放、远程桌面没有实测过。

**可选的 HIDDriver 后端（需要驱动，真实输入未验证）**

- 真实的鼠标移动、点击和键盘输入没有通过这个后端发出过。安装 HIDDriver 需要管理员权限、测试签名模式和一次重启，
  并且要先用 WDK 构建 `hidriver.sys`；这些都是系统级改动，必须在隔离的测试机上做。
- 带驱动时的报告序列只被假后端验证过（恰好一次按下、一次释放，组合键逆序释放）。
- 没有驱动时行为正确：握手报告 `driver_connected=false`，`arm()` 被拒绝，任何输入都不会发出。

逐项状态见 [docs/validation-record.md](docs/validation-record.md)，驱动相关步骤见 [docs/driver-deployment.md](docs/driver-deployment.md)。

## 目录

```text
input-controller/
├── bridge/                  C++ 桥接进程 HIDDriverBridge
│   ├── src/                 协议、状态机、两个输入后端（sendinput_backend.cpp、hiddriver_backend.cpp）、主程序
│   ├── tests/               C++ 单元测试（假后端，以及两个真实后端不发送输入的路径）
│   ├── third_party/         上游源码，逐字节固定，附校验清单（只有 hiddriver 后端用）
│   └── build.cmd            构建
├── src/input_controller/    Python 包
├── tests/                   Python 测试，含一个实现同一协议的假 bridge
├── tools/                   一键验收、真实输入验收、驱动预检、第三方校验
└── docs/                    验证记录、驱动部署与回滚
```

## 构建与测试

需要 Windows、带 C++ 工具链的 Visual Studio（或 Build Tools）和 Windows SDK；Python 3.11 或更高。

```bat
cd input-controller
python -m venv .venv && .venv\Scripts\python -m pip install pytest
.venv\Scripts\python tools\run_all_checks.py
```

`run_all_checks.py` 依次做四件事：校验第三方源码 → 构建并运行 C++ 单元测试 → 运行 Python 测试 →
输出 HIDDriver 驱动门禁预检。前三步任何一步失败都会以非零码退出；最后一步只报告现状，而且只针对可选的
`hiddriver` 后端——在没装驱动的机器上报“阻断”是预期的，不影响默认后端。
构建产物在 `bin\HIDDriverBridge.exe`，同一段源码每次构建出的 exe 哈希相同。

上面这些检查都不发送真实输入。真实输入的验收另跑一个脚本，它会**移动鼠标、点击和打字**，只能在没人使用桌面的会话里运行：

```bat
.venv\Scripts\python tools\acceptance_driver.py                    # 默认后端，不需要驱动
.venv\Scripts\python tools\acceptance_driver.py --backend hiddriver  # 只在装好驱动的测试机上
```

它自己创建一个小窗口作为输入目标，6 项全部通过时退出码为 0。

要确认你自己的目标程序接受注入的输入，用手动试探脚本。它对指定的屏幕坐标发一次移动、点击、文字或按键，
先倒计时，留出把目标窗口切到前台的时间：

```bat
.venv\Scripts\python.exe tools\poke.py --click 960 540 --text hello     :: 5 秒内把目标窗口切到前台
.venv\Scripts\python.exe tools\poke.py --key enter
.venv\Scripts\python.exe tools\poke.py --key s --modifier ctrl
.venv\Scripts\python.exe tools\poke.py --move 960 540                   :: 只移动光标
.venv\Scripts\python.exe tools\poke.py --click 960 540 --dry-run        :: 只打印要做的操作
```

坐标是物理像素，点到哪里由你负责，先挑一个点了也没关系的位置。倒计时期间按 Ctrl+C 取消，不会发出任何输入。
每个动作完成时打印 `[完成]`；被拒绝时打印 `[未完成]` 并以退出码 1 结束，常见原因是目标窗口以管理员运行，
这时脚本也要用管理员身份运行。目标程序的输入框如果走中文输入法，要先切到英文模式。

## 使用

```python
from input_controller import InputController, SyncInputController, exceptions

controller = InputController()      # 默认使用组件目录下的 bin/HIDDriverBridge.exe 和 SendInput 后端
controller.start()                  # 启动 bridge 并握手；之后是 DISARMED，不会发出任何输入
try:
    controller.arm()                # 必须显式启用；HIDDriver 后端在驱动不可用时抛 DriverUnavailable
    sync = SyncInputController(controller)
    sync.click("left")              # 在当前位置单击一次：按下、短延迟、释放
    sync.key_tap("enter")
    sync.key_tap("s", ["ctrl"])     # 修饰键先按后放
    sync.type_text("hello")         # 可打印 ASCII、\n、\t；US 键盘布局
    future = controller.click()     # 异步写法：返回 Future[ActionResult]
    result = future.result(timeout=5)
    print(result.status, result.error_code, result.duration)
finally:
    controller.close()              # release_all → shutdown → 等待 bridge 退出
```

要用 HIDDriver 后端时显式传给桥接进程（控制器会在后面接上自己的参数）：

```python
from pathlib import Path

bridge_exe = Path("bin/HIDDriverBridge.exe").resolve()
controller = InputController(executable=[str(bridge_exe), "--backend", "hiddriver"])
```

识别/策略层使用中间动作对象，组件只负责校验和执行：

```python
from input_controller import InputAction
from input_controller.coordinates import CaptureMapping

mapping = CaptureMapping.calibrate(image_size, known_points)      # 用已知点标定，残差超限会报错
x, y = mapping.bbox_center_to_desktop(detection_bbox)
controller.submit(InputAction("action-00017", "click", "login_button", x, y,
                              deadline_monotonic=time.monotonic() + 0.5))
```

### 行为约定

- **默认 DISARMED。** `start()` 之后不会发出输入，调用方必须 `arm()`；`disarm()` 立即拒绝后续动作并释放全部按键。
- **唯一队列。** 所有动作串行执行，队列有界且满了就拒绝（`QueueFull`），不阻塞调用方，也不静默丢弃。
- **不重发。** `click`、`type_text` 这类非幂等动作的响应丢失后，结果标记为 `UNKNOWN`，控制器进入 `FAULTED`，
  需要 `close()` 之后重新 `start()`。组件不会自己重试。
- **长按有上限。** `key_down`、`button_down` 到达 `max_key_hold_ms` 后由 bridge 的看门狗自动释放。
- **安全停止。** `stop_and_release()` 取消尚未开始的动作并发送 `disarm` 和 `release_all`。
  正在执行的动作会先跑完（最长是它自己的超时时间），之后才能重新 `arm()`。
- **状态未知就明说。** 释放得不到 bridge 确认时抛 `DriverStateUnknown`，调用方必须把设备状态当作未知处理。
- **只释放自己按下的。** SendInput 后端只对它按下过的键和按钮发释放事件，不会连带放掉使用者手里正按着的键。

### 结果分类

| bridge 的返回                                   | `ActionResult.status` | 控制器之后的状态                               |
| ----------------------------------------------- | --------------------- | ---------------------------------------------- |
| `INVALID_ARGUMENT`、`UNSUPPORTED_CHARACTER` 等  | `REJECTED`            | 保持 `ARMED`，继续处理下一个动作               |
| `DRIVER_ERROR`、`DRIVER_UNAVAILABLE`、`ABORTED` | `FAILED`              | `DISARMED`；`status.release_confirmed` 如实反映 |
| 响应超时、bridge 崩溃、输出不合协议             | `UNKNOWN`             | `FAULTED`，需要 `close()`                      |

`SendInput` 被系统拒绝时走第二行：结果是 `FAILED`，错误码 `DRIVER_ERROR`，消息以 `driver operation failed: SendInput inserted` 开头。

`result.raise_for_status()` 把非 `COMPLETED` 的结果转成对应异常（`ActionRejected`、`ActionFailed`、
`ActionOutcomeUnknown`、`ActionTimeout`、`DriverUnavailable`）。

## 能力与限制

| 能力       | SendInput 后端（默认）                                                                | HIDDriver 后端 |
| ---------- | ------------------------------------------------------------------------------------- | -------------- |
| 相对移动   | 可用。单位是像素，和物理鼠标一样受指针速度和加速设置影响                               | 每份报告 -127..127，单位是 HID 计数 |
| 绝对移动   | 一次到位并核对光标位置，到不了目标时报错                                              | 基于 `GetCursorPos` 反馈的闭环逼近，误差 3 像素内停止，没有超时；bridge 加了截止时间兜底 |
| 单击、长按 | 可用。左、中、右三个键                                                                | 同左 |
| 滚轮       | 不可用。两个后端都还没有提供滚轮，`scroll()` 抛 `UnsupportedOperation`                | 上游鼠标报告没有滚轮字段 |
| 按键       | 可用。6 键无冲加 8 个修饰键，支持组合键和长按；键名见 `keys.py`                        | 同左 |
| 文本输入   | 可打印 ASCII 加 `\n`、`\t`，按 US 键盘布局；其他字符整段拒绝，不做剪贴板注入          | 同左 |
| 后台窗口   | 不保证。输入进入的是 Windows 当前的输入目标                                            | 同左 |
| 多显示器   | 未验证。`coordinate.mode` 保持 `unverified` 时绝对坐标不可用                            | 未验证 |

两个后端的 `move_to` 都要求 `coordinate.mode` 为 `desktop`。这是默认关闭的开关：先在自己的分辨率、缩放和显示器排列下
用已知点确认 `move_to` 落点准确，再打开它。

## 配置

`InputController(ControllerConfig(...))` 或从文件加载（参考 [`config.example.json`](config.example.json)）：

```python
from input_controller import load_config
config = load_config("config.json")       # 相对路径的 bridge.executable 相对于这个文件所在目录
controller = InputController(config)
```

配置是严格校验的：未知配置项、越界取值都会抛 `ConfigError`，不会悄悄退回默认值。
`input.start_armed` 只允许写 `false`。`save_config` 是原子写入。选择后端不走配置文件，见上面“使用”里的写法。

## 许可证

上游 HIDDriver 为 Apache-2.0，nlohmann/json 为 MIT，两者随源码保留在 `bridge/third_party/`，
来源和固定版本见 `bridge/third_party/README.md`。
