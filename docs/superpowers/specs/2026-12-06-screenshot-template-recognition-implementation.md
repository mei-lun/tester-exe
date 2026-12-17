# 独立截图对象识别程序：详细技术实现文档

- **状态：** 详细技术实现文档草案
- **版本：** 0.3
- **日期：** 2026-12-06
- **项目定位：** 全新、独立的 Python 项目，按本方案单独初始化
- **平台假设：** Windows；新程序内部包含进程窗口截图模块
- **Python 基线：** 3.11 或更新版本（实施时与 OpenCV、Pillow 依赖版本共同锁定）

## 1. 摘要

设计一个全新的、独立的 Python 程序，完整包含目标进程窗口截图、手动建模板和实时识别。截图模块按 PID 定位目标窗口，通过窗口句柄取得画面，再将内存中的图像帧传给识别线程。用户先在截图上手动画框并指定类别；程序将框内区域保存为模板。同一类别可以有多张模板，覆盖角色站立、移动、攻击等姿态。运行时，OpenCV 在新截图中查找这些模板，输出类别、匹配分数和目标位置。

识别采用 OpenCV 的模板匹配（`matchTemplate`），不训练模型，也不依赖 AnyLabeling。采样和识别分线程执行；待处理缓冲区容量为一帧，新帧替换尚未处理的旧帧。类别示例包括确认按钮、取消按钮、敌人、英雄、道具和传送点，类别清单由用户维护。

模板匹配只查找与已保存图像相似的图案，不会理解未见过的目标。新姿态需由用户确认类别并添加模板。首版不判断跨截图是否为同一实体。

## 2. 目标与范围

### 目标
- 按进程 PID 定位目标顶层窗口并在程序内完成截图；以 NumPy 图像帧在线程间传递，不要求先写临时图片文件。
- 提供简易标注界面：拖框、选/建类别、预览并保存模板。
- 单张截图识别多个对象和同类多个实例。
- 返回类别、相似分数、边框、中心点、帧序号与耗时。
- 采样间隔可配置，并支持运行时调整和保存。
- 识别慢于采集时只保留最新待处理帧，避免结果持续滞后。

### 非目标
- 自动找出模板库中从未出现过的类别或姿态。
- 跨帧跟踪同一个具体对象或分配 track ID。
- 自动点击、鼠标键盘控制、OCR、云服务或深度学习训练。
- 保证窗口尺寸、目标比例或显示缩放发生改变后仍能识别。

## 3. 已确认需求

| 项目 | 决策 |
|---|---|
| 截图来源 | 新程序内的 Windows 采集模块按进程 PID 截取目标窗口 |
| 场景 | 固定窗口大小；背景和对象外观可能小幅变化 |
| 识别 | 每张图中有多个目标，各自归入固定类别 |
| 初始化 | 简易界面手动画框并选择类别 |
| 同类姿态 | 可作为同类别的多张模板 |
| 频率 | 由配置设定，不写死在代码里 |
| 过载 | 丢弃待处理旧帧，只保留最新帧 |
| 结果 | 返回类别、相似度、位置和帧元数据 |

## 4. 架构与数据流

这是一个自包含的新程序：窗口采集模块负责定位窗口和产生截图，识别模块只消费内存图像，不感知 Win32 窗口细节。两个模块在同一 Python 进程中通过 NumPy 图像帧和帧元数据通信；截图不写临时文件，也不引入跨进程通信。采样线程按配置频率捕获窗口并提交图像，识别线程消费容量为一帧的最新帧缓冲。

```text
目标 PID ──> 窗口选择器（EnumWindows / PID）──> HWND
                                                  │
采样器（可配置间隔）──> 窗口采集器（Pillow / Win32）
                              │ NumPy BGR 帧
                              ▼
                    容量 1 的最新帧缓冲
                              │
                              ▼
                    OpenCV 识别工作线程
                      │ 多模板匹配
                      │ 阈值筛选 / 类内 NMS
                      ▼
                    结构化检测结果 ──> 界面显示

冻结截图 ──> 标注界面（手动画框 / 选类别）──> 本地模板库
```

- **UI 主线程：** 显示截图、结果和设置；不执行模板匹配。后台结果须投递回 UI 线程后再更新控件。
- **窗口选择器：** 枚举可见顶层窗口并按 PID 过滤；多个匹配窗口时让用户选择，不猜测。
- **采样线程：** 按设置调用窗口采集器，将图像、递增帧序号和单调时钟时间提交给最新帧缓冲。阻塞的 Win32 截图调用不运行在 UI 线程。
- **识别线程：** 串行消费最新帧并执行匹配，保持首版结构简单。
- **模板存储：** 保存类别、裁剪图片和元数据，不参与匹配逻辑。
- **结果消费者：** 回调应快速返回；耗时工作由消费者自己的线程处理。

### 最新帧语义
1. 缓冲为空时放入新帧。
2. 缓冲中已有未处理帧时，移除旧帧并放入新帧。
3. 正在识别的帧不被中断，正常结束；新帧留在缓冲中等待。
4. 记录替换/丢弃帧数量，并在结果中保留原始帧序号和采集时间。

因此系统不保证每个采样帧都有结果；这是持续观察“当前画面”的策略，不适用于逐帧审计。线程安全队列可以限制容量，但首版采用 Condition 保护单槽，将“替换待处理旧帧”和“消费者等待新帧”作为原子操作。

## 5. Windows 进程窗口截图与图像契约

### 目标进程与窗口定位

- 配置目标 PID；也可配置可执行文件名，由程序解析为 PID。若同名进程有多个实例，必须让用户选择具体 PID。
- 使用 `win32gui.EnumWindows` 枚举顶层窗口，并通过 `win32process.GetWindowThreadProcessId(hwnd)` 取得各窗口的所属 PID。
- 展示可见、属于目标 PID 的窗口；若标题为空，使用窗口类名和句柄作为显示信息。若有多个候选，用户明确选择目标窗口，不要仅凭“第一个枚举到的窗口”默默选择。
- 窗口句柄可能在进程重启后失效。采集前检查句柄有效且 PID 仍匹配；失效时重新枚举并提示用户重新选择。

### 截图后端

首选按 HWND 捕获窗口，行为上接近 Alt+PrintScreen，但不模拟按键、不改变前台焦点：

1. **默认：** Pillow `ImageGrab.grab(window=hwnd)`，该 Windows 参数要求 Pillow 11.2.1 或更新版本。捕获到图像后转换为 BGR NumPy 数组供 OpenCV 使用。
2. **可选后端：** Win32 `PrintWindow` 将窗口内容绘制到设备上下文；需要时可用 `PW_CLIENTONLY` 只请求客户区。它是同步调用，必须只在采集线程执行；目标应用可能不支持或返回黑屏/不完整内容，不能假定它对所有 Unity/硬件加速窗口都有效。
3. **备选：** 屏幕区域截取。默认以 `GetWindowRect` 和窗口外框为区域，或在配置为客户区时用 `GetClientRect` 加 `ClientToScreen` 计算区域，再调用 Pillow `ImageGrab.grab(bbox=...)`。`GetWindowRect` 可能包含不可见边框并受 DPI 虚拟化影响，因此需用目标显示缩放实测坐标。屏幕区域方法读取桌面合成结果，窗口必须可见、未最小化且未被其他窗口遮挡；被遮挡区域会截到遮挡内容。

首启应显示捕获预览，让用户验证目标窗口、边框/客户区和图像内容。若 Pillow 窗口捕获失败或内容不完整，用户可在设置中切换到已验证的 `PrintWindow` 或屏幕区域后端。不要仅凭“整张图较暗”自动切换后端，因为游戏画面本身可能包含黑场。具体 Unity 窗口在最小化、遮挡、显示缩放或 GPU 渲染时的表现须用目标程序实测。

默认捕获整个窗口，贴近 Alt+PrintScreen 的范围；如只需要游戏客户区，设置为客户区并对所选后端分别验证。目标窗口大小已确认固定；程序仍应记录每帧宽高，并在尺寸变化时告警。窗口区域坐标与识别框坐标都以实际捕获图像左上角为原点，识别输出使用捕获图像像素坐标。首版不需要模拟 Alt+PrintScreen 快捷键。

截图模块内部接口：

```python
find_windows(pid: int) -> list[WindowInfo]
capture(hwnd: int, backend: str) -> numpy.ndarray
```

截图模块输出 H×W×3、uint8、BGR 图像；分辨率在运行期间稳定。采集线程在提交时复制数组，避免复用缓冲区导致识别线程读到变化中的画面。Pillow 返回的 RGB 图像在采集器边界转换为 BGR。分辨率或格式不合法时拒绝该帧并记录原因。

### 服务接口建议
- `RecognitionService.start()`：校验配置和模板并启动线程。
- `RecognitionService.stop()`：通知线程退出并等待收尾。
- `RecognitionService.set_interval_ms(value)`：校验、立即更新后续采样周期并持久化。
- `RecognitionService.submit_frame(image, captured_at=None)`：窗口采集线程使用的内存帧入口，也便于单元测试注入样本。
- `RecognitionService.on_result(callback)` 或结果队列：交付识别结果。
- `TemplateStore.add_template(crop, category_id, metadata)`：保存人工确认的模板并刷新缓存。

设置界面直接调整窗口采样间隔；更改从下一个采样周期生效并保存到配置文件。

### 结果格式
每次识别都返回结果；无命中时 detections 为空数组。

```json
{
  "frame_sequence": 1042,
  "captured_at_monotonic": 82741.382,
  "processed_at_monotonic": 82741.417,
  "image_size": [1280, 720],
  "processing_ms": 35.1,
  "detections": [
    {
      "category_id": "confirm_button",
      "category_name": "确认按钮",
      "score": 0.93,
      "bbox": [810, 612, 124, 38],
      "center": [872, 631],
      "template_id": "tpl-6f0b"
    }
  ]
}
```

坐标原点为截图左上角，bbox 格式为 `[x, y, width, height]`。score 是匹配相似度而非经校准的概率，不能把 0.93 宣称为“93% 置信度”。结果无 track ID，位置只对本帧有效。

## 6. 人工初始化与本地模板库

### 初始化步骤
1. 选择目标进程和窗口，捕获一帧并打开“初始化/标注”界面。
2. 界面显示图像；允许缩放显示，但标注坐标始终映射回原图。
3. 用户拖框选择一个对象，检查裁剪预览。
4. 从下拉列表选现有类别或新建类别，例如“敌人”。
5. 确认后保存裁剪 PNG、类别 ID、原图边框、来源帧和创建时间。
6. 继续标注画面中的对象。同类多个实例选同一个类别。
7. 对移动、攻击等姿态，在相应截图中再次框选并归入同类，建立多模板。
8. 检查模板缩略图和类别清单，启动识别。

首版不要求 OpenCV 自动生成候选框，因为在没有模板时无法知道任意区域是不是目标；先自动找框会扩大成一个独立的候选生成问题。

运行中可冻结最新帧，使用相同界面补充新姿态模板。模板变更后，未处理的新帧用新模板集；当前正在识别的帧可完成旧模板集的处理。模板删除、类别重命名须同步更新元数据，并对删除操作提供确认。默认只保留用户明确保存的裁剪，不自动落盘整张运行截图。

建议目录：

```text
data/
  config.json
  templates/
    categories.json
    confirm_button/tpl-6f0b.png
    confirm_button/tpl-a271.png
    enemy/tpl-98d2.png
    hero/tpl-3b40.png
```

类别记录保存稳定 ID、显示名、启用状态和可选阈值；模板旁的元数据保存 template ID、category ID、原图大小、裁剪框、创建时间及可选备注。类别目录与文件名由程序生成，不能直接采用未经校验的用户输入。写文件先写临时文件再原子替换，防止中断留下损坏清单。启动时校验图像可读取、类别存在、裁剪非空且模板不大于输入画面。

## 7. 匹配与去重

首版处理步骤：

1. 校验输入帧格式、分辨率和模板尺寸。
2. 对所有启用的类别模板在截图上调用 `cv2.matchTemplate`，在原尺寸单尺度搜索。
3. 默认使用 `TM_CCOEFF_NORMED` 并保留颜色，避免灰度化丢掉确认/取消按钮的颜色区别。
4. 在每张响应图中提取多个局部峰值并按类别阈值筛选；不能只取全图单个最佳点，否则会漏掉同时出现的同类实例。
5. 对同类别、不同姿态模板造成的重叠重复框，按分数排序后用 IoU 执行类内 NMS。
6. 按 score 降序输出检测框。默认不跨类别抑制，以免把相互重叠的不同类别对象合并。

每个类别可以设置独立阈值，因按钮和复杂角色的分数分布可能不同。阈值是需要用正例、负例校准的相似度门槛，不是模型置信概率。两个类别若在同一位置都超过阈值，首版可同时返回，之后由真实样本决定是否需要类别冲突规则。

视觉变化处理原则：
- 目标平移但尺寸和像素外观相近：滑动模板可搜索不同位置。
- 姿态变化：人工增加该类别模板。
- 背景轻微变化：框尽量贴近目标，并在不同背景采集模板。
- 尺寸变化：首版不做多尺度；如果实测存在变化，再评估有限尺度搜索和性能开销。
- 低纹理、近似纯色或过小的模板可能产生不稳定结果，保存时给出提示并纳入验证。

## 8. 配置与运行时设置

本地 `config.json` 保存设置，配置项不硬编码。设置界面允许更改采样间隔，保存后立即作用于之后的采样周期，不要求重启。识别参数更新从后续帧生效；无效值应报错，不可静默回退。

```json
{
  "target": {
    "process_id": 1234,
    "process_name": null,
    "window_title_contains": ""
  },
  "capture": {
    "backend": "pillow_window",
    "area": "window",
    "interval_ms": 250,
    "expected_size": [1280, 720]
  },
  "recognition": {
    "method": "TM_CCOEFF_NORMED",
    "default_threshold": 0.86,
    "nms_iou_threshold": 0.35,
    "preserve_color": true
  },
  "pipeline": {
    "pending_frame_capacity": 1,
    "drop_stale_frames": true
  },
  "storage": {
    "root": "data",
    "save_source_screenshots": false
  }
}
```

示例中的间隔、阈值和 IoU 是可编辑的配置样例，不是准确率或性能承诺；最终值用目标机器和实际截图校准。每类可覆盖默认阈值。采样间隔应做正值和实现可支持范围校验；具体上下限需实测后确定。

`target.process_id` 与 `target.process_name` 二选一；进程名匹配多个实例时由 UI 列出 PID 供选择。`window_title_contains` 可用于缩小同一进程的窗口候选范围。`capture.backend` 由用户经过预览验证后选择，可取 `pillow_window`、`print_window` 或 `screen_region`；首版不因图像看起来较暗而自动切换后端。

## 9. 异常、日志与隐私

- 截图抛错：记录异常和时间，界面显示采集状态；后续周期继续尝试。
- 空图、格式错或分辨率改变：拒绝该帧并告警，不让采样线程崩溃。
- 模板缺失、损坏、过大或类别无效：启动时列出问题文件；没有有效模板时不进入识别状态。
- 识别异常：记录帧序号、异常和堆栈；错误不得无声杀死工作线程。
- UI 更新只能从 UI 主线程执行；结果回调不应阻塞识别线程。
- 停止使用事件唤醒线程并等待退出，不依靠强杀线程。
- 默认日志不保存完整截图；只记录耗时、丢帧数量、帧年龄、错误和匹配分数。整图落盘由显式设置控制。

可观测指标：实际采样间隔、识别处理耗时、丢弃帧计数、结果画面年龄、每类命中数量和分数。首版用状态栏和本地滚动日志即可。

## 10. 模块划分建议

```text
screenshot-recognition/       # 全新独立项目根目录
  pyproject.toml               # Python 包和依赖定义
  README.md                    # 独立安装、配置和使用说明
  config.example.json          # 默认配置模板
  src/screenshot_recognition/
    models.py                  # Frame、Detection、RecognitionResult
    process_picker.py          # 进程和顶层窗口枚举、PID 关联
    window_capture.py          # Pillow/Win32 截图后端
    capture_scheduler.py       # 可配置采样、帧序号和最新帧发布
    latest_frame.py            # 最新帧缓冲
    matcher.py                 # 匹配、多峰提取、NMS
    template_store.py          # 类别、模板和元数据持久化
    service.py                 # 线程生命周期、配置、结果交付
    annotation_ui.py           # 拖框、类别选择、模板维护
    config.py                  # 加载、校验、持久化
  data/templates/              # 用户创建的本地模板，不随程序代码发布
  tests/                       # 匹配、队列、存储和 UI 坐标测试
  docs/                        # 本方案及后续使用/实现文档
```

运行依赖包括 `pywin32`、`Pillow>=11.2.1`、`opencv-python` 和 `numpy`；若用进程名选择器枚举进程，可加入 `psutil`。该目录是建议的新项目结构；实施时在独立项目根目录初始化依赖和测试。匹配器不得直接读窗口、操作 UI 或写文件；模板存储不做识别；界面不执行长耗时匹配。GUI 推荐 Tkinter Canvas 拖框及类别下拉框；若在 Canvas 中显示缩放图像，可使用 Pillow 转换显示。无需引入完整标注平台。

## 11. 实施阶段与验证

**A. 窗口截图验证：** 按 PID 枚举并选择目标顶层窗口；对目标应用验证 Pillow 窗口截图效果，再测试 `PrintWindow` 和屏幕区域后端；检查正常、最小化、遮挡、重启和不同显示缩放下的输出，确定可用后端。

**B. 离线匹配原型：** 用代表性截图测试颜色、姿态、背景和多个目标；从响应图提取多峰并验证 NMS；记录单帧耗时随模板数的变化。

**C. 标注与模板库：** 实现拖框、类别新建/选择、裁剪预览、保存和模板管理；验证缩放界面框选后裁剪坐标与原图一致。

**D. 实时管线与校准：** 将窗口采集器和匹配线程接通，实现可配置间隔、最新帧覆盖、启动/停止及 UI 线程结果传递；人为放慢识别，确认旧待处理帧会被新帧替换。收集各类姿态、背景正例和无目标负例，校准阈值并记录误报、漏报和时延。

### 验收条件
1. 可按 PID 找到目标进程的顶层窗口；多窗口时可明确选择，并能预览实际捕获画面。
2. 窗口句柄失效或进程重启时能重新定位并提示，不把旧句柄用于新进程。
3. 至少一种窗口捕获后端能对目标程序产生正确尺寸、可供人检查的画面；后端切换后保持一致的坐标约定。
4. 用户可在捕获帧上框选多个对象、建类别并保存可重启复用的模板库。
5. 一个类别可保存多模板；同类多个实例可在单帧中分别返回。
6. 结果带类别、分数、原图坐标框、中心点、模板 ID、帧序号及耗时；无命中为空数组。
7. 采样间隔可从配置和界面更改并保存，运行时更改无需重启即可影响后续采样。
8. 采集快于识别时，最多等待一帧，旧待处理帧被替换，当前识别正常完成。
9. 缩放后的标注框裁剪出正确的原图区域。
10. 截图失败、黑屏/空帧和损坏模板有可见状态或错误，不造成无提示退出。
11. 能查看处理耗时、丢帧数量和结果帧年龄。
12. 在约定验证集上报告分类别误报/漏报和时延；具体准确率及毫秒 SLA 待用户结合真实数据和硬件设定。

## 12. 风险和升级条件

- **姿态/背景敏感：** 模板不具备语义泛化能力。先补充代表性模板；若实测仍达不到要求，再评估 ORB/特征匹配或轻量目标检测。
- **窗口截图行为依赖目标程序：** Unity/GPU 窗口可能在最小化、遮挡或受保护内容下返回黑屏或不完整画面。先验证 Pillow 窗口后端；按需切换 `PrintWindow` 或无遮挡屏幕区域后端，不承诺所有模式都有效。
- **权限不一致：** 目标程序以管理员权限运行时，采集程序可能需要相同权限级别才能访问窗口；以目标环境验证并显示失败原因。
- **背景混入模板：** 框要尽量紧但不能切掉目标；背景变化较大时需要更多样本。
- **颜色区别重要：** 保留颜色，并验证不同背景和状态下的确认/取消类别。
- **模板数增加：** 每张模板都产生响应图，耗时会增长。先测量再考虑 ROI 限制或其他优化。
- **后续若要判断同一具体对象：** 需要另行设计目标跟踪/重识别；不能把类别检测当作对象身份识别。

## 13. 开发环境与项目初始化

首版建议以 Python 3.11+ 为基线，在独立目录创建虚拟环境。Tkinter 通常随 Windows Python 安装提供；窗口枚举使用 pywin32，截图使用 Pillow，匹配使用 OpenCV 与 NumPy。按进程名搜索可加入 psutil；只输入 PID 时可暂不依赖它。

~~~powershell
python -m venv .venv
python -m pip install --upgrade pip
python -m pip install pywin32 "Pillow>=11.2.1" opencv-python numpy psutil
~~~

将验证通过的依赖版本写入锁定文件。升级 OpenCV 或 Pillow 后，重新验证窗口截图、匹配和性能。

| 依赖 | 用途 |
|---|---|
| pywin32 | HWND 枚举、PID 归属、窗口标题/矩形、Win32 可选截图 |
| Pillow | HWND/屏幕区域截图、Tkinter 图像显示 |
| opencv-python | BGR 转换、matchTemplate、响应图处理 |
| numpy | 帧与模板像素数组 |
| psutil（可选） | 按进程名搜索 PID |
| Tkinter | 窗口选择、标注、设置和预览 UI |

## 14. Windows 窗口定位和截图实现

### 14.1 枚举指定 PID 的顶层窗口

PID 是进程实例 ID；重启后可能改变。一个进程可拥有多个顶层 HWND，因此不默认选择枚举结果中的第一个。

~~~python
from dataclasses import dataclass
import win32gui
import win32process


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    title: str
    class_name: str
    rect: tuple[int, int, int, int]


def list_windows_for_pid(target_pid: int) -> list[WindowInfo]:
    windows = []

    def visit(hwnd: int, _data: object) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        _thread_id, owner_pid = win32process.GetWindowThreadProcessId(hwnd)
        if owner_pid != target_pid:
            return True
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right <= left or bottom <= top:
            return True
        windows.append(WindowInfo(
            hwnd, owner_pid, win32gui.GetWindowText(hwnd).strip(),
            win32gui.GetClassName(hwnd), (left, top, right, bottom),
        ))
        return True

    win32gui.EnumWindows(visit, None)
    return windows
~~~

窗口选择界面显示标题；标题为空时显示类名和 HWND。若有多个候选，用户明确选择。采集前重新检查 IsWindow(hwnd) 和 HWND 所属 PID，防止使用已销毁或被系统复用的句柄。按进程名搜索时忽略大小写；同名多实例显示 PID 供选择。

使用 psutil 时，进程名搜索可以按名称大小写折叠后列出 PID；不应自动选择同名多实例：

~~~python
import psutil


def find_pids_by_name(executable_name: str) -> list[int]:
    wanted = executable_name.casefold()
    pids = []
    for process in psutil.process_iter(["pid", "name"]):
        try:
            name = process.info["name"] or ""
            if name.casefold() == wanted:
                pids.append(process.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return pids
~~~

### 14.2 Pillow 按 HWND 截图

首选直接按 HWND 截图，不模拟 Alt+PrintScreen，也不激活窗口：

~~~python
import cv2
import numpy as np
from PIL import ImageGrab


def capture_window_pillow(hwnd: int) -> np.ndarray:
    pil_image = ImageGrab.grab(window=hwnd).convert("RGB")
    rgb = np.asarray(pil_image)
    return np.ascontiguousarray(
        cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    )
~~~

Windows 的 Pillow window 参数要求 11.2.1 或更新版本。首启先显示截图预览，检查目标窗口、裁剪范围、颜色和分辨率。Unity/GPU 窗口的表现必须在目标程序上验证；API 可调用不等同于任意渲染路径都能捕获。

### 14.3 备用后端

屏幕区域截取示例：

~~~python
import cv2
import numpy as np
import win32gui
from PIL import ImageGrab


def capture_screen_region(hwnd: int) -> np.ndarray:
    rect = win32gui.GetWindowRect(hwnd)
    pil_image = ImageGrab.grab(bbox=rect).convert("RGB")
    return cv2.cvtColor(np.asarray(pil_image), cv2.COLOR_RGB2BGR)
~~~

整个窗口范围接近 Alt+PrintScreen。客户区截图用 GetClientRect 获取宽高，再以 ClientToScreen(hwnd, (0, 0)) 计算客户区左上角的屏幕坐标。GetWindowRect 可能包含不可见边框并受 DPI 虚拟化影响，应分别测试窗口外框和客户区。

屏幕区域后端读取桌面合成结果，因此窗口必须可见、未最小化且无遮挡。Win32 PrintWindow 可作为第三种后端；它是同步调用，必须放在采集线程中，可使用 PW_CLIENTONLY 请求客户区。目标应用可能返回黑屏或不完整内容；返回成功仍需检查预览。首版默认 Pillow，其他后端只在实际目标程序验证通过后启用。不要仅凭图像偏暗自动切换，因为黑场可能是有效画面。

若实现 PrintWindow，后端负责创建兼容内存 DC 和目标尺寸位图、执行绘制并读取位图像素；成功路径和异常路径都必须在 finally 中释放位图、内存 DC 与窗口 DC。若 GDI 资源生命周期尚未验证，就不要把该后端暴露在可选列表中。

配置中的 area=window 表示全窗口；area=client 只对经过验证且支持客户区捕获的后端开放，后端与区域不兼容时启动校验必须报错。采集器按后端名分发到明确的实现，未知后端直接报告配置错误：

~~~python
def capture(hwnd, backend):
    if backend == "pillow_window":
        return capture_window_pillow(hwnd)
    if backend == "screen_region":
        return capture_screen_region(hwnd)
    if backend == "print_window":
        return capture_window_printwindow(hwnd)
    raise ValueError(f"unsupported capture backend: {backend}")
~~~

## 15. 帧对象、最新帧缓冲和采样调度

### 15.1 帧契约

序号用来诊断丢帧；耗时和调度统一使用单调时钟，不使用系统日期时间。

~~~python
from dataclasses import dataclass
import numpy as np


@dataclass(frozen=True)
class Frame:
    sequence: int
    captured_at: float  # time.monotonic() seconds
    image: np.ndarray   # uint8、BGR；发布后只读
~~~

采样线程提交时复制图像，防止截图后端复用缓冲区。运行截图保留在内存；只有用户明确框选的模板裁剪写入磁盘。

### 15.2 最新帧缓冲

有界 FIFO 不能自动实现“新帧覆盖旧帧”。用 Condition 保护一个槽位：

~~~python
from threading import Condition


class LatestFrameBuffer:
    def __init__(self):
        self._condition = Condition()
        self._item = None
        self._closed = False
        self.dropped = 0

    def publish(self, frame):
        with self._condition:
            if self._closed:
                return False
            if self._item is not None:
                self.dropped += 1
            self._item = frame
            self._condition.notify()
            return True

    def take(self):
        with self._condition:
            self._condition.wait_for(
                lambda: self._item is not None or self._closed
            )
            if self._item is None:
                return None
            frame = self._item
            self._item = None
            return frame

    def take_nowait(self):
        with self._condition:
            frame = self._item
            self._item = None
            return frame

    def close(self):
        with self._condition:
            self._closed = True
            self._item = None
            self._condition.notify_all()
~~~

单生产者为采样线程，单消费者为识别线程。消费者取帧后开始匹配，新帧进入空槽；如果又有新帧到达，则替换槽中的待处理旧帧。关闭时丢弃待处理帧并唤醒消费者。

### 15.3 可调采样线程

间隔以整数毫秒保存，线程内部转换为秒。每轮读取最新配置；错过周期时跳过，不连续补采：

~~~python
import logging
import time

logger = logging.getLogger(__name__)


def capture_loop(hwnd, backend, interval_seconds, stop_event, mailbox):
    sequence = 0
    next_tick = time.monotonic()

    while not stop_event.is_set():
        delay = max(0.0, next_tick - time.monotonic())
        if stop_event.wait(delay):
            return

        try:
            image = capture(hwnd, backend)
            sequence += 1
            mailbox.publish(Frame(
                sequence, time.monotonic(), image.copy()
            ))
        except Exception:
            logger.exception("capture failed hwnd=%s", hwnd)

        interval = interval_seconds()  # 读取最新设置
        next_tick += interval
        now = time.monotonic()
        if next_tick <= now:
            next_tick = now + interval
~~~

截图耗时超过间隔时，实际采样间隔自然会变长；跳过错过的周期，避免随后突发采集。状态栏应显示配置间隔和实测间隔。

### 15.4 识别线程和退出

~~~python
def recognition_loop(mailbox, recognizer, result_mailbox, stop_event):
    while not stop_event.is_set():
        frame = mailbox.take()
        if frame is None:
            return
        try:
            result_mailbox.publish(recognizer.detect(frame))
        except Exception:
            logger.exception("recognition failed frame=%s", frame.sequence)
~~~

停止顺序：设置停止事件、关闭帧缓冲、分别 join 采样和识别线程、报告尚未退出的线程。不要强制杀线程。同步 PrintWindow 调用若不返回，Python 不能安全地从另一个线程终止它；这也是 Pillow 作为默认后端的原因。

识别线程不能直接操作 Tkinter 控件。它只发布结果；UI 用 root.after 定期取最新结果并更新画布，避免 UI 被匹配阻塞：

~~~python
def poll_result():
    result = result_mailbox.take_nowait()
    if result is not None:
        draw_detections(result)
    root.after(30, poll_result)

root.after(30, poll_result)
~~~

结果缓冲也只保留最新项，避免 UI 忙时叠加过期框。

## 16. 模板匹配与多目标去重

### 16.1 输入和匹配方法

输入帧与模板均为 H×W×3、uint8、BGR；模板宽高必须不大于输入帧。首版使用 TM_CCOEFF_NORMED 并保留颜色。该方法高分更相似，score 不是概率。TM_SQDIFF 系列的最佳方向是低分，阈值判断方向与 CCOEFF 相反；首版不开放任意算法切换，避免配置与比较方向错配。

模板几乎纯色、太小或纹理很少时，响应可能平坦而不稳定。标注时显示裁剪尺寸与预览，对低纹理模板给出提示。目标尺寸和窗口固定，所以首版使用单尺度；姿态变化通过同类别多模板覆盖。

### 16.2 从响应图提取多个候选

minMaxLoc 只返回单个最佳点，不能满足一张图中有多个同类目标的要求。下例筛选局部峰值，为每张模板输出所有超过类别阈值的候选框。来自不同姿态模板的结果随后统一做 NMS：

~~~python
import cv2
import numpy as np


def template_candidates(frame, template, category_id, template_id, threshold):
    frame_h, frame_w = frame.shape[:2]
    template_h, template_w = template.shape[:2]
    if template_h <= 0 or template_w <= 0:
        return []
    if template_h > frame_h or template_w > frame_w:
        return []

    scores = cv2.matchTemplate(
        frame, template, cv2.TM_CCOEFF_NORMED
    )
    local_max = cv2.dilate(scores, np.ones((3, 3), dtype=np.uint8))
    mask = (
        np.isfinite(scores)
        & (scores >= threshold)
        & (scores >= local_max - 1e-6)
    )
    ys, xs = np.where(mask)

    return [
        {
            "category_id": category_id,
            "template_id": template_id,
            "score": float(scores[y, x]),
            "bbox": (int(x), int(y), int(template_w), int(template_h)),
        }
        for x, y in zip(xs, ys)
    ]
~~~

3×3 局部峰值是首版起点。平坦平台可能产生相邻候选，NMS 会合并。模板匹配耗时随输入响应图规模和模板数量增加；先在固定分辨率下测量，再决定是否对稳定区域增加 ROI，而不是预先增加并行复杂度。

### 16.3 类内 NMS

同一对象可能被同类别多个姿态模板重复命中。NMS 按类别分组、按分数降序保留候选，并删除与已保留框 IoU 超过门槛的候选：

~~~python
def box_iou(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    left, top = max(ax, bx), max(ay, by)
    right = min(ax + aw, bx + bw)
    bottom = min(ay + ah, by + bh)
    inter = max(0, right - left) * max(0, bottom - top)
    union = aw * ah + bw * bh - inter
    return inter / union if union else 0.0


def nms(candidates, iou_threshold):
    kept = []
    category_ids = {item["category_id"] for item in candidates}
    for category_id in category_ids:
        pending = sorted(
            (x for x in candidates if x["category_id"] == category_id),
            key=lambda x: x["score"],
            reverse=True,
        )
        while pending:
            best = pending.pop(0)
            kept.append(best)
            pending = [
                x for x in pending
                if box_iou(best["bbox"], x["bbox"]) <= iou_threshold
            ]
    return sorted(kept, key=lambda x: x["score"], reverse=True)
~~~

NMS 门槛过低可能合并相邻真实目标，过高则留下重复框；用多个同类对象和多姿态模板分别校准。首版只做类内去重，不跨类别抑制。

### 16.4 结构化输出

无命中仍返回一条结果，detections 为空数组。bbox 用捕获图像像素坐标和 x、y、width、height 表示；score 是相似度，不是置信概率。frame_sequence 和采集时间可说明结果属于哪一帧及其画面年龄。

## 17. 标注 UI 和模板保存

### 17.1 Canvas 坐标映射

原图大小为 W×H，显示缩放比例为 scale，居中留白偏移为 ox、oy。鼠标 Canvas 坐标 cx、cy 映射回原图：

~~~python
x = round((cx - ox) / scale)
y = round((cy - oy) / scale)
x = min(max(x, 0), image_width - 1)
y = min(max(y, 0), image_height - 1)
~~~

拖框起点和终点分别转换后取 min/max；从原始 BGR 图像用 image[y1:y2, x1:x2] 裁剪。保存前拒绝零宽/高框，展示原图像素尺寸和裁剪预览。UI 缩放只影响显示，不能改变模板像素。

### 17.2 数据目录

类别使用稳定 ID（如 confirm_button）和可编辑显示名（如“确认按钮”）；改显示名不改变 ID。模板和清单建议如下：

~~~text
data/templates/
  categories.json
  confirm_button/
    tpl-6f0b.png
    tpl-6f0b.json
~~~

模板元数据至少记录 template_id、category_id、source_size、原图 bbox、创建时间和可选备注。模板 PNG 只存裁剪区域；默认不保存完整运行截图。程序按校验后的类别 ID 生成路径，不直接拼接未经校验的用户输入。

用户确认类别后才保存新姿态模板，不能自动把未经检查的识别结果回流成模板，避免误检污染类别。

## 18. 配置、日志和错误处理

配置使用标准库 json 解析。启动校验 PID/进程名互斥、采样间隔为正整数、截图后端有效、模板存在且阈值范围符合所选方法。只在用户保存设置时写盘，不在每帧改配置：

~~~python
import json
import os
from pathlib import Path


def save_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temp_path, path)
~~~

临时文件放在目标文件同一目录/卷。写入失败时保留旧设置并向 UI 报错；新采样间隔从下个周期生效。

错误至少包括：进程不存在、同名多 PID、没有可见顶层窗口、HWND 失效、截图失败/黑屏疑似、画面尺寸改变、模板损坏、匹配异常、线程关闭超时。日志应含时间、PID、HWND、帧序号、截图后端和异常，但不含完整截图或登录凭据。

监控指标包括实际采样间隔、采集耗时、匹配耗时、被覆盖帧数、结果画面年龄（processed_at_monotonic - captured_at_monotonic）、每类候选数/最终框数和分数范围。黑屏判断只产生提示，不自动切换后端，因为有效画面也可能很暗。

## 19. 测试和验收细节

### 单元测试
- 模拟窗口列表，验证 PID 过滤、多个 HWND、空标题和句柄失效提示。
- 最新帧缓冲发布 A 后再发布 B，消费者应拿到 B 且 dropped 为 1；关闭时等待中的消费者应醒来。
- 验证空帧、错误 dtype/通道、模板大于输入和损坏模板均有明确结果。
- 把模板粘贴到合成图像，验证输出框坐标容差；粘贴两个实例，验证多目标输出。
- 测试同类重叠框 NMS 保留高分框，不同类别重叠框不被删除。
- 测试 Canvas 缩放/偏移坐标映射和 JSON 保存、重载。
- 修改采样间隔后验证下一周期应用新值。

### 目标窗口集成测试
- 选择正确窗口并预览；关闭重启目标程序，确认旧 HWND 不再采集并要求重新选择。
- 对 Pillow、PrintWindow、屏幕区域后端检查图像尺寸、颜色、外框/客户区和黑屏状态；故意遮挡窗口验证屏幕区域的遮挡限制。
- 覆盖移动/攻击姿态、轻微背景变化、无目标画面和同类多个实例。
- 人为放慢识别，确认待处理缓冲不积压，界面结果帧序号对应最近处理帧。
- 持续运行并停止，确认 UI 响应、线程收尾可观察、模板文件可重新加载。
- 在目标电脑记录分类别 FP、FN、处理耗时和结果年龄，再确定正式阈值与采样频率。

不在没有代表性截图和目标机器测试的情况下承诺固定准确率或每秒处理帧数。

## 20. 安装运行和故障排查

运行步骤：启动程序 → 输入/搜索 PID → 选择顶层窗口 → 预览并选后端和区域 → 设置采样间隔 → 捕获初始化帧 → 手动标注并保存类别模板 → 开始识别。

| 症状 | 排查顺序 |
|---|---|
| 未找到窗口 | 核对 PID；检查目标是否有顶层窗口；重新枚举 HWND |
| 黑屏/不完整 | 检查 GPU/Unity 渲染；切换已验证后端；屏幕区域要求可见无遮挡 |
| 坐标偏移 | 核对窗口外框/客户区、DPI 与 Canvas 缩放偏移 |
| 没有匹配 | 查看最佳分数；检查模板裁剪、尺寸、颜色和目标姿态 |
| 误检太多 | 先增加相似负例，再调类别阈值、裁剪范围和 NMS |
| 结果滞后 | 检查处理耗时、模板数、丢帧计数和最新帧替换策略 |
| 模板加载失败 | 检查 PNG 解码、类别 ID 和 JSON 元数据 |


## 21. 参考资料

- [Pillow：ImageGrab module](https://pillow.readthedocs.io/en/stable/reference/ImageGrab.html) — Windows 按窗口句柄截图、按屏幕区域截图；`window` 参数从 Pillow 11.2.1 起支持。
- [Microsoft Learn：EnumWindows](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-enumwindows) — 枚举顶层窗口。
- [Microsoft Learn：GetWindowThreadProcessId](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getwindowthreadprocessid) — 查询窗口所属 PID。
- [Microsoft Learn：GetWindowRect](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getwindowrect) — 获取窗口屏幕边界；受 DPI 虚拟化影响且可能包含不可见边框。
- [Microsoft Learn：GetClientRect](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getclientrect) — 获取窗口客户区矩形。
- [Microsoft Learn：ClientToScreen](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-clienttoscreen) — 将客户区坐标转换成屏幕坐标。
- [Microsoft Learn：PrintWindow](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-printwindow) — 将窗口视觉内容绘制到指定设备上下文的同步 API。
- [OpenCV：Template Matching 教程](https://docs.opencv.org/4.x/de/da9/tutorial_template_matching.html) — 滑动匹配、响应图和匹配方法。
- [OpenCV：Template Matching with Multiple Objects](https://docs.opencv.org/4.x/d4/dc6/tutorial_py_template_matching.html) — 对响应图阈值筛选以检测多个实例。
- [OpenCV：Object Detection / matchTemplate API](https://docs.opencv.org/4.x/df/dfb/group__imgproc__object.html) — 匹配方法、参数与输入要求。
- [Python：queue 模块](https://docs.python.org/3/library/queue.html) — 线程安全队列及容量操作。
- [Python：threading 模块](https://docs.python.org/3/library/threading.html) — Condition、Event、线程等待与 join。
- [Python：time 模块](https://docs.python.org/3/library/time.html) — monotonic/perf_counter 单调计时。
- [Python：Tkinter](https://docs.python.org/3/library/tkinter.html) — GUI 事件循环和线程交互注意事项。

