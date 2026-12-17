"""命令行工具共用：按显示宽度对齐的文本表格（中文等全角字符占两列）。"""
from __future__ import annotations

import unicodedata


def display_width(text: str) -> int:
    """字符串在等宽终端里占的列数：东亚全角字符算 2，其余算 1。"""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)


def pad(text: str, width: int, *, left: bool = False) -> str:
    """把文本补空格到指定列数；left=True 时左对齐，否则右对齐（适合数字）。"""
    fill = " " * max(0, width - display_width(text))
    return text + fill if left else fill + text


def print_table(title: str, headers: list[str], rows: list[list[str]], *, left_columns: tuple[int, ...] = (0,)) -> None:
    """打印一张对齐的表格。left_columns 里的列左对齐，其余右对齐。"""
    widths = [display_width(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], display_width(cell))
    print()
    print(title)
    print("  ".join(pad(header, widths[index], left=index in left_columns) for index, header in enumerate(headers)))
    for row in rows:
        print("  ".join(pad(cell, widths[index], left=index in left_columns) for index, cell in enumerate(row)))


def percent(numerator: int, denominator: int) -> str:
    return f"{numerator / denominator * 100:.1f}%" if denominator else "-"
