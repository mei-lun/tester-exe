"""一键验收：第三方源码校验 → C++ 构建与单元测试 → Python 测试 → HIDDriver 驱动门禁预检。

前四步任何一步失败都以非零码退出。最后的驱动预检只报告现状，不计入结果：
它只针对可选的 HIDDriver 后端，默认的 SendInput 后端不需要驱动，在没有安装驱动的机器上报“需要处理”是预期的。

这里的一切都不发送真实输入。真实输入的验收另由 tools/acceptance_driver.py 在有人盯着桌面时进行。

用法：python tools/run_all_checks.py [--skip-build] [--skip-cpp] [--skip-python]
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[1]
TOOLS = COMPONENT / "tools"
BRIDGE = COMPONENT / "bridge"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Step:
    def __init__(self, name: str) -> None:
        self.name = name
        self.ok = False
        self.summary = ""
        self.seconds = 0.0
        self.output = ""


def run(step: Step, command: list[str], *, cwd: Path | None = None, timeout: float = 900) -> Step:
    started = time.monotonic()
    # 子进程（尤其是 Python）固定用 UTF-8 输出，这样在这里解码不会依赖系统代码页。
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    completed = subprocess.run(
        command, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=NO_WINDOW, env=environment,
    )
    step.seconds = time.monotonic() - started
    step.output = (completed.stdout or "") + (completed.stderr or "")
    step.ok = completed.returncode == 0
    return step


def show(step: Step) -> None:
    mark = "通过" if step.ok else "失败"
    print(f"[{mark}] {step.name}" + (f"：{step.summary}" if step.summary else "") + f"（{step.seconds:.1f} 秒）")
    if not step.ok:
        tail = step.output.strip().splitlines()[-25:]
        for line in tail:
            print("    " + line)


for _stream in (sys.stdout, sys.stderr):  # 固定 UTF-8 输出：被其他程序读取时不依赖系统代码页
    _stream.reconfigure(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="输入控制组件的一键验收")
    parser.add_argument("--skip-build", action="store_true", help="不重新构建 C++（使用已有产物）")
    parser.add_argument("--skip-cpp", action="store_true", help="不构建也不运行 C++ 测试")
    parser.add_argument("--skip-python", action="store_true", help="不运行 Python 测试")
    args = parser.parse_args()
    results: list[Step] = []

    print("== 1/4 第三方源码校验 ==")
    step = run(Step("第三方源码校验"), [sys.executable, str(TOOLS / "verify_third_party.py")], timeout=60)
    step.summary = step.output.strip().splitlines()[-1] if step.output.strip() else ""
    results.append(step)
    show(step)

    if not args.skip_cpp:
        print("\n== 2/4 C++ 构建与单元测试 ==")
        if not args.skip_build:
            step = run(Step("C++ 构建"), ["cmd.exe", "/c", str(BRIDGE / "build.cmd"), "all"])
            results.append(step)
            show(step)
            if not step.ok:
                return finish(results)
        step = run(Step("C++ 单元测试"), [str(BRIDGE / "build" / "tests" / "hidbridge_tests.exe")], timeout=300)
        match = re.search(r"(\d+) checks, (\d+) failures", step.output)
        if match:
            step.summary = f"{match.group(1)} 项检查，{match.group(2)} 项失败"
        results.append(step)
        show(step)

    if not args.skip_python:
        print("\n== 3/4 Python 测试（假 bridge + 真实 bridge，不需要驱动）==")
        step = Step("Python 测试")
        try:
            run(step, [sys.executable, "-m", "pytest", "-c", str(COMPONENT / "pyproject.toml"),
                       str(COMPONENT / "tests"), "-p", "no:cacheprovider", "--tb=short"], timeout=900)
        # 项目配置里已经有一个 -q；再加一个会让 pytest 连总结行都不输出。
        except subprocess.TimeoutExpired:
            step.output = "Python 测试超时。"
        if "No module named pytest" in step.output:
            step.summary = "当前解释器没有 pytest：python -m pip install pytest，或使用组件的 .venv"
        else:
            match = re.search(r"(\d+) passed\b", step.output)
            if match:
                step.summary = f"{match.group(1)} 个测试"
        results.append(step)
        show(step)

    print("\n== 4/4 HIDDriver 驱动门禁预检（只读；只报告现状，不计入结果。默认的 SendInput 后端不需要驱动）==")
    step = run(Step("驱动门禁预检"), [sys.executable, str(TOOLS / "driver_preflight.py")], timeout=300)
    print(step.output.rstrip())

    return finish(results)


def finish(results: list[Step]) -> int:
    print("\n== 汇总 ==")
    for step in results:
        print(f"  {'通过' if step.ok else '失败'}  {step.name}" + (f"：{step.summary}" if step.summary else ""))
    failed = [step for step in results if not step.ok]
    print("\n验收结论：" + ("全部通过。" if not failed else f"{len(failed)} 项失败，见上面的输出。"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
