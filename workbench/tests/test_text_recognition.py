from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pytest

from screenshot_recognition.config import default_config
from screenshot_recognition.service import RecognitionService
from screenshot_recognition.template_store import TemplateStore
from screenshot_recognition.text_recognition import (
    TextRecognizer, TextRule, TextRuleStore, TextScope, TextWord, installed_languages, read_words,
)


SCOPE = TextScope("game", "client", "print_window")


def rule(**kwargs):
    return replace(TextRule("ocr_123456abcdef", "地图名", "森林关卡", "zh-Hans-CN", SCOPE, (320, 200),
                            (20, 10, 200, 150)), **kwargs)


def test_same_region_scanned_once_and_words_use_screenshot_coordinates():
    calls = []

    def read(image, language):
        calls.append((image.shape, language))
        return ((TextWord("森林", (1, 2, 10, 7)), TextWord("关卡", (12, 2, 14, 7))),
                (TextWord("森林关卡", (55, 34, 24, 9)),),
                (TextWord("黑森林关卡", (55, 80, 44, 9)),))

    display = rule(id="ocr_123456abcdea", label="只读取", expected="")
    reads, detections = TextRecognizer((rule(), display), read).detect(np.zeros((200, 320, 3), np.uint8))
    assert calls == [((150, 200, 3), "zh-Hans-CN")]
    assert [d.bbox for d in detections] == [(21, 12, 25, 7), (75, 44, 24, 9)]
    assert {d.recognized_text for d in detections} == {"森林关卡"}
    assert [item.matched for item in reads] == [True, True, False, False, False, False]
    assert detections[0].to_dict()["source"] == "ocr"


def test_rules_persist_edit_and_delete_and_validate_region(tmp_path):
    store = TextRuleStore(tmp_path / "text_annotations.json")
    assert store.load() == ()
    store.save(rule())
    store.save(rule(label="地图名 · 森林"))
    assert store.load() == (rule(label="地图名 · 森林"),)
    with pytest.raises(ValueError, match="超出"):
        store.save(rule(region=(20, 10, 500, 999)))
    assert len(store.load()) == 1
    store.delete(rule().id)
    assert store.load() == ()


def test_only_rules_for_current_capture_resolution_are_processed():
    alternate = rule(id="ocr_123456abcdea", size=(600, 400))
    recognizer = TextRecognizer((rule(), alternate), lambda *_: ((TextWord("森林关卡", (5, 5, 20, 20)),),))
    _, detections = recognizer.detect(np.zeros((400, 600, 3), np.uint8))
    assert [d.category_id for d in detections] == [alternate.id]
    with pytest.raises(ValueError, match="没有对应尺寸"):
        recognizer.detect(np.zeros((40, 60, 3), np.uint8))


def test_ocr_only_live_result_can_be_used_by_state_machine(tmp_path):
    image = np.zeros((200, 320, 3), np.uint8)
    image[10, 20] = 255
    service = RecognitionService(default_config(), TemplateStore(tmp_path / "templates"))
    service.text_recognizer = TextRecognizer((rule(),), lambda *_: ((TextWord("森林关卡", (5, 5, 20, 20)),),))
    service.start()
    try:
        assert service.submit_frame(image)
        until = monotonic() + 3
        while monotonic() < until:
            update = service.take_update()
            if update:
                break
            sleep(.01)
        else:
            pytest.fail("OCR 识别结果没有发布")
        assert update.text_error is None
        assert update.text_reads[0].text == "森林关卡"
        assert update.result.detections[0].category_id == rule().id
    finally:
        service.stop()


@pytest.mark.parametrize(("text", "language", "font"), [
    ("Player ID 12345", "en-US", "arial.ttf"),
    ("森林关卡", "zh-Hans-CN", "msyh.ttc"),
])
def test_local_windows_ocr_reads_generated_image(text, language, font):
    from screenshot_recognition.text_recognition import normalized

    pytest.importorskip("winrt.windows.media.ocr")
    if language not in installed_languages():
        pytest.skip(f"Windows OCR language pack {language} is missing")
    font_path = Path("C:/Windows/Fonts") / font
    if not font_path.is_file():
        pytest.skip(f"Font {font} is missing")
    image = Image.new("RGB", (600, 96), "white")
    ImageDraw.Draw(image).text((30, 15), text, font=ImageFont.truetype(str(font_path), 45), fill="black")
    # Production OCR also runs away from the Tk / pywin32 STA thread.
    with ThreadPoolExecutor(max_workers=1) as pool:
        lines = pool.submit(read_words, np.asarray(image)[:, :, ::-1], language).result(timeout=10)
    assert ["".join(normalized(word.text) for word in line) for line in lines] == [normalized(text)]
    assert all(0 <= word.box[0] < 600 and 0 <= word.box[1] < 96 for line in lines for word in line)
