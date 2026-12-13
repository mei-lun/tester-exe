"""模板库：类别与模板的持久化、原子写入、重启后复用和启动校验。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from screenshot_recognition import template_store as ts
from screenshot_recognition.template_store import TemplateStore, TemplateStoreError, template_quality


def crop(value: int, width: int = 12, height: int = 10) -> np.ndarray:
    image = np.full((height, width, 3), value, dtype=np.uint8)
    image[:, :, 1] = np.arange(width, dtype=np.uint8) * 3  # 加一点纹理
    return image


@pytest.fixture
def store(tmp_path) -> TemplateStore:
    return TemplateStore(tmp_path / "templates")


class TestCategory:
    def test_create_with_generated_id(self, store):
        category = store.create_category("确认按钮")
        assert category.id.startswith("cat-") and category.enabled and category.threshold is None
        assert category.name == "确认按钮"
        assert category.created_at
        assert store.list_categories() == [category]

    def test_create_with_user_id_and_threshold(self, store):
        category = store.create_category("敌人", category_id="enemy", threshold=0.9)
        assert (category.id, category.threshold) == ("enemy", 0.9)

    @pytest.mark.parametrize("bad_id", ["../escape", "Confirm", "", "a b", "确认", "_x", "a/b", "a\\b", "x" * 65])
    def test_invalid_category_id_is_rejected(self, store, bad_id):
        with pytest.raises(TemplateStoreError):
            store.create_category("x", category_id=bad_id)

    def test_valid_ids(self, store):
        # 自动生成的 ID 带连字符（cat-xxxxxx），必须能通过同一套校验，否则重启后读不回来。
        for category_id in ["confirm_button", "e1", "a" * 64, "cat_2_b", "cat-ae5884"]:
            store.create_category("n", category_id=category_id)
        assert len(store.list_categories()) == 5

    def test_duplicate_id_and_blank_name_rejected(self, store):
        store.create_category("敌人", category_id="enemy")
        with pytest.raises(TemplateStoreError):
            store.create_category("另一个", category_id="enemy")
        with pytest.raises(TemplateStoreError):
            store.create_category("   ")

    def test_invalid_category_directory_name_is_never_built(self, store):
        with pytest.raises(TemplateStoreError):
            store.category_dir("../outside")

    def test_rename_keeps_id_and_templates(self, store):
        store.create_category("敌人", category_id="enemy")
        store.add_template(crop(1), "enemy", source_size=(100, 100), bbox=(0, 0, 12, 10))
        store.rename_category("enemy", " 敌方单位 ")
        library = store.load(default_threshold=0.86)
        assert library.categories[0].name == "敌方单位"
        assert library.templates[0].category_id == "enemy"
        assert library.templates[0].category_name == "敌方单位"

    def test_rename_blank_name_rejected(self, store):
        store.create_category("敌人", category_id="enemy")
        with pytest.raises(TemplateStoreError):
            store.rename_category("enemy", "")
        assert store.list_categories()[0].name == "敌人"

    def test_enable_and_threshold(self, store):
        store.create_category("敌人", category_id="enemy")
        assert store.set_category_enabled("enemy", False).enabled is False
        assert store.set_category_threshold("enemy", 0.93).threshold == 0.93
        assert store.set_category_threshold("enemy", None).threshold is None
        for bad in (1.5, -0.1, True, "0.9"):
            with pytest.raises(TemplateStoreError):
                store.set_category_threshold("enemy", bad)

    def test_unknown_category_rejected(self, store):
        for call in (
            lambda: store.rename_category("nope", "x"),
            lambda: store.set_category_enabled("nope", False),
            lambda: store.set_category_threshold("nope", 0.5),
            lambda: store.delete_category("nope"),
        ):
            with pytest.raises(TemplateStoreError):
                call()

    def test_ids_are_unique_even_for_rapid_creation(self, store):
        ids = {store.create_category("c").id for _ in range(200)}
        assert len(ids) == 200


class TestTemplate:
    def test_add_and_reload_after_restart(self, store, tmp_path):
        store.create_category("确认按钮", category_id="confirm_button")
        pixels = crop(7, 24, 18)
        record = store.add_template(
            pixels, "confirm_button", source_size=(640, 480), bbox=(100, 200, 24, 18), note="主按钮"
        )
        assert record.template_id.startswith("tpl-") and (record.width, record.height) == (24, 18)
        assert record.image_path == tmp_path / "templates" / "confirm_button" / f"{record.template_id}.png"
        assert record.image_path.exists()

        reopened = TemplateStore(tmp_path / "templates")  # 模拟重启后的新实例
        records = reopened.list_templates()
        assert len(records) == 1 and records[0].template_id == record.template_id
        assert np.array_equal(reopened.load_image(records[0]), pixels), "模板像素应逐像素一致"
        assert records[0].note == "主按钮"
        assert records[0].bbox == (100, 200, 24, 18)
        assert records[0].source_size == (640, 480)

    def test_library_layout_matches_spec(self, store, tmp_path):
        store.create_category("确认按钮", category_id="confirm_button")
        record = store.add_template(crop(3), "confirm_button", source_size=(100, 100), bbox=(0, 0, 12, 10))
        root = tmp_path / "templates"
        assert sorted(p.name for p in root.iterdir()) == ["categories.json", "confirm_button"]
        assert sorted(p.name for p in (root / "confirm_button").iterdir()) == [
            f"{record.template_id}.json",
            f"{record.template_id}.png",
        ]
        data = json.loads((root / "categories.json").read_text(encoding="utf-8"))
        assert data["version"] == 1 and data["categories"][0]["id"] == "confirm_button"
        meta = json.loads((root / "confirm_button" / f"{record.template_id}.json").read_text(encoding="utf-8"))
        assert set(meta) >= {"template_id", "category_id", "source_size", "bbox", "created_at", "note", "image"}

    def test_one_category_many_templates_and_many_categories(self, store):
        store.create_category("敌人", category_id="enemy")
        store.create_category("英雄", category_id="hero")
        for index in range(3):
            store.add_template(crop(index), "enemy", source_size=(100, 100), bbox=(index, 0, 12, 10))
        store.add_template(crop(9), "hero", source_size=(100, 100), bbox=(0, 0, 12, 10))
        assert len(store.list_templates("enemy")) == 3
        assert len(store.list_templates("hero")) == 1
        assert len(store.list_templates()) == 4
        library = store.load(default_threshold=0.86)
        assert len(library.templates) == 4 and library.problems == ()
        assert len({t.template_id for t in library.templates}) == 4

    def test_add_rejects_unknown_category_and_bad_boxes(self, store):
        with pytest.raises(TemplateStoreError):
            store.add_template(crop(1), "missing", source_size=(100, 100), bbox=(0, 0, 12, 10))
        store.create_category("x", category_id="x")
        for bbox in [(0, 0, 11, 10), (0, 0, 0, 10), (95, 0, 12, 10), (0, 95, 12, 10), (-1, 0, 12, 10)]:
            with pytest.raises(TemplateStoreError):
                store.add_template(crop(1), "x", source_size=(100, 100), bbox=bbox)
        with pytest.raises(ValueError):
            store.add_template(np.zeros((5, 5), np.uint8), "x", source_size=(100, 100), bbox=(0, 0, 5, 5))
        assert store.list_templates() == []

    def test_source_screenshot_only_saved_when_requested(self, store):
        store.create_category("x", category_id="x")
        source = np.full((100, 100, 3), 200, np.uint8)
        plain = store.add_template(crop(1), "x", source_size=(100, 100), bbox=(0, 0, 12, 10))
        with_source = store.add_template(
            crop(2), "x", source_size=(100, 100), bbox=(20, 0, 12, 10), source_image=source
        )
        assert not (store.category_dir("x") / f"{plain.template_id}.source.png").exists()
        assert (store.category_dir("x") / f"{with_source.template_id}.source.png").exists()
        record = [r for r in store.list_templates() if r.template_id == with_source.template_id][0]
        assert record.source_image_file == f"{with_source.template_id}.source.png"
        assert store.load(default_threshold=0.86).problems == ()

    def test_source_image_must_match_source_size(self, store):
        store.create_category("x", category_id="x")
        with pytest.raises(TemplateStoreError):
            store.add_template(
                crop(1), "x", source_size=(100, 100), bbox=(0, 0, 12, 10),
                source_image=np.zeros((50, 60, 3), np.uint8),
            )

    def test_delete_template(self, store):
        store.create_category("x", category_id="x")
        first = store.add_template(crop(1), "x", source_size=(100, 100), bbox=(0, 0, 12, 10))
        second = store.add_template(crop(2), "x", source_size=(100, 100), bbox=(20, 0, 12, 10))
        store.delete_template(first.template_id)
        assert [r.template_id for r in store.list_templates()] == [second.template_id]
        assert not first.image_path.exists()
        with pytest.raises(TemplateStoreError):
            store.delete_template(first.template_id)

    def test_delete_category_removes_its_files_and_keeps_others(self, store):
        store.create_category("x", category_id="x")
        store.create_category("y", category_id="y")
        store.add_template(crop(1), "x", source_size=(100, 100), bbox=(0, 0, 12, 10))
        kept = store.add_template(crop(2), "y", source_size=(100, 100), bbox=(0, 0, 12, 10))
        store.delete_category("x")
        assert [c.id for c in store.list_categories()] == ["y"]
        assert not store.category_dir("x").exists()
        assert [r.template_id for r in store.list_templates()] == [kept.template_id]


class TestLoadProblems:
    def setup_library(self, store) -> Path:
        store.create_category("x", category_id="x")
        record = store.add_template(crop(1), "x", source_size=(100, 100), bbox=(0, 0, 12, 10))
        return store.category_dir("x") / f"{record.template_id}.json"

    def reasons(self, store) -> list[str]:
        return [problem.reason for problem in store.load(default_threshold=0.86).problems]

    def test_missing_image(self, store):
        meta = self.setup_library(store)
        meta.with_suffix(".png").unlink()
        assert any("不存在" in r for r in self.reasons(store))

    def test_corrupt_image(self, store):
        meta = self.setup_library(store)
        meta.with_suffix(".png").write_bytes(b"not a png at all")
        assert any("解码" in r for r in self.reasons(store))

    def test_corrupt_metadata(self, store):
        meta = self.setup_library(store)
        meta.write_text("{ not json", encoding="utf-8")
        assert store.load(default_threshold=0.86).problems
        assert store.load(default_threshold=0.86).templates == ()

    def test_metadata_missing_fields(self, store):
        meta = self.setup_library(store)
        meta.write_text(json.dumps({"template_id": meta.stem}), encoding="utf-8")
        assert any("缺少必需字段" in r for r in self.reasons(store))

    def test_template_of_unknown_category(self, store):
        meta = self.setup_library(store)
        data = json.loads(meta.read_text(encoding="utf-8"))
        data["category_id"] = "ghost"
        meta.write_text(json.dumps(data), encoding="utf-8")
        assert any("类别无效" in r for r in self.reasons(store))

    def test_image_size_disagrees_with_metadata(self, store):
        meta = self.setup_library(store)
        data = json.loads(meta.read_text(encoding="utf-8"))
        data["width"] = 99
        meta.write_text(json.dumps(data), encoding="utf-8")
        assert any("尺寸" in r for r in self.reasons(store))

    def test_template_larger_than_expected_frame(self, store):
        store.create_category("x", category_id="x")
        store.add_template(crop(1, 200, 150), "x", source_size=(1280, 720), bbox=(0, 0, 200, 150))
        library = store.load(default_threshold=0.86, expected_size=(1280, 720))
        assert library.ok
        library = store.load(default_threshold=0.86, expected_size=(160, 720))
        assert not library.ok and library.templates == ()
        assert any("大于预期画面" in p.reason for p in library.problems)

    def test_stray_json_file_is_reported(self, store):
        self.setup_library(store)
        (store.category_dir("x") / "notes.json").write_text("{}", encoding="utf-8")
        assert any("不是模板元数据" in r for r in self.reasons(store))

    def test_disabled_category_is_excluded_and_counted(self, store):
        store.create_category("x", category_id="x")
        store.create_category("y", category_id="y")
        store.add_template(crop(1), "x", source_size=(100, 100), bbox=(0, 0, 12, 10))
        store.add_template(crop(2), "y", source_size=(100, 100), bbox=(0, 0, 12, 10))
        store.set_category_enabled("x", False)
        library = store.load(default_threshold=0.86)
        assert [t.category_id for t in library.templates] == ["y"]
        assert library.disabled_count == 1 and library.problems == ()

    def test_corrupt_category_list_is_an_error(self, store):
        store.root.mkdir(parents=True)
        store.categories_path.write_text("{ broken", encoding="utf-8")
        with pytest.raises(TemplateStoreError):
            store.load(default_threshold=0.86)

    def test_wrong_shapes_in_category_list_are_errors(self, store):
        store.root.mkdir(parents=True)
        for payload in ([], {"categories": {}}, {"categories": [{"id": "Bad ID", "name": "x"}]},
                        {"categories": [{"id": "a", "name": "x"}, {"id": "a", "name": "y"}]},
                        {"categories": [{"id": "a", "name": "x", "enabled": "yes"}]},
                        {"categories": [{"id": "a", "name": "x", "threshold": 7}]}):
            store.categories_path.write_text(json.dumps(payload), encoding="utf-8")
            with pytest.raises(TemplateStoreError):
                store.load(default_threshold=0.86)

    def test_empty_library_loads_cleanly(self, store):
        library = store.load(default_threshold=0.86)
        assert library.templates == () and library.problems == () and not library.ok


class TestThresholdsAndFiles:
    def test_threshold_resolution(self, store):
        store.create_category("a", category_id="a", threshold=0.91)
        store.create_category("b", category_id="b")
        for category in ("a", "b"):
            store.add_template(crop(1), category, source_size=(100, 100), bbox=(0, 0, 12, 10))
            store.add_template(crop(2), category, source_size=(100, 100), bbox=(20, 0, 12, 10))
        thresholds = {t.category_id: t.threshold for t in store.load(default_threshold=0.86).templates}
        assert thresholds == {"a": 0.91, "b": 0.86}

    def test_no_temp_files_left_behind(self, store):
        store.create_category("x", category_id="x")
        store.add_template(crop(1), "x", source_size=(100, 100), bbox=(0, 0, 12, 10))
        store.rename_category("x", "y")
        assert not list(store.root.rglob("*.tmp"))

    def test_non_ascii_directory(self, tmp_path):
        store = TemplateStore(tmp_path / "模板库" / "templates")
        store.create_category("敌人", category_id="enemy")
        record = store.add_template(crop(5, 40, 30), "enemy", source_size=(100, 100), bbox=(0, 0, 40, 30))
        assert np.array_equal(store.load_image(record), crop(5, 40, 30))
        assert store.load(default_threshold=0.86).ok

    def test_read_png_reports_missing_and_empty(self, tmp_path):
        with pytest.raises(TemplateStoreError):
            ts.read_png(tmp_path / "missing.png")
        (tmp_path / "empty.png").write_bytes(b"")
        with pytest.raises(TemplateStoreError):
            ts.read_png(tmp_path / "empty.png")


def test_template_quality_warnings():
    assert template_quality(np.zeros((40, 40, 3), np.uint8)) == ["近似纯色，不会有有效的匹配结果"]
    almost_flat = np.full((40, 40, 3), 100, np.int16) + np.random.default_rng(0).integers(-1, 2, (40, 40, 3))
    assert template_quality(almost_flat.astype(np.uint8)) == ["纹理很少，匹配结果可能不稳定"]
    assert template_quality(np.zeros((4, 40, 3), np.uint8)) == [
        "尺寸过小（40x4）", "近似纯色，不会有有效的匹配结果",
    ]
    rng = np.random.default_rng(1)
    assert template_quality(rng.integers(0, 255, (40, 40, 3), dtype=np.uint8)) == []


def test_save_json_atomic_replaces_content(tmp_path):
    path = tmp_path / "data" / "x.json"
    ts.save_json_atomic(path, {"a": 1})
    ts.save_json_atomic(path, {"b": "中文"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"b": "中文"}
    assert not list(tmp_path.rglob("*.tmp"))


def test_save_json_atomic_keeps_old_file_when_write_fails(tmp_path):
    path = tmp_path / "x.json"
    ts.save_json_atomic(path, {"a": 1})
    with pytest.raises(TypeError):
        ts.save_json_atomic(path, {"a": object()})  # 无法序列化
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}, "写入失败时保留旧内容"
    assert not list(tmp_path.rglob("*.tmp")), "失败后不残留临时文件"


def test_valid_category_id_check(tmp_path):
    assert ts.validate_category_id("ok_id_1") == "ok_id_1"
