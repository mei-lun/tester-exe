"""HIDDriver 驱动部署前的只读门禁检查。

只读取系统状态并给出结论：不修改任何设置，不安装或卸载任何东西，也不发送任何输入。
在准备安装 HIDDriver 的那台机器上运行，按输出逐项处理"阻断"和"需要"。
只有显式选择 HIDDriver 后端（bridge --backend hiddriver）才需要这份检查；默认的 SendInput 后端不需要驱动。

用法：python tools/driver_preflight.py [--json]
退出码：0 没有阻断项；1 有阻断项；2 只有需要先处理的前置项。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

COMPONENT = Path(__file__).resolve().parents[1]
BRIDGE_EXE = COMPONENT / "bin" / "HIDDriverBridge.exe"
POWERSHELL_SCRIPT = Path(__file__).with_name("driver_preflight.ps1")

BLOCK = "阻断"
REQUIRE = "需要"
INFO = "信息"
OK = "通过"


def collect() -> dict[str, Any]:
    """运行 PowerShell 采集脚本并解析它输出的 JSON。"""
    completed = subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(POWERSHELL_SCRIPT),
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if not completed.stdout.strip():
        raise RuntimeError(f"采集脚本没有输出（退出码 {completed.returncode}）：{completed.stderr.strip()}")
    return json.loads(completed.stdout)


def probe_bridge() -> tuple[bool | None, str]:
    """启动 bridge 并读取握手里的 driver_connected：它等价于上游库能否打开虚拟设备。

    bridge 默认用不需要驱动的 SendInput 后端，所以这里显式选 HIDDriver 后端。
    """
    if not BRIDGE_EXE.is_file():
        return None, "HIDDriverBridge.exe 尚未构建（先运行 bridge/build.cmd）"
    sys.path.insert(0, str(COMPONENT / "src"))
    from input_controller.bridge_client import HidBridgeClient  # noqa: PLC0415  延迟导入：先保证 src 可导入
    from input_controller.exceptions import BridgeProtocolError

    client = HidBridgeClient([str(BRIDGE_EXE), "--stdio", "--backend", "hiddriver"], startup_timeout=5.0,
                             command_timeout=1.5)
    try:
        return client.start().driver_connected, ""
    except BridgeProtocolError as error:
        return None, f"无法检查 bridge：{error}"
    finally:
        client.close()


def assess(data: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    """把采集到的状态翻译成 (级别, 项目, 发现, 下一步)。"""
    rows: list[tuple[str, str, str, str]] = []

    build = int(data.get("os_build") or 0)
    rows.append((
        OK if build >= 10240 else BLOCK,
        "Windows 版本",
        f"{data.get('os_caption')} {data.get('os_version')}（build {build}，{data.get('os_architecture')}）",
        "上游只声明了 Windows 10；在这台机器上的兼容性必须实测，不能当作已验证" if build >= 10240
        else "上游面向 Windows 10，更旧的系统不在支持范围",
    ))

    rows.append((
        OK if data.get("vs_path") else BLOCK,
        "C++ 工具链",
        f"{data.get('vs_path') or '未找到 Visual Studio C++ 工具链'}",
        "" if data.get("vs_path") else "在 Visual Studio Installer 里安装“使用 C++ 的桌面开发”，否则无法构建 bridge",
    ))
    wdk = data.get("wdk_versions") or []
    rows.append((
        OK if wdk else BLOCK,
        "WDK（构建 hidriver.sys 需要）",
        "已安装：" + "、".join(wdk) if wdk else "未安装",
        "" if wdk else "在 Visual Studio Installer 里加装 Windows Driver Kit，或从装有 WDK 的机器复制驱动构建产物",
    ))

    secure_boot = data.get("secure_boot")
    rows.append((
        BLOCK if secure_boot else (OK if secure_boot is False else INFO),
        "Secure Boot",
        {True: "已开启", False: "已关闭", None: "无法读取"}[secure_boot],
        "需要在固件里关闭，之后才谈得上启用测试签名模式" if secure_boot else "",
    ))

    hvci = bool(data.get("hvci_running") or data.get("hvci_configured"))
    rows.append((
        BLOCK if hvci else OK,
        "内存完整性（HVCI）",
        "正在运行" if data.get("hvci_running") else ("已配置" if data.get("hvci_configured") else "未开启"),
        "HVCI 开启时不会加载测试签名的驱动；这是系统安全功能，是否关闭由你决定" if hvci else "",
    ))

    rows.append((
        OK if data.get("test_signing") else REQUIRE,
        "测试签名模式",
        "已开启" if data.get("test_signing") else "未开启（当前启动选项里没有 TESTSIGNING）",
        "" if data.get("test_signing") else "管理员命令行执行 bcdedit /set testsigning on，然后重启",
    ))

    rows.append((
        OK if data.get("is_admin") else REQUIRE,
        "管理员权限",
        "当前是管理员" if data.get("is_admin") else "当前不是管理员",
        "" if data.get("is_admin") else "驱动的安装和卸载必须在管理员命令行里进行；本检查脚本不需要管理员",
    ))

    driver = data.get("driver") or {}
    devices = data.get("devices") or []
    if not driver:
        driver_level, finding, action = INFO, "未安装", "门禁通过后，按 docs/driver-deployment.md 安装"
    elif driver.get("State") == "Running":
        driver_level, finding, action = OK, f"已安装并在运行（{driver.get('PathName')}）", ""
    else:
        driver_level, finding, action = REQUIRE, f"已安装但状态是 {driver.get('State')}", "检查系统事件日志里的驱动加载错误"
    rows.append((driver_level, "HIDDriver 内核驱动", finding, action))

    healthy = [device for device in devices if device.get("status") == "OK"]
    if devices and not healthy:
        rows.append((REQUIRE, "虚拟 HID 设备", f"已枚举但状态异常：{[d.get('status') for d in devices]}",
                     "在设备管理器里查看该设备的错误代码"))
    else:
        rows.append((OK if healthy else INFO, "虚拟 HID 设备",
                     "、".join(device["instance_id"] for device in healthy) if healthy else "不存在（驱动未安装）", ""))

    try:
        connected, note = probe_bridge()
    except Exception as error:  # 采集失败也要给出报告，而不是直接崩溃
        connected, note = None, f"检查时出错：{error}"
    if connected is None:
        bridge_level = BLOCK if "尚未构建" in note else INFO
    else:
        bridge_level = OK if connected else INFO
    rows.append((
        bridge_level,
        "用户态库能否打开设备",
        note or ("可以：bridge 握手报告 driver_connected=true" if connected
                 else "不可以：bridge 能启动，但找不到 HIDDriver 设备（驱动未安装或未启动）"),
        "" if connected else "这一步为“可以”是阶段 1 验收的前提",
    ))

    return rows


def display_layout(data: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    for index, screen in enumerate(data.get("screens") or []):
        rows.append((INFO, f"显示器 {index + 1}" + ("（主屏）" if screen.get("primary") else ""),
                     f"逻辑坐标 ({screen.get('x')}, {screen.get('y')})，逻辑尺寸 {screen.get('width')}×{screen.get('height')}",
                     "坐标一律按物理像素处理；多屏和缩放的 move_to 尚未验证，保持 coordinate.mode=unverified"))
    for controller in data.get("video_controllers") or []:
        if controller.get("width"):
            rows.append((INFO, "物理分辨率", f"{controller.get('name')}：{controller.get('width')}×{controller.get('height')}", ""))
    return rows


for _stream in (sys.stdout, sys.stderr):  # 固定 UTF-8 输出：被其他程序读取时不依赖系统代码页
    _stream.reconfigure(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="HIDDriver 部署前的只读门禁检查")
    parser.add_argument("--json", action="store_true", help="输出采集到的原始数据（JSON）")
    args = parser.parse_args()
    if sys.platform != "win32":
        print("阻断  Windows 版本：HIDDriver 只支持 Windows")
        return 1
    try:
        data = collect()
    except (RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"无法采集系统状态：{error}")
        return 1
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    rows = assess(data)
    for level, topic, finding, action in rows:
        print(f"{level}  {topic}")
        print(f"      {finding}")
        if action:
            print(f"      → {action}")
    print("\n显示布局（仅供参考）")
    for _, topic, finding, _ in display_layout(data):
        print(f"      {topic}：{finding}")

    levels = {row[0] for row in rows}
    if BLOCK in levels:
        print("\n结论：存在阻断项，先处理上面标为“阻断”的条目。")
        return 1
    if REQUIRE in levels:
        print("\n结论：没有阻断项，但有需要先处理的前置条件（标为“需要”）。")
        return 2
    print("\n结论：门禁通过，可以进入驱动安装。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
