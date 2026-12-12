# 驱动部署与回滚

> 本文只针对可选的 HIDDriver 后端（`HIDDriverBridge.exe --backend hiddriver`）。
> 默认的 SendInput 后端不装驱动、不开测试签名，用不到这里的任何步骤；它的验收直接运行
> `tools\acceptance_driver.py` 即可。

HIDDriver 是一个**测试签名的内核驱动**。安装它需要管理员权限、测试签名模式和一次重启，可能还需要在固件里
关闭 Secure Boot。这些是系统级的安全设置改动，只应在**隔离的、可快照或可恢复的测试机**上进行。
本文的安装和卸载步骤来自上游 README 和源码分析，**尚未在真实机器上执行过**，在目标机上操作时以实际结果为准。

## 1. 门禁：先检查，再决定

```bat
python tools\driver_preflight.py
```

脚本只读，不修改任何设置。退出码 0 表示没有阻断项，1 表示有阻断项，2 表示只有需要先处理的前置条件。
它逐项报告：

| 项目                     | 要求                                                                        |
| ------------------------ | --------------------------------------------------------------------------- |
| Windows 版本             | 上游只声明了 Windows 10；更旧的系统不在支持范围，新系统必须实测               |
| C++ 工具链               | 构建 bridge 需要；缺失即阻断                                                 |
| WDK                      | 构建 `hidriver.sys` 需要；缺失即阻断                                         |
| Secure Boot              | 必须关闭，否则无法启用测试签名模式；开启即阻断                               |
| 内存完整性（HVCI）       | 开启时不会加载测试签名驱动；运行中即阻断                                     |
| 测试签名模式             | 必须开启                                                                    |
| 管理员权限               | 安装和卸载时必须                                                            |
| 用户态库能否打开设备     | 安装成功后，bridge 的握手应报告 `driver_connected=true`                      |

**出现下面任何一种情况就停：** 不能修改启动策略、不能重启、不能关闭 Secure Boot 或内存完整性，或者组织策略不允许
测试签名。这时 HIDDriver 路线不成立，应当转回已签名的方案或外接 USB HID 硬件，不要尝试绕过。

操作之前记录好：当前启动配置（`bcdedit /enum {current}` 的输出）、BitLocker 恢复密钥（改启动配置可能触发
恢复），以及回滚方式（见第 5 节）。

## 2. 构建驱动

驱动源码在 `bridge/third_party/HIDDriver/HIDDriver/`，与上游逐字节一致，本组件没有修改它。
上游工程是 Visual Studio 2019 的驱动模板（`WindowsKernelModeDriver10.0` 工具集、v142）。在有 WDK 的机器上，
起点命令是：

```bat
msbuild bridge\third_party\HIDDriver\HIDDriver.sln /t:HIDDriver /p:Configuration=Release /p:Platform=x64
```

预期产物是 `hidriver.sys` 和 `hidriver.inf`。**这条命令没有在本机跑过**（本机没有 WDK）。已知可能的坑：
工具集版本要与 WDK 匹配（可能需要 `/p:PlatformToolset=v143`），以及上游工程来自旧模板，不包含
自动生成和签名目录文件的配置。

### 签名

测试签名模式下，驱动文件仍然需要带签名，只是不要求签名链到受信任的根。上游 README **没有写签名步骤**。
需要用测试证书给 `hidriver.sys` 签名，并用 `Inf2Cat` 生成、再签名目录文件；这些工具随 WDK 和 Windows SDK 提供。
具体命令以目标机上 WDK 版本的文档为准。证书和私钥不要提交到仓库。

## 3. 安装

来自上游 README，未验证：

1. 在**管理员**命令行里执行 `bcdedit /set testsigning on`，然后重启。重启后桌面右下角会显示"测试模式"字样。
   上游 README 还有 `bcdedit /set nointegritychecks on`；据微软文档，较新的 Windows 10/11 会忽略这个选项，
   实际起作用的是 `testsigning`。
2. 安装驱动。上游用的是 `devcon install hidriver.inf "root\hidriver"`，但 `devcon.exe` 不随新版 Windows SDK 提供，
   需要从 WDK 示例自行构建，或者使用带它的旧版工具。系统自带的替代方案（`pnputil` 加上创建根枚举设备节点）**没有验证过**。
3. 确认虚拟设备已出现：设备管理器里应有 `HIDRIVERDEVICE`，或者 `python tools\driver_preflight.py` 的
   "虚拟 HID 设备"一栏不再是"不存在"。
4. 再跑一次 `python tools\driver_preflight.py`，确认"用户态库能否打开设备"是**可以**。

## 4. 验收

### 4.1 上游测试程序

`bridge\build\upstream-test\HIDDriverLibTest.exe` 是原样构建的上游测试程序。**它会移动鼠标**，只能在没有人
使用桌面的会话里运行。它先睡眠 5 秒，然后移动一次鼠标；设备初始化失败会直接打印原因并退出。

### 4.2 本组件的验收脚本

```bat
.venv\Scripts\python tools\acceptance_driver.py --backend hiddriver
```

**这个脚本会真的移动鼠标、点击和打字**，只能在隔离测试机上运行。它自己创建一个小窗口作为输入目标，
依次检查：绝对移动能到达目标、单击只产生一次按下、文本输入、按键与组合键、长按到期自动释放、
结束时没有遗留的按下状态。前两项之一失败会立即停止并释放。

脚本在驱动不可用时会直接以退出码 2 结束，不会创建窗口。**带驱动的路径还没有在任何机器上运行过**，
第一次运行时请盯着屏幕；如果它停在意外的位置，`stop_and_release()` 或直接关闭脚本即可。
同一条脚本对默认的 SendInput 后端的验证记录见 `validation-record.md` 第 0 节。

### 4.3 之后

验收通过并且坐标语义、DPI、显示布局都用已知点确认过之后，才把配置里的 `coordinate.mode` 改成 `desktop`，
启用 `move_to` 和带坐标的 `click`。多显示器、非 100% 缩放、远程桌面都没有验证过，这些布局下请保持禁用。

## 5. 卸载与回滚

在**管理员**命令行里：

1. 删除设备：`devcon remove "root\hidriver"`（需要 `devcon`，见第 3 节）。或者在设备管理器里卸载
   `HIDRIVERDEVICE` 并勾选删除驱动软件。
2. 关闭测试签名：`bcdedit /set testsigning off`（或 `bcdedit /deletevalue testsigning`）。
   如果设置过 `nointegritychecks`：`bcdedit /deletevalue nointegritychecks`。
3. 重启。
4. 确认恢复：`python tools\driver_preflight.py` 应报告测试签名未开启、虚拟 HID 设备不存在。
   如果之前关闭过 Secure Boot 或内存完整性，在固件和 Windows 安全中心里重新打开。

如果恢复流程本身无法验证或执行失败，这台机器就不应再当作日常环境使用，请从快照恢复或重装系统。

## 6. 已知风险

- 内核代码出错可能导致系统不稳定甚至蓝屏。先在隔离环境里验证，没有确认稳定之前不要常驻运行。
- 上游 README 建议安装时关闭杀毒软件。**不建议这么做**：测试签名驱动被安全软件拦截是预期的保护行为，
  是否放行由你决定。
- 这是软件创建的虚拟 HID 设备，不是外接 USB 硬件。Windows 可以把它和物理键鼠区分开。
  如果需求是"必须由独立 USB 控制板发出物理 HID 报告"，这个方案不满足。
