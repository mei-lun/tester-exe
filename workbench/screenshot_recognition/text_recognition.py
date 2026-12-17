"""本机文字识别、标注规则和截图坐标映射。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import re
import unicodedata

import cv2

from .models import Bbox, Detection
from .template_store import save_json_atomic


@dataclass(frozen=True)
class TextScope:
    process: str
    area: str
    backend: str


@dataclass(frozen=True)
class TextRule:
    id: str
    label: str
    expected: str
    language: str
    scope: TextScope
    size: tuple[int, int]
    region: Bbox

    @classmethod
    def from_dict(cls, raw):
        scope = TextScope(**raw["scope"])
        if any(not isinstance(value, str) or not value.strip() for value in asdict(scope).values()):
            raise ValueError("文字标注的进程或捕获范围无效")
        size, region = tuple(raw["size"]), tuple(raw["region"])
        if len(size) != 2 or len(region) != 4 or any(type(n) is not int for n in (*size, *region)):
            raise ValueError("文字标注的截图尺寸或选区无效")
        x, y, w, h = region
        if min(x, y) < 0 or min(w, h) < 2 or x + w > size[0] or y + h > size[1]:
            raise ValueError("文字选区超出截图")
        text = [raw[key] for key in ("id", "label", "expected", "language")]
        if any(not isinstance(value, str) or len(value) > 256 for value in text):
            raise ValueError("文字标注字段无效，最多支持 256 个字符")
        if not re.fullmatch(r"ocr_[a-f0-9]{12}", text[0]) or not text[1].strip() or not text[3].strip():
            raise ValueError("文字标注的 ID、名称或语言无效")
        return cls(*text, scope, size, region)


class TextRuleStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> tuple[TextRule, ...]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return ()
        try:
            if raw["version"] != 1 or not isinstance(raw["rules"], list):
                raise ValueError("不支持的文字标注配置")
            rules = tuple(TextRule.from_dict(item) for item in raw["rules"])
            if len({rule.id for rule in rules}) != len(rules):
                raise ValueError("文字标注 ID 重复")
            return rules
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"文字标注文件无效。{error}") from error

    def save(self, rule: TextRule):
        rule = TextRule.from_dict(asdict(rule))
        rules = {item.id: item for item in self.load()}
        rules[rule.id] = rule
        self._write(rules.values())

    def delete(self, rule_id: str):
        self._write(rule for rule in self.load() if rule.id != rule_id)

    def _write(self, rules):
        save_json_atomic(self.path, {"version": 1, "rules": [asdict(rule) for rule in rules]})


@dataclass(frozen=True)
class TextWord:
    text: str
    box: Bbox


@dataclass(frozen=True)
class TextRead:
    label: str
    text: str
    box: Bbox
    matched: bool


def installed_languages() -> tuple[str, ...]:
    try:
        from winrt.windows.media.ocr import OcrEngine
    except ImportError as error:
        raise RuntimeError("缺少 Windows OCR 组件。请通过 start.cmd 补装工作台依赖。") from error
    return tuple(item.language_tag for item in OcrEngine.available_recognizer_languages)


def read_words(image, language: str) -> tuple[tuple[TextWord, ...], ...]:
    """使用 WinRT OCR，返回区域内原始像素坐标。应在后台线程调用。"""
    try:
        from winrt import runtime
        from winrt.windows.globalization import Language
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import Buffer
    except ImportError as error:
        raise RuntimeError("缺少 Windows OCR 组件。请通过 start.cmd 补装工作台依赖。") from error
    runtime.init_apartment(runtime.MTA)
    try:
        engine = OcrEngine.try_create_from_language(Language(language))
        if engine is None:
            raise RuntimeError(f"Windows 未安装 {language} 的文字识别语言包")
        height, width = image.shape[:2]
        limit = min(OcrEngine.max_image_dimension, 3000)
        scale = min(2.0 if height < 120 else 1.0, limit / max(width, height))
        scaled_w, scaled_h = max(2, round(width * scale)), max(2, round(height * scale))
        if (scaled_w, scaled_h) != (width, height):
            image = cv2.resize(image, (scaled_w, scaled_h), interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA)
        pixels = cv2.cvtColor(image, cv2.COLOR_BGR2BGRA).tobytes()
        buffer = Buffer(len(pixels))
        buffer.length = len(pixels)
        memoryview(buffer)[:] = pixels

        async def run(bitmap):
            return await engine.recognize_async(bitmap)

        with SoftwareBitmap(BitmapPixelFormat.BGRA8, scaled_w, scaled_h, BitmapAlphaMode.IGNORE) as bitmap:
            bitmap.copy_from_buffer(buffer)
            result = asyncio.run(run(bitmap))
        lines = []
        for line in result.lines:
            words = []
            for word in line.words:
                box = word.bounding_rect
                left = max(0, math.floor(box.x * width / scaled_w))
                top = max(0, math.floor(box.y * height / scaled_h))
                right = min(width, math.ceil((box.x + box.width) * width / scaled_w))
                bottom = min(height, math.ceil((box.y + box.height) * height / scaled_h))
                if right > left and bottom > top:
                    words.append(TextWord(word.text, (left, top, right - left, bottom - top)))
            if words:
                lines.append(tuple(words))
        return tuple(lines)
    finally:
        runtime.uninit_apartment()


def normalized(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def shown_text(words):
    text = ""
    previous = ""
    for word in words:
        current = word.text
        if text and not any("\u3400" <= char <= "\u9fff" for char in (previous[-1:] or " ", current[:1] or " ")):
            text += " "
        text += current
        previous = current
    return text


def spanning_box(words, left, top):
    x = min(word.box[0] for word in words)
    y = min(word.box[1] for word in words)
    right = max(word.box[0] + word.box[2] for word in words)
    bottom = max(word.box[1] + word.box[3] for word in words)
    return x + left, y + top, right - x, bottom - y


def matches(line, expected):
    """匹配连续 OCR 词，保留屏幕上相同名字的多个独立实例。"""
    wanted = normalized(expected)
    if not wanted:
        return
    for i in range(len(line)):
        value = ""
        for j in range(i, len(line)):
            value += normalized(line[j].text)
            if value == wanted:
                yield line[i:j + 1]
                break
            if not wanted.startswith(value):
                break


class TextRecognizer:
    def __init__(self, rules, reader=read_words):
        self.rules = tuple(rules)
        self.reader = reader

    def detect(self, image):
        size = (image.shape[1], image.shape[0])
        reads, detections = [], []
        batches = {}
        active = [rule for rule in self.rules if rule.size == size]
        if self.rules and not active:
            raise ValueError(f"当前截图为 {size[0]}×{size[1]}，没有对应尺寸的文字标注。请按当前尺寸重新框选。")
        for rule in active:
            x, y, w, h = rule.region
            key = rule.region, rule.language
            if key not in batches:
                batches[key] = self.reader(image[y:y + h, x:x + w], rule.language)
            for line in batches[key]:
                found = tuple(matches(line, rule.expected))
                reads.append(TextRead(rule.label, shown_text(line), spanning_box(line, x, y), bool(found)))
                for words in found:
                    text = shown_text(words)
                    box = spanning_box(words, x, y)
                    detections.append(Detection(rule.id, rule.label, 1.0, box, rule.id, text))
        return tuple(reads), tuple(detections)
