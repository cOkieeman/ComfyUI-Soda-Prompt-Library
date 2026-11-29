import json
import logging
import os
import shutil
import struct
import threading
import uuid
from datetime import datetime
from pathlib import Path
from time import perf_counter

from .library import COLLECTION_SOURCE, collection_source, read_json

CATEGORIES = {
    "杂志封面/平面设计": "editorial",
    "极简壁纸/留白": "wallpaper",
    "高定穿搭/服饰": "outfit",
    "氛围实景/光影": "scene",
    "姿势/镜头构图": "pose",
    "其他灵感": "misc",
}
TARGET_MODELS = ("all", "anima", "moss", "krea2")
log = logging.getLogger(__name__)
_write_lock = threading.Lock()


def _directories(config, source):
    directory = Path(source["directory"]).resolve()
    previews = Path(source["preview_directory"]).resolve()
    if (
        directory.name != "library"
        or previews.name != "previews"
        or directory.parent != previews.parent
    ):
        raise ValueError("收藏源必须使用同一个专用目录下的 library 和 previews")
    for other in config["json_sources"]:
        if other is source:
            continue
        if other["id"] == COLLECTION_SOURCE:
            raise ValueError("收藏源配置重复")
        other_library = Path(other["directory"]).resolve()
        other_previews = Path(other.get("preview_directory", other_library / "previews")).resolve()
        if any(
            writable.is_relative_to(existing) or existing.is_relative_to(writable)
            for writable in (directory, previews)
            for existing in (other_library, other_previews)
        ):
            raise ValueError("收藏目录与现有数据源重叠")
    return directory, previews


def _append_entry(preview, family_path, preview_path, data):
    json_tmp = family_path.with_suffix(f".{preview_path.stem}.tmp")
    webp_tmp = preview_path.with_suffix(".webp.tmp")
    preview_published = False
    try:
        with webp_tmp.open("xb") as file:
            preview.save(file, format="WEBP", quality=85)
        with json_tmp.open("x", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(webp_tmp, preview_path)
        preview_published = True
        os.replace(json_tmp, family_path)
    except Exception:
        if preview_published:
            preview_path.unlink(missing_ok=True)
        raise
    finally:
        webp_tmp.unlink(missing_ok=True)
        json_tmp.unlink(missing_ok=True)


def _image_hash(image):
    import hashlib

    rgb = image.convert("RGB")
    width, height = rgb.size
    payload = struct.pack(">II", width, height) + rgb.tobytes()
    return hashlib.sha256(payload).hexdigest()


def _prompt_hash(prompt_text):
    import hashlib

    return hashlib.sha256(prompt_text.strip().encode("utf-8")).hexdigest()


def _read_family(path, family=None, category=None):
    data = (
        read_json(path)
        if path.exists()
        else {"schema": 1, "family": family, "label": category, "entries": []}
    )
    if (
        not isinstance(data, dict)
        or type(data.get("schema")) is not int
        or data["schema"] != 1
        or not isinstance(data.get("family"), str)
        or not isinstance(data.get("label"), str)
        or not isinstance(data.get("entries"), list)
    ):
        raise ValueError(f"{path.name} 格式不符，原文件已保留")
    if family is not None and data["family"] != family:
        raise ValueError(f"{path.name} 格式不符，原文件已保留")
    if category is not None and data["label"] != category:
        raise ValueError(f"{path.name} 格式不符，原文件已保留")
    return data


def _write_json_transaction(payloads):
    """Atomically replace one or more family files, restoring all on failure."""
    temporary = {}
    backups = {}
    committed = []
    token = uuid.uuid4().hex
    try:
        for path, data in payloads.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{token}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary[path] = tmp
        for path, tmp in temporary.items():
            backup = path.with_name(f".{path.name}.{token}.bak")
            if path.exists():
                shutil.copy2(path, backup)
                backups[path] = backup
            os.replace(tmp, path)
            committed.append(path)
    except Exception:
        for path in reversed(committed):
            backup = backups.get(path)
            if backup is not None and backup.exists():
                shutil.copy2(backup, path)
            else:
                path.unlink(missing_ok=True)
        for path, backup in backups.items():
            if backup.exists() and path not in committed:
                shutil.copy2(backup, path)
        raise
    finally:
        for path in temporary.values():
            path.unlink(missing_ok=True)
        for backup in backups.values():
            backup.unlink(missing_ok=True)


def _models(target_model):
    models = TARGET_MODELS[1:] if target_model == "all" else (target_model,)
    return dict.fromkeys(models, "verified")


def save_collection(library, image, prompt_text, title, category, target_model):
    from PIL import Image

    if not prompt_text.strip():
        raise ValueError("提示词为空")
    if category not in CATEGORIES or target_model not in TARGET_MODELS:
        raise ValueError("收藏分类或目标模型无效")
    if image.width < 1 or image.height < 1:
        raise ValueError("图片尺寸无效")

    canonical_prompt = prompt_text.strip()
    slug = CATEGORIES[category]
    family = f"collected/{slug}"
    preview_height = max(1, round(image.height * 512 / image.width))
    preview = image.convert("RGB").resize((512, preview_height), Image.Resampling.LANCZOS)
    models = _models(target_model)
    image_hash = _image_hash(image)
    prompt_hash = _prompt_hash(canonical_prompt)

    with _write_lock:
        config = library.config()
        source = collection_source(config)
        if (
            source is None
            or source.get("kind", "content") != "content"
            or not source.get("preview_directory")
        ):
            raise ValueError("缺少有效的独立收藏源，请检查 config.json")
        directory, previews = _directories(config, source)
        directory.mkdir(parents=True, exist_ok=True)
        previews.mkdir(parents=True, exist_ok=True)

        family_path = directory / f"{slug}.json"
        now = datetime.now()
        title = title.strip() or f"{category} {now:%Y-%m-%d %H:%M:%S}"

        families = {}
        duplicate = None
        for path in sorted(directory.glob("*.json")):
            existing = _read_family(path)
            families[path] = existing
            for entry in existing["entries"]:
                if isinstance(entry, dict) and (
                    entry.get("image_sha256") == image_hash
                    and entry.get("prompt_sha256") == prompt_hash
                ):
                    duplicate = (path, existing, entry)
                    break
            if duplicate:
                break

        if duplicate:
            old_path, old_data, entry = duplicate
            entry_id = entry["id"]
            updated = dict(entry)
            updated.update(
                title=title,
                models=models,
                image_sha256=image_hash,
                prompt_sha256=prompt_hash,
                ver=1,
            )
            old_data["entries"] = [item for item in old_data["entries"] if item is not entry]
            if old_path == family_path:
                old_data["entries"].append(updated)
                _write_json_transaction({old_path: old_data})
            else:
                new_data = _read_family(family_path, family, category)
                new_data["entries"].append(updated)
                _write_json_transaction({old_path: old_data, family_path: new_data})
            start = perf_counter()
            try:
                indexed = library.refresh_collection(source, f"{COLLECTION_SOURCE}:{entry_id}")
            except OSError:
                log.exception("收藏更新已写入，索引刷新失败")
                indexed = False
            if indexed:
                log.info("Soda 收藏源索引刷新 %.1f ms", (perf_counter() - start) * 1000)
            return entry_id, indexed, True

        entry_id = f"collected_{now:%Y%m%d_%H%M%S_%f}_{uuid.uuid4().hex[:8]}"
        preview_path = previews / f"{entry_id}.webp"
        data = _read_family(family_path, family, category)
        data["entries"].append(
            {
                "id": entry_id,
                "title": title,
                "text": prompt_text,
                "preview": preview_path.name,
                "models": models,
                "image_sha256": image_hash,
                "prompt_sha256": prompt_hash,
                "ver": 1,
            }
        )
        _append_entry(preview, family_path, preview_path, data)
        start = perf_counter()
        try:
            indexed = library.refresh_collection(source, f"{COLLECTION_SOURCE}:{entry_id}")
        except OSError:
            log.exception("收藏条目已写入，索引刷新失败")
            indexed = False
        if indexed:
            log.info("Soda 收藏源索引刷新 %.1f ms", (perf_counter() - start) * 1000)
        return entry_id, indexed, False
