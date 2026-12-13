"""模板库：类别、模板裁剪和元数据的持久化。

存储层只负责读写文件，不做识别。目录结构::

    templates/
      categories.json            类别清单：稳定 ID、显示名、启用状态、可选阈值
      confirm_button/
        tpl-6f0b.png             用户确认后保存的模板；只选了对象时带透明通道（透明 = 不属于对象）
        tpl-6f0b.json            模板元数据
        tpl-6f0b.source.png      可选：来源整图（storage.save_source_screenshots）

类别目录名和模板文件名都由程序生成；用户输入的类别 ID 必须通过校验才会被用作目录名。
清单文件先写临时文件再原子替换，中断不会留下损坏的清单。
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .matcher import FLAT_TEMPLATE_STD, MIN_MASK_PIXELS, Template, validate_mask
from .models import Bbox, validate_image

logger = logging.getLogger(__name__)

CATEGORIES_FILE = "categories.json"
LIBRARY_VERSION = 1
CATEGORY_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MIN_TEMPLATE_SIDE = 8
LOW_TEXTURE_STD = 2.0


class TemplateStoreError(RuntimeError):
    """模板库操作失败：输入不合法、文件损坏或读写失败。"""


@dataclass(frozen=True)
class TemplateProblem:
    """启动校验发现的一个问题文件。"""

    path: str
    reason: str

    def __str__(self) -> str:
        return f"{self.path}: {self.reason}"


@dataclass(frozen=True)
class Category:
    id: str
    name: str
    enabled: bool = True
    threshold: float | None = None  # None 表示使用全局默认阈值
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Category":
        if not isinstance(data, dict):
            raise TemplateStoreError("类别记录必须是 JSON 对象")
        unknown = set(data) - {"id", "name", "enabled", "threshold", "created_at"}
        if unknown:
            raise TemplateStoreError(f"类别记录含有未知字段: {sorted(unknown)}")
        category_id = data.get("id")
        name = data.get("name")
        if not isinstance(category_id, str) or not CATEGORY_ID_PATTERN.match(category_id):
            raise TemplateStoreError(f"类别 ID 不合法: {category_id!r}")
        if not isinstance(name, str) or not name.strip():
            raise TemplateStoreError(f"类别 {category_id} 的显示名为空")
        enabled = data.get("enabled", True)
        if not isinstance(enabled, bool):
            raise TemplateStoreError(f"类别 {category_id} 的 enabled 必须是布尔值")
        threshold = data.get("threshold")
        if threshold is not None and (
            isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1
        ):
            raise TemplateStoreError(f"类别 {category_id} 的阈值必须是 [0, 1] 内的数字或 null")
        created_at = data.get("created_at", "")
        if not isinstance(created_at, str):
            raise TemplateStoreError(f"类别 {category_id} 的 created_at 必须是字符串")
        return cls(
            id=category_id,
            name=name.strip(),
            enabled=enabled,
            threshold=None if threshold is None else float(threshold),
            created_at=created_at,
        )


@dataclass(frozen=True)
class TemplateRecord:
    template_id: str
    category_id: str
    width: int
    height: int
    image_file: str
    source_size: tuple[int, int]  # 来源画面的 (width, height)
    bbox: Bbox  # 在来源画面中的裁剪框
    created_at: str
    note: str = ""
    source_image_file: str | None = None
    masked: bool = False  # 模板图片带透明通道：只有不透明的像素属于对象

    @property
    def image_path(self) -> Path:
        return self.directory / self.image_file

    directory: Path = field(default_factory=Path)  # 由 TemplateStore 填充

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "category_id": self.category_id,
            "image": self.image_file,
            "width": self.width,
            "height": self.height,
            "source_size": [self.source_size[0], self.source_size[1]],
            "bbox": [self.bbox[0], self.bbox[1], self.bbox[2], self.bbox[3]],
            "created_at": self.created_at,
            "note": self.note,
            "source_image": self.source_image_file,
            "masked": self.masked,
        }


@dataclass(frozen=True)
class Library:
    """一次加载的结果：可用于匹配的模板、发现的问题和被停用的模板数量。"""

    templates: tuple[Template, ...] = ()
    problems: tuple[TemplateProblem, ...] = ()
    disabled_count: int = 0
    records: tuple[TemplateRecord, ...] = ()
    categories: tuple[Category, ...] = ()

    @property
    def ok(self) -> bool:
        """没有问题文件且至少有一张可用模板。"""
        return not self.problems and bool(self.templates)


def save_json_atomic(path: Path, data: Any) -> None:
    """先写同目录下的临时文件，再原子替换目标文件。

    写入失败时目标文件保持原样，临时文件会被清理。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        raise TemplateStoreError(f"文件不存在: {path}") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise TemplateStoreError(f"无法读取 JSON {path}: {exc}") from exc


def _write_png_atomic(path: Path, image: np.ndarray) -> None:
    """用 imencode + tofile 写 PNG：cv2.imwrite 处理不了含非 ASCII 字符的路径。"""
    ok, encoded = cv2.imencode(".png", image)
    if not ok:
        raise TemplateStoreError(f"PNG 编码失败: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    encoded.tofile(temp_path)
    os.replace(temp_path, path)


def _decode_png(data: np.ndarray) -> np.ndarray:
    image = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
    if image is None:
        return None
    if image.ndim == 2:  # 单通道的图片按 BGR 处理，和以前用 IMREAD_COLOR 读出来的结果一致
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    return image


def read_png(path: Path) -> np.ndarray:
    """读出 BGR 图像；文件不存在、无法解码或不是三通道图像时抛 TemplateStoreError。

    带透明通道的模板图片在这里丢掉透明通道（界面显示缩略图用）；匹配用的掩膜用 read_template_png 取。
    """
    if not path.is_file():
        raise TemplateStoreError(f"图片文件不存在: {path}")
    try:
        data = np.fromfile(path, dtype=np.uint8)
    except OSError as exc:
        raise TemplateStoreError(f"无法读取图片 {path}: {exc}") from exc
    if data.size == 0:
        raise TemplateStoreError(f"图片为空: {path}")
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if image is None:
        raise TemplateStoreError(f"图片无法解码（文件可能已损坏）: {path}")
    return image


def read_template_png(path: Path) -> tuple[np.ndarray, np.ndarray | None]:
    """读出模板图片：返回 (BGR 图像, 掩膜)。没有透明通道时掩膜为 None，透明通道里 0 表示不属于对象。"""
    if not path.is_file():
        raise TemplateStoreError(f"图片文件不存在: {path}")
    try:
        data = np.fromfile(path, dtype=np.uint8)
    except OSError as exc:
        raise TemplateStoreError(f"无法读取图片 {path}: {exc}") from exc
    if data.size == 0:
        raise TemplateStoreError(f"图片为空: {path}")
    image = _decode_png(data)
    if image is None:
        raise TemplateStoreError(f"图片无法解码（文件可能已损坏）: {path}")
    if image.ndim != 3 or image.shape[2] not in (3, 4):
        raise TemplateStoreError(f"模板图片必须是 BGR 或 BGRA，实际 {image.shape[1:]}: {path}")
    if image.shape[2] == 3:
        return image, None
    return np.ascontiguousarray(image[..., :3]), image[..., 3] > 0


def validate_category_id(category_id: str) -> str:
    """校验用户提供的类别 ID；它会成为目录名，所以只接受小写字母、数字、下划线和连字符。"""
    if not CATEGORY_ID_PATTERN.match(category_id):
        raise TemplateStoreError(
            f"类别 ID 不合法: {category_id!r}；只能使用小写字母、数字、下划线和连字符，"
            "以字母或数字开头，最长 64 个字符"
        )
    return category_id


def template_quality(crop: np.ndarray, mask: np.ndarray | None = None) -> list[str]:
    """保存前给出的提示：过小、近似纯色或纹理很少的模板匹配结果可能不稳定。

    给出 mask 时只看对象像素。
    """
    warnings: list[str] = []
    height, width = crop.shape[:2]
    if min(height, width) < MIN_TEMPLATE_SIDE:
        warnings.append(f"尺寸过小（{width}x{height}）")
    visible = crop if mask is None else crop[mask]
    std = float(visible.std())
    if std < FLAT_TEMPLATE_STD:
        warnings.append("近似纯色，不会有有效的匹配结果")
    elif std < LOW_TEXTURE_STD:
        warnings.append("纹理很少，匹配结果可能不稳定")
    return warnings


def validate_bbox(bbox: Bbox, source_size: tuple[int, int]) -> None:
    x, y, width, height = bbox
    if width <= 0 or height <= 0:
        raise TemplateStoreError(f"裁剪框的宽高必须大于 0: {bbox}")
    if x < 0 or y < 0 or x + width > source_size[0] or y + height > source_size[1]:
        raise TemplateStoreError(f"裁剪框 {bbox} 超出来源画面 {source_size}")


def _now() -> str:
    # 带微秒：同一秒内连续保存的模板也能按创建先后排序（ISO 字符串可直接按字典序比较）。
    return datetime.now().astimezone().isoformat(timespec="microseconds")


class TemplateStore:
    """本地模板库。所有写入都先落到临时文件再原子替换。"""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.categories_path = self.root / CATEGORIES_FILE

    # ---------- 类别 ----------

    def list_categories(self) -> list[Category]:
        if not self.categories_path.exists():
            return []
        data = _read_json(self.categories_path)
        if not isinstance(data, dict) or not isinstance(data.get("categories"), list):
            raise TemplateStoreError(f"类别清单格式不正确: {self.categories_path}")
        categories = [Category.from_dict(item) for item in data["categories"]]
        ids = [category.id for category in categories]
        if len(ids) != len(set(ids)):
            raise TemplateStoreError("类别清单中存在重复的类别 ID")
        return categories

    def _save_categories(self, categories: list[Category]) -> None:
        save_json_atomic(
            self.categories_path,
            {"version": LIBRARY_VERSION, "categories": [c.to_dict() for c in categories]},
        )

    def _get_category(self, category_id: str) -> Category:
        for category in self.list_categories():
            if category.id == category_id:
                return category
        raise TemplateStoreError(f"类别不存在: {category_id}")

    def _update_category(self, category_id: str, **changes) -> Category:
        categories = self.list_categories()
        updated = []
        for category in categories:
            if category.id == category_id:
                from dataclasses import replace

                category = replace(category, **changes)
            updated.append(category)
        self._save_categories(updated)
        return self._get_category(category_id)

    def create_category(
        self, name: str, *, category_id: str | None = None, threshold: float | None = None
    ) -> Category:
        """新建类别。显示名必填；ID 可由用户指定，不指定时由程序生成。"""
        if not isinstance(name, str) or not name.strip():
            raise TemplateStoreError("类别显示名不能为空")
        categories = self.list_categories()
        existing = {category.id for category in categories}
        if category_id is None:
            category_id = f"cat-{secrets.token_hex(3)}"
            while category_id in existing:
                category_id = f"cat-{secrets.token_hex(3)}"
        else:
            validate_category_id(category_id)
            if category_id in existing:
                raise TemplateStoreError(f"类别 ID 已存在: {category_id}")
        if threshold is not None and not 0 <= threshold <= 1:
            raise TemplateStoreError("类别阈值必须在 [0, 1] 内")
        category = Category(
            id=category_id,
            name=name.strip(),
            enabled=True,
            threshold=threshold,
            created_at=_now(),
        )
        self._save_categories(categories + [category])
        return category

    def rename_category(self, category_id: str, new_name: str) -> Category:
        """改显示名不改变 ID，因此已有模板的引用不受影响。"""
        if not isinstance(new_name, str) or not new_name.strip():
            raise TemplateStoreError("类别显示名不能为空")
        self._get_category(category_id)
        return self._update_category(category_id, name=new_name.strip())

    def set_category_enabled(self, category_id: str, enabled: bool) -> Category:
        self._get_category(category_id)
        return self._update_category(category_id, enabled=bool(enabled))

    def set_category_threshold(self, category_id: str, threshold: float | None) -> Category:
        self._get_category(category_id)
        if threshold is not None and (
            isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1
        ):
            raise TemplateStoreError("类别阈值必须是 [0, 1] 内的数字")
        return self._update_category(category_id, threshold=None if threshold is None else float(threshold))

    def delete_category(self, category_id: str) -> None:
        """删除类别及其全部模板文件。调用方必须先让用户确认。"""
        self._get_category(category_id)
        directory = self.category_dir(category_id)
        if directory.exists():
            shutil.rmtree(directory)
        categories = [c for c in self.list_categories() if c.id != category_id]
        self._save_categories(categories)

    def category_dir(self, category_id: str) -> Path:
        # 只有通过校验的 ID 才会被用作目录名。
        validate_category_id(category_id)
        return self.root / category_id

    # ---------- 模板 ----------

    def add_template(
        self,
        crop: np.ndarray,
        category_id: str,
        *,
        source_size: tuple[int, int],
        bbox: Bbox,
        note: str = "",
        source_image: np.ndarray | None = None,
        mask: np.ndarray | None = None,
    ) -> TemplateRecord:
        """保存用户确认的裁剪、元数据和可选的来源整图。

        mask 给出时只把它的 True 部分（对象本身）当作模板：图片存成带透明通道的 PNG。
        选中的像素几乎铺满整张图时也一样带着（一个实心的矩形按钮就是这样）：哪些像素属于对象，
        以选区为准，模板管理里也如实标成“仅对象”。不给 mask 的才是矩形模板。
        """
        validate_image(crop, what="模板裁剪")
        category = self._get_category(category_id)
        height, width = crop.shape[:2]
        if (width, height) != (bbox[2], bbox[3]):
            raise TemplateStoreError(
                f"裁剪尺寸 {width}x{height} 与裁剪框 {bbox} 不一致"
            )
        validate_bbox(bbox, source_size)
        if source_image is not None:
            source_height, source_width = validate_image(source_image, what="来源画面")
            if (source_width, source_height) != tuple(source_size):
                raise TemplateStoreError("来源画面尺寸与 source_size 不一致")
        masked = mask is not None
        if mask is not None:
            try:
                mask = validate_mask(mask, crop, what="模板掩膜")
            except ValueError as exc:
                raise TemplateStoreError(str(exc)) from exc

        template_id = self._new_template_id()
        directory = self.category_dir(category_id)
        # 元数据是扫描时的依据，所以最后落盘；中途失败只会留下没有元数据的孤儿文件。
        if masked:
            stored = cv2.cvtColor(np.ascontiguousarray(crop), cv2.COLOR_BGR2BGRA)
            stored[..., 3] = mask.astype(np.uint8) * 255
            _write_png_atomic(directory / f"{template_id}.png", stored)
        else:
            _write_png_atomic(directory / f"{template_id}.png", crop)
        source_image_file = None
        if source_image is not None:
            source_image_file = f"{template_id}.source.png"
            _write_png_atomic(directory / source_image_file, source_image)
        record = TemplateRecord(
            template_id=template_id,
            category_id=category.id,
            width=width,
            height=height,
            image_file=f"{template_id}.png",
            source_size=(int(source_size[0]), int(source_size[1])),
            bbox=(int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])),
            created_at=_now(),
            note=note or "",
            source_image_file=source_image_file,
            masked=masked,
            directory=directory,
        )
        save_json_atomic(directory / f"{template_id}.json", record.to_dict())
        return record

    def _new_template_id(self) -> str:
        existing = {record.template_id for record in self.list_templates()}
        template_id = f"tpl-{secrets.token_hex(3)}"
        while template_id in existing:
            template_id = f"tpl-{secrets.token_hex(3)}"
        return template_id

    def list_templates(self, category_id: str | None = None) -> list[TemplateRecord]:
        """列出已登记的模板记录（不读图片，不做完整校验）。"""
        records: list[TemplateRecord] = []
        if not self.root.exists():
            return records
        for directory in sorted(path for path in self.root.iterdir() if path.is_dir()):
            if category_id is not None and directory.name != category_id:
                continue
            for meta_path in sorted(directory.glob("tpl-*.json")):
                try:
                    records.append(self._read_record(directory, meta_path))
                except TemplateStoreError as exc:
                    logger.debug("跳过无法解析的模板元数据: %s", exc)
        return records

    def _read_record(self, directory: Path, meta_path: Path) -> TemplateRecord:
        data = _read_json(meta_path)
        required = {"template_id", "category_id", "image", "width", "height", "source_size", "bbox", "created_at"}
        if not isinstance(data, dict) or not required <= set(data):
            raise TemplateStoreError(f"{meta_path}: 缺少必需字段 {sorted(required - set(data))}")
        try:
            width, height = int(data["width"]), int(data["height"])
            source_size = (int(data["source_size"][0]), int(data["source_size"][1]))
            bbox = (int(data["bbox"][0]), int(data["bbox"][1]), int(data["bbox"][2]), int(data["bbox"][3]))
        except (TypeError, ValueError, IndexError, KeyError) as exc:
            raise TemplateStoreError(f"{meta_path}: 字段格式不正确 ({exc})") from exc
        if not isinstance(data["image"], str) or "/" in data["image"] or "\\" in data["image"]:
            raise TemplateStoreError(f"{meta_path}: image 必须是不含路径分隔符的文件名")
        masked = data.get("masked", False)  # 旧版本的元数据没有这个字段，都是矩形模板
        if not isinstance(masked, bool):
            raise TemplateStoreError(f"{meta_path}: masked 必须是布尔值")
        if data["template_id"] != meta_path.stem:
            raise TemplateStoreError(f"{meta_path}: template_id 与文件名不一致")
        return TemplateRecord(
            template_id=str(data["template_id"]),
            category_id=str(data["category_id"]),
            width=width,
            height=height,
            image_file=data["image"],
            source_size=source_size,
            bbox=bbox,
            created_at=str(data["created_at"]),
            note=str(data.get("note", "")),
            source_image_file=data.get("source_image"),
            masked=masked,
            directory=directory,
        )

    def delete_template(self, template_id: str) -> None:
        """删除模板的图片、元数据和来源整图。调用方必须先让用户确认。"""
        records = [record for record in self.list_templates() if record.template_id == template_id]
        if not records:
            raise TemplateStoreError(f"模板不存在: {template_id}")
        for record in records:
            for path in (record.image_path, record.directory / f"{record.template_id}.json"):
                if path.exists():
                    path.unlink()
            if record.source_image_file:
                source_path = record.directory / record.source_image_file
                if source_path.exists():
                    source_path.unlink()
            directory = record.directory
            if directory.exists() and not any(directory.iterdir()):
                directory.rmdir()

    def load_image(self, record: TemplateRecord) -> np.ndarray:
        """模板的 BGR 图像（不带掩膜，界面显示用）。"""
        return read_png(record.image_path)

    def load_masked_image(self, record: TemplateRecord) -> tuple[np.ndarray, np.ndarray | None]:
        """模板的 BGR 图像和掩膜（透明通道），矩形模板的掩膜为 None。"""
        return read_template_png(record.image_path)

    def _ordered_metadata(self, directory: Path) -> list[Path]:
        """目录下的 JSON 文件，按模板创建时间排序（同一秒内按 ID），顺序稳定且符合保存顺序。

        无法解析的文件排在最后，由调用方报告问题。
        """
        entries: list[tuple[tuple[str, str], Path]] = []
        for path in directory.glob("*.json"):
            key = ("\uffff", path.stem)
            try:
                data = _read_json(path)
                if isinstance(data, dict) and isinstance(data.get("created_at"), str):
                    key = (data["created_at"], path.stem)
            except TemplateStoreError:
                pass
            entries.append((key, path))
        return [path for _key, path in sorted(entries)]

    # ---------- 启动校验 ----------

    def load(
        self, *, default_threshold: float, expected_size: tuple[int, int] | None = None
    ) -> Library:
        """扫描模板库并校验每个文件，组装出可直接用于匹配的模板列表。

        损坏、缺失、类别无效或大于画面的模板不会进入结果，而是列入 problems。
        类别清单本身损坏时抛 TemplateStoreError。
        """
        categories = self.list_categories()
        by_id = {category.id: category for category in categories}
        problems: list[TemplateProblem] = []
        templates: list[Template] = []
        records: list[TemplateRecord] = []
        disabled = 0

        # 先按类别清单的顺序，再是不属于任何类别的目录（手工放入或删除中断留下的文件）。
        known = {category.id for category in categories}
        orphan_dirs = []
        if self.root.exists():
            orphan_dirs = sorted(
                path for path in self.root.iterdir() if path.is_dir() and path.name not in known
            )
        for directory in [self.root / category.id for category in categories] + orphan_dirs:
            if not directory.is_dir():
                continue
            for meta_path in self._ordered_metadata(directory):
                if not meta_path.stem.startswith("tpl-"):
                    problems.append(TemplateProblem(str(meta_path), "不是模板元数据文件"))
                    continue
                try:
                    record = self._read_record(directory, meta_path)
                except TemplateStoreError as exc:
                    problems.append(TemplateProblem(str(meta_path), str(exc)))
                    continue
                records.append(record)
                category = by_id.get(record.category_id)
                if category is None:
                    problems.append(TemplateProblem(str(meta_path), f"类别无效: {record.category_id}"))
                    continue
                if record.category_id != directory.name:
                    problems.append(TemplateProblem(str(meta_path), "模板没有放在它所属类别的目录里"))
                    continue
                if not category.enabled:
                    disabled += 1
                    continue
                if record.image_path != directory / f"{record.template_id}.png":
                    problems.append(TemplateProblem(str(meta_path), "image 文件名不符合约定"))
                    continue
                try:
                    image, mask = self.load_masked_image(record)
                    validate_image(image, what="模板")
                    if mask is not None and mask.shape != image.shape[:2]:
                        raise TemplateStoreError("透明通道的尺寸和图片不一致")
                    if mask is not None and record.masked != (int(mask.sum()) >= MIN_MASK_PIXELS):
                        raise TemplateStoreError(
                            "元数据里的 masked 与图片的透明通道不一致"
                            + ("" if record.masked else f"（透明像素只有 {int(mask.sum())} 个）")
                        )
                except (TemplateStoreError, ValueError) as exc:
                    problems.append(TemplateProblem(str(record.image_path), str(exc)))
                    continue
                image_height, image_width = image.shape[:2]
                if (image_width, image_height) != (record.width, record.height):
                    problems.append(
                        TemplateProblem(
                            str(record.image_path),
                            f"图片尺寸 {image_width}x{image_height} 与元数据 {record.width}x{record.height} 不符",
                        )
                    )
                    continue
                if record.width <= 0 or record.height <= 0:
                    problems.append(TemplateProblem(str(meta_path), "裁剪为空"))
                    continue
                try:
                    validate_bbox(record.bbox, record.source_size)
                except TemplateStoreError as exc:
                    problems.append(TemplateProblem(str(meta_path), str(exc)))
                    continue
                if expected_size and (record.width > expected_size[0] or record.height > expected_size[1]):
                    problems.append(
                        TemplateProblem(
                            str(record.image_path),
                            f"模板 {record.width}x{record.height} 大于预期画面 {expected_size[0]}x{expected_size[1]}",
                        )
                    )
                    continue
                templates.append(
                    Template(
                        template_id=record.template_id,
                        category_id=category.id,
                        category_name=category.name,
                        image=image,
                        threshold=category.threshold if category.threshold is not None else default_threshold,
                        mask=None if mask is None or not record.masked else np.ascontiguousarray(mask),
                    )
                )

        return Library(
            templates=tuple(templates),
            problems=tuple(problems),
            disabled_count=disabled,
            records=tuple(records),
            categories=tuple(categories),
        )
