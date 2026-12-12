"""校验 bridge/third_party 下的文件与固定时的上游内容逐字节一致。

MANIFEST.sha256 记录了每个上游文件的 SHA-256；任何改动（包括换行符转换）都会让校验失败。
上游源码不做任何本地修改，需要的适配都写在 bridge/src 里。目录下的 README.md 是本组件的说明，
不参与校验。

用法：python tools/verify_third_party.py
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

THIRD_PARTY = Path(__file__).resolve().parents[1] / "bridge" / "third_party"
MANIFEST = THIRD_PARTY / "MANIFEST.sha256"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


for _stream in (sys.stdout, sys.stderr):  # 固定 UTF-8 输出：被其他程序读取时不依赖系统代码页
    _stream.reconfigure(encoding="utf-8")


def main() -> int:
    if not MANIFEST.is_file():
        print(f"找不到校验清单：{MANIFEST}")
        return 1
    failures: list[str] = []
    listed: set[Path] = set()
    checked = 0
    for number, line in enumerate(MANIFEST.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        expected, _, relative = line.partition("  ")
        path = THIRD_PARTY / relative.strip()
        listed.add(path)
        if not path.is_file():
            failures.append(f"第 {number} 行：文件不存在 {relative.strip()}")
        elif digest(path) != expected:
            failures.append(f"第 {number} 行：内容已被改动 {relative.strip()}")
        checked += 1
    for path in sorted(THIRD_PARTY.rglob("*")):
        if path.is_file() and path.name not in ("MANIFEST.sha256", "README.md") and path not in listed:
            failures.append(f"清单之外的文件：{path.relative_to(THIRD_PARTY)}")

    if failures:
        print(f"校验失败（检查了 {checked} 个文件）：")
        for failure in failures:
            print(f"  {failure}")
        return 1
    print(f"{checked} 个文件与固定时的上游内容一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
