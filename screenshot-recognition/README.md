# 截图模板识别

按 PID 找到目标程序的一个顶层窗口，持续截取画面，用本地模板库做模板匹配，实时输出“画面里有哪些类别的目标、在什么位置”。
Windows 桌面程序，带 Tkinter 界面；不做自动发现、跟踪、自动点击、OCR 或模型训练。

设计依据是仓库里的规格文档
[`docs/superpowers/specs/2026-12-06-screenshot-template-recognition-implementation.md`](../docs/superpowers/specs/2026-12-06-screenshot-template-recognition-implementation.md)。
本文只写“怎么用、实测表现如何、和规格有什么出入”，不再复述设计。
逐条验收的结论和证据在 [`docs/acceptance-report.md`](docs/acceptance-report.md)。

## 1. 环境

- Windows 10 / 11，Python 3.11 或更新版本（需要 Tkinter，官方安装包默认带）。
- 本机实测环境：Windows 11 build 26300，Python 3.14.6，单显示器 1920×1080，显示缩放 100%。
  更高缩放、多显示器的情形**没有实测过**，见第 11 节。

## 2. 安装

在这个目录（`screenshot-recognition`）下执行：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -e ".[dev]"          # 从 pyproject.toml 安装，含测试工具
# 或者装本机验证过的版本：
.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
```

注意：在 Windows 上直接敲 `python` 可能落到应用商店的占位程序上。遇到“找不到 python”时改用 `py -3`，
或者使用上表中虚拟环境里的解释器路径。本文后面的命令都用 `.venv\Scripts\python.exe`。

## 3. 运行

```powershell
.venv\Scripts\python.exe -m screenshot_recognition                      # 等价于安装后的 screenshot-recognition 命令
.venv\Scripts\python.exe -m screenshot_recognition --config D:\sr\config.json --log-level DEBUG
```

- 配置文件默认是 `data\config.json`，第一次启动时自动生成；文件内容不合法时程序**拒绝启动**并在弹窗里说明原因，
  不会悄悄退回默认值（退出码 2）。
- 日志默认写到 `data\logs\app.log`（单文件 1 MB，保留 3 个备份），同时输出到标准错误和界面的日志面板。
- 所有相对路径（配置、模板库、日志）都相对于**当前工作目录**，所以请先 `cd` 到这个目录再运行。

## 4. 使用流程

1. **找窗口**：在“进程 PID 或名称”里输入 PID 或可执行文件名（如 `Game.exe`），点“查找窗口”。
   同名进程有多个实例时每个窗口各占一行，程序不会替你选，按 PID 和标题选中正确的那一行。
   输入法、工具提示这类辅助窗口不会出现在列表里。
2. **预览**：选好“截图后端”和“区域”后点“预览捕获”，确认画面内容、尺寸正确，不是黑屏，也没有截到别的窗口。
3. **建模板**：点“捕获并标注…”，在画面上拖框框住一个对象（框尽量贴紧目标），选类别或新建类别，点“保存为模板”。
   同一类别的不同姿态（站立、移动、攻击）都归到同一个类别下，各存一张模板。
4. **开始识别**：点“开始识别”。画面上叠加检测框，右侧表格列出每个目标的类别、相似度、框、中心点和模板 ID。
5. **运行中调整**：采样间隔随时可改，点“应用间隔”从下一个采样周期生效并写入配置。
   想补充新姿态时点“标注最新帧…”，直接在识别管线最新的那一帧上标注；保存后新模板从后续帧开始生效。
6. **目标窗口失效**（窗口被关闭或进程重启）：采集自动暂停，界面提示“目标窗口已失效”。
   重新查找并选中新的窗口，再点“继续识别”。旧句柄不会被拿去采集新进程。
7. **停止**：点“停止”。界面线程会等采样和识别线程退出；如果有线程卡在截图调用里没退出来，会明确提示，不会强行结束它。

## 5. 截图后端

| 后端 | 可选区域 | 被别的窗口遮挡 | 窗口有一部分在屏幕外 | 已最小化 | 单帧耗时（960×540，本机实测） |
|---|---|---|---|---|---|
| `pillow_window`（默认） | 仅客户区 | 不受影响 | **拒绝截图**并说明原因 | 拒绝 | 约 4–6 ms |
| `print_window` | 整个窗口 / 客户区 | 不受影响 | 可以截到完整画面 | 拒绝 | 约 6–20 ms |
| `screen_region` | 整个窗口 / 客户区 | 会截到遮挡它的内容 | 拒绝截图 | 拒绝 | 约 27–36 ms |

三种后端的坐标原点都是“所选区域的左上角”，单位是像素。区域相同（都是客户区）时切换后端不改变坐标约定；
从客户区换成整个窗口，坐标原点偏移标题栏和边框（本机实测为左 8、上 31 像素），已建的模板不能再直接使用，所以识别期间界面不允许切换后端和区域。

- **默认后端为什么只支持客户区**：Pillow 13.0.0 的 `ImageGrab.grab(window=hwnd)` 内部是 `GetDC(hwnd)` + 客户区矩形 + `BitBlt`，
  没有“整窗口 / 客户区”的选项。规格里写的默认 `area: window` 因此改为 `client`。
- **为什么默认后端拒绝屏幕外的窗口**：它读到的是窗口已经绘制过的内容。实测一个一创建就越出屏幕的窗口，
  越界部分是纯白；完全在屏幕外时整帧纯白。程序不会返回这种画面，而是报错并提示改用 `print_window`。
- **`print_window` 对屏幕外的窗口**：本机所有取样里（包括窗口最小化再恢复之后）它都能取到完整画面。
  回归测试里出现过一例下沿空白，没能复现，原因未确定，见验收报告第 7 节。
- **GPU 渲染的窗口**（Unity 等）在最小化、被遮挡、受保护内容下的表现取决于目标程序本身，必须在目标电脑上用第 8 节的探针实测。
  程序不会因为画面偏暗就自动切换后端，因为黑场可能本来就是有效画面。

## 6. 配置

`config.example.json` 是完整的默认配置，每个键的含义如下。未知键、未知分节、类型或取值范围不对都会被拒绝。

| 分节 | 键 | 默认值 | 说明 |
|---|---|---|---|
| `target` | `process_id` | `null` | 启动时预填的 PID。与 `process_name` 二选一，不能同时给 |
| | `process_name` | `null` | 启动时预填的进程名。只用来预填查找框，窗口仍要你亲自选 |
| | `window_title_contains` | `""` | 只列出标题包含该文字的窗口 |
| `capture` | `backend` | `"pillow_window"` | `pillow_window` / `print_window` / `screen_region` |
| | `area` | `"client"` | `window` 或 `client`，必须是该后端支持的组合 |
| | `interval_ms` | `250` | 采样间隔，10–60000 毫秒 |
| | `expected_size` | `null` | 预期画面尺寸 `[宽, 高]`。留空则以运行中第一帧为准；尺寸变化时该帧被拒绝并提示 |
| | `print_window_full_content` | `true` | `print_window` 是否带 `PW_RENDERFULLCONTENT`（请求绘制 GPU 合成的内容） |
| `recognition` | `method` | `"TM_CCOEFF_NORMED"` | 目前只支持这一种 |
| | `default_threshold` | `0.86` | 默认相似度阈值，每个类别可以在模板管理里单独覆盖 |
| | `nms_iou_threshold` | `0.35` | 同类别重叠框的合并门槛 |
| | `preserve_color` | `true` | 关闭后按灰度匹配，更快，但“同形不同色”的按钮分不开 |
| `pipeline` | `pending_frame_capacity` | `1` | 只支持 1：最多等待一帧 |
| | `drop_stale_frames` | `true` | 只支持 `true`：新帧替换还没处理的旧帧 |
| `storage` | `root` | `"data"` | 模板库和日志的根目录 |
| | `save_source_screenshots` | `false` | 保存模板时是否同时保存整张来源截图（默认不保存画面） |

`target` 里记录的进程名在你点“开始识别”时自动写入；采样间隔在界面里修改后也会写入。

## 7. 结果、日志与模板库

**结构化结果。** 每识别完一帧产生一份结果；通过 `RecognitionService.on_result(callback)` 可以订阅，回调在识别线程里执行，必须快速返回。
`RecognitionResult.to_dict()` 的形态：

```json
{
  "frame_sequence": 15,
  "captured_at_monotonic": 84521.139847,
  "processed_at_monotonic": 84521.242371,
  "image_size": [960, 540],
  "processing_ms": 97.942,
  "detections": [
    {
      "category_id": "cancel_button",
      "category_name": "取消按钮",
      "score": 1.0,
      "bbox": [828, 451, 124, 38],
      "center": [890, 470],
      "template_id": "tpl-2b9413"
    }
  ]
}
```

`bbox` 是原图像素坐标下的 `[x, y, 宽, 高]`，`center` 是框中心（向下取整）。没有目标时 `detections` 是空数组 `[]`。
`captured_at_monotonic` 与 `processed_at_monotonic` 之差就是“结果帧年龄”。

**日志。** 默认级别下只记录文字：启动、模板加载、开始/停止、每个周期一行的运行指标（帧序号、PID、HWND、后端、
采集和识别耗时、实测间隔、丢弃和拒绝帧数、各类别最高分和数量），以及错误和恢复提示。不保存截图，也不记录任何凭据。
界面上的“日志”面板和日志文件内容相同；级别下拉框同时影响两者。本程序的日志器名是 `screenshot_recognition`，
级别设在这个日志器上，所以调到 DEBUG 时第三方库不会跟着刷屏。

**模板库。** 位于 `<storage.root>\templates`：

```
templates/
  categories.json                  类别：ID、显示名、是否启用、阈值
  enemy/                           每个类别一个目录，目录名就是类别 ID
    tpl-2b9413.png                 模板图像
    tpl-2b9413.json                元数据：来源画面尺寸、裁剪框、创建时间、备注
```

类别 ID 允许小写字母、数字、`_`、`-`，最长 64 个字符。模板库就是普通文件，可以直接拷贝到另一台机器使用。
损坏的模板文件（无法解码、尺寸与元数据不符、类别不存在）会被跳过并在界面上报告，其余模板照常工作。

## 8. 验证工具

都没有游戏客户端时可以用合成目标窗口代替（一个显示合成场景的 Tk 窗口，画面带纹理、有移动的“目标”）：

```powershell
.venv\Scripts\python.exe tools\synthetic_target.py --static
```

| 工具 | 用途 |
|---|---|
| `tools\capture_probe.py` | **在真实目标程序上确定哪种截图后端可用。** 对每种后端连续截图，比较尺寸、耗时和像素差异，把截图存成 PNG 供人检查，并给出结论 |
| `tools\evaluate.py` | 在带标注的验证集上分类别报告误报（FP）、漏报（FN）和处理时延，并做阈值扫描。可以用合成验证集，也可以用自己的截图 |
| `tools\benchmark.py` | 单帧识别耗时随模板数量和画面尺寸的变化；加目标窗口参数时还可以测各后端的截图耗时 |
| `tools\acceptance_run.py` | 端到端验收：驱动真实界面把规格的 12 条验收条件各走一遍，输出截图、实测数值和汇总 |

```powershell
# 1. 在真实游戏上验证截图后端（候选窗口不唯一时会列出全部候选，要求用 --hwnd 明确指定）
.venv\Scripts\python.exe tools\capture_probe.py --pid 12345
.venv\Scripts\python.exe tools\capture_probe.py --name Game.exe --title "My Game"

# 2. 离线评估与基准
.venv\Scripts\python.exe tools\evaluate.py --synthetic --frames 200 --json data\evaluate.json
.venv\Scripts\python.exe tools\evaluate.py --dataset my-dataset\dataset.json --templates data\templates
.venv\Scripts\python.exe tools\benchmark.py --json data\benchmark.json

# 3. 端到端验收（会在桌面上显示主界面和目标窗口约半分钟，期间请不要动它们）
.venv\Scripts\python.exe tools\acceptance_run.py --out docs\acceptance
```

`evaluate.py --dataset` 需要一个数据集描述文件，格式如下（框是原图像素坐标；没有目标的帧写空数组，用来检查误报）：

```json
{
  "frames": [
    {"image": "frames/0001.png", "objects": [{"category": "enemy", "bbox": [412, 180, 44, 44]}]},
    {"image": "frames/0002.png", "objects": []}
  ]
}
```

## 9. 实测表现（本机）

**识别耗时。** 每张模板都要对整幅画面做一次匹配，耗时与“画面像素数 × 模板数量”成正比，和模板自身大小关系很小：

| 画面尺寸 | 每张模板 | 1 张 | 4 张 | 8 张 | 16 张 |
|---|---|---|---|---|---|
| 640×360 | 约 5.3 ms | 5.3 ms | 22.0 ms | 45.6 ms | 90.2 ms |
| 960×540 | 约 12 ms | 12.0 ms | 46.2 ms | 89.7 ms | 179.4 ms |
| 1280×720 | 约 19 ms | 19.0 ms | 77.7 ms | 153.2 ms | 306.3 ms |
| 1920×1080 | 约 42 ms | 42.0 ms | 175.5 ms | 338.5 ms | 685.6 ms |

采样间隔应大于“截图耗时 + 单帧识别耗时”。识别跟不上采集时程序照常运行，只是待处理的帧不断被更新的帧替换，
界面上的“丢弃帧”会持续增长，结果始终对应最新的画面。

**实时管线（960×540，7 张模板，合成目标窗口）。** 截图约 4 ms，识别约 100 ms，结果帧年龄约 110 ms。
间隔设为 500 ms 时实测约 500 ms，设为 100 ms 时实测约 100 ms，改动立即生效，不需要重启。

**识别准确率（合成验证集，200 帧）。** 模板裁自一幅训练画面，验证画面换了背景并加了噪声、明暗变化和模糊；
阈值取默认的 0.86：

| 类别 | 真值 | 误报 | 漏报 | 召回率 |
|---|---|---|---|---|
| 取消按钮 | 172 | 0 | 0 | 100% |
| 确认按钮 | 138 | 0 | 0 | 100% |
| 敌人（两张模板：站立、攻击） | 516 | 0 | 3 | 99.4% |
| 英雄 | 172 | 0 | 0 | 100% |
| 道具 | 172 | 0 | 2 | 98.8% |
| 传送门 | 172 | 0 | 0 | 100% |
| 合计 | 1342 | 0 | 5 | 99.6% |

28 帧没有目标的画面里没有出现任何误报。5 个漏报都发生在目标互相遮挡、又被模糊的时候。
阈值扫描显示 0.70–0.72 时这组数据上误报和漏报都是 0，也就是说默认的 0.86 偏保守；
**这些数字只说明合成场景下的行为，不能外推到真实游戏画面**，真实数据的准确率和时延目标需要你用自己的截图来定。

## 10. 测试

```powershell
.venv\Scripts\python.exe -m pytest                                   # 全部
.venv\Scripts\python.exe -m pytest -m "not win32 and not gui"        # 不需要桌面会话的部分
```

本机最近一次全量运行是 439 项全部通过，大约 40 秒。

- `gui` 标记的测试需要创建 Tk 窗口（测试中窗口是隐藏的）；`win32` 标记的测试需要真实的桌面会话，
  会在屏幕上短暂显示合成目标窗口（不置顶、不抢键盘焦点）。
- 在这台机器上，pytest 里反复创建、销毁 Tk 根解释器会偶发 `Can't find a usable tk.tcl`。
  用裸的 `tk.Tk()` / `destroy()` 循环就能复现，1500 次纯脚本循环则从不出现，判断是 pytest + Tk 的环境问题，与本项目代码无关。
  界面测试因此按模块共用一个 Tk 根解释器。

## 11. 已知限制与没有验证过的内容

**匹配算法本身的限制**（模板匹配不具备语义泛化能力）：

- 姿态、颜色、缩放、光照变化大时分数会掉。补救办法是给同一类别补充更多姿态的模板。
- 目标被别的目标部分遮挡时可能漏报（第 9 节的 5 个漏报都是这种情况）。
- **同一类别里的模板要框住整个目标。** 同类别的重叠框按 IoU 合并；如果一张模板只框了目标的一小块
  （面积不到另一张的 35%），两张模板会在同一个目标上各出一个框。
- 近似纯色的模板会被拒绝参与匹配（响应不稳定）；低纹理的选区在标注界面有黄色提示。
- 不支持多尺度：画面分辨率变了，模板要重做（`expected_size` 会拦住尺寸变化的帧）。
- “识别出同一类别”不等于“认出同一个对象”，需要判断对象身份时要另行设计跟踪。

**只在这一台机器上验证过：**

- 真实的 Unity / GPU 渲染客户端。默认后端和备用后端在它上面是否可用、最小化或被遮挡时返回什么，都要用 `capture_probe.py` 实测。
- 显示缩放大于 100%、多显示器。程序按每显示器 DPI 感知编写，并且有相应的坐标处理，但只在 100% 单显示器上跑过。
- 目标程序以管理员权限运行时的权限问题。
- 真实数据上的准确率和时延目标。
- 数小时的长时间连续运行：单次验收只运行约半分钟，没有做过长时间的稳定性测试。
- 其他的 Windows 版本和 Python 版本：只在 Windows 11 build 26300、Python 3.14.6 上运行过。

**和规格文档的出入**（都是有意的，原因见第 5 节和验收报告）：

- `pillow_window` 只支持 `area: client`，默认 `area` 从 `window` 改为 `client`。
- `pillow_window` 和 `screen_region` 在窗口越出桌面范围时拒绝截图，而不是返回带空白的画面。
- 配置多了 `capture.print_window_full_content` 一个键，用来开关 `PW_RENDERFULLCONTENT`。
- 每张模板每帧最多保留 256 个峰值候选，防止低纹理模板在平坦区域产生成千上万个候选。
- 选窗列表会过滤输入法、工具提示等辅助窗口。

## 12. 目录

```
pyproject.toml, requirements-lock.txt, config.example.json
src/screenshot_recognition/
  app.py             主界面、设置对话框、程序入口
  annotation_ui.py   标注窗口、模板管理窗口
  canvas_view.py     可缩放的图像画布与坐标映射
  service.py         识别服务：线程、运行时设置、结果交付、指标日志
  capture_scheduler.py  采样线程与容错
  window_capture.py  三种截图后端
  process_picker.py  进程与顶层窗口枚举、窗口身份校验
  matcher.py         模板匹配、多峰提取、类内 NMS
  template_store.py  模板库读写
  config.py, models.py, latest_frame.py, logging_setup.py, dpi.py
tools/               验证工具（第 8 节）
tests/               pytest 测试
docs/acceptance-report.md, docs/acceptance/   验收报告与证据
```
