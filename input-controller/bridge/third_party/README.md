# 上游源码固定信息

`bridge/third_party/` 里的内容是上游仓库的逐字节拷贝，**没有做任何本地修改**。需要的适配（线程安全、
完整键盘报告、移动超时等）都写在 `bridge/src/` 里。`MANIFEST.sha256` 记录了每个文件的 SHA-256，
`python tools/verify_third_party.py` 会校验它们，`run_all_checks.py` 每次都会运行这一步。

## HIDDriver

| 项目     | 内容                                                                                     |
| -------- | ---------------------------------------------------------------------------------------- |
| 仓库     | <https://github.com/dengqizhou30/HIDDriver>                                              |
| commit   | `4912e5d0a5f841eccc14b566181f7607a3a229e6`（2021-12-05）                                  |
| tree     | `f8c8ddfd43cd9ae235acb5a3f3639ae8591f7893`                                                |
| 文件     | 40 个，位于 `HIDDriver/`，按 git 对象的原始字节导出                                       |
| 许可证   | Apache-2.0，见 `HIDDriver/LICENSE`                                                        |
| 来源说明 | 上游 README 写明主体代码来自 <https://github.com/hedgar2017/loki-hidriver>                |

本组件用到的是 `HIDDriverLib/`（用户态库）和 `HIDDriverLibTest/`（上游测试程序）。
`HIDDriver/` 是内核驱动源码，本组件不修改它，也不在这里构建（需要 WDK）。

## nlohmann/json

| 项目   | 内容                                                                                 |
| ------ | ------------------------------------------------------------------------------------ |
| 仓库   | <https://github.com/nlohmann/json>                                                  |
| 版本   | v3.11.3                                                                              |
| commit | `9cca280a4d0ccf0c08f47a99aa71d1b0e52f8d03`                                          |
| 文件   | `nlohmann/json.hpp`（单个头文件，取自 `single_include/nlohmann/json.hpp`）和 `LICENSE.MIT` |
| 许可证 | MIT                                                                                  |

## 上游源码里影响本组件的事实

以下都来自对上述 commit 的源码阅读， bridge 的行为以此为依据：

- **鼠标报告没有滚轮。** `HIDDriver/device.c` 的报告描述符只定义了 3 个按键和 X/Y 两个相对轴（-127..127）。
- **`Mouse::moveCursor(x, y)` 不是真正的绝对坐标。** `HIDDriverLib/mouse.cpp` 里它读取 `GetCursorPos`，
  逐份发送相对位移去逼近目标，距离进入 3 像素内就返回；循环本身没有超时，速度受注册表里的指针速度设置影响。
- **`Keyboard` 只公开了 `type(keyCode)`。** 它只支持单键按下即释放。报告描述符本身支持 6 键加修饰键，
  bridge 通过受保护的 `setOutputReport` 发送完整键盘报告来实现组合键、长按和释放。
- **设备接口路径是写死的。** 鼠标是 `\\?\HID#HIDRIVER&Col02#1`，键盘是 `\\?\HID#HIDRIVER&Col04#1`。
- **`mouse.cpp` 和 `keyboard.cpp` 的注释是混合编码**（同一文件里既有 UTF-8 也有 GBK 行，都在注释里）。
  `build.cmd` 用 `/source-charset:.936` 读取它们。
- **驱动的硬件 ID 是 `root\hidriver`，服务名是 `hidriver`**，依赖 `mshidkmdf`，KMDF 1.9，使用测试证书。

## 更新上游

替换 `HIDDriver/`（或 `json.hpp`）之后重新生成校验清单：

```bash
cd bridge/third_party
find . -type f ! -name MANIFEST.sha256 | sort | xargs sha256sum | sed 's/ \*/  /' > MANIFEST.sha256
```

同时更新本文件里的 commit 和哈希，并重新运行全部检查。
