"""pytest 公共夹具。"""
from __future__ import annotations

import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
TARGET_TOOL = ROOT / "tools" / "synthetic_target.py"

# 测试和工具共用 tools/synthetic_scene.py 里的合成场景生成器。
sys.path.insert(0, str(ROOT / "tools"))


@dataclass
class TargetProcess:
    """一个正在运行的合成目标窗口。"""

    process: subprocess.Popen
    pid: int
    hwnd: int


@pytest.fixture(scope="session")
def synthetic_target():
    """启动合成目标窗口的上下文管理器工厂，退出时保证进程被结束。"""
    running: list[subprocess.Popen] = []

    @contextmanager
    def start(*args: str, timeout: float = 20.0) -> Iterator[TargetProcess]:
        process = subprocess.Popen(
            # lifetime 是兜底：测试进程被强制中断时夹具来不及清理，窗口到点自己退出。
            [sys.executable, str(TARGET_TOOL), "--static", "--interval", "100000", "--lifetime", "240", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        running.append(process)
        deadline = time.monotonic() + timeout
        output: list[str] = []
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError(f"合成目标窗口没有在限定时间内就绪；输出: {''.join(output)}")
            line = process.stdout.readline()
            if not line:
                raise RuntimeError(
                    f"合成目标窗口启动失败（没有输出 READY 行就退出了）；输出: {''.join(output)}"
                )
            output.append(line)
            if line.startswith("READY"):
                break
        info = dict(kv.split("=") for kv in line.split()[1:])
        try:
            yield TargetProcess(process, int(info["pid"]), int(info["hwnd"]))
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    yield start

    for process in running:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
