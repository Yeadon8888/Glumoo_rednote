"""Resolve one ordered set of six visual references for a Glumoo creation."""
import hashlib
import json
import logging
from itertools import chain
from functools import lru_cache
from pathlib import Path

from backend.services.glumoo_reference_library import GlumooReferenceLibrary
from backend.services.reference_ranking import ranked_keys, score_photo
from backend.utils.image_compressor import compress_image

ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def style_examples():
    frontend = ROOT / "frontend"
    asset_root = frontend / "public"
    if not asset_root.is_dir():
        asset_root = frontend / "dist"
    examples = json.loads((frontend / "src" / "styleExamples.json").read_text())
    entries = {}
    for style, rows in examples.items():
        for row in rows:
            key = hashlib.sha256(row["url"].encode()).hexdigest()
            path = asset_root / row["image"].lstrip("/")
            entries[key] = (path, {"reason": row["caption"], "styles": [int(style.split("_")[1])],
                                   "group": key, "example": True})
    return entries


def library_files():
    files = {key: path for key, (path, _) in style_examples().items() if path.is_file()}
    library = GlumooReferenceLibrary()
    try:
        candidates = library.library_candidates()
    except OSError:
        logger.warning("参考库暂时无法读取，使用随版本发布的风格示例", exc_info=True)
        return files
    for path in candidates:
        key = hashlib.sha256(str(path.relative_to(library.history_root)).encode()).hexdigest()
        files[key] = path
    return files


def _read_reference(path):
    from PIL import Image
    with Image.open(path) as image:
        image.verify()
    return compress_image(path.read_bytes(), max_size_kb=450)


def reference_bytes(ids):
    files = library_files()
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 6
            or any(not isinstance(key, str) or key not in files for key in ids)
            or len(set(ids)) != len(ids)):
        return []
    try:
        return [_read_reference(files[key]) for key in ids]
    except (OSError, ValueError):
        return []


@lru_cache(maxsize=1)
def feature_index():
    path = ROOT / "backend" / "prompts" / "glumoo_reference_features.json"
    return json.loads(path.read_text())


@lru_cache(maxsize=1)
def _metadata():
    return {**feature_index(), **{k: entry for k, (_, entry) in style_examples().items()}}


def _basis(entry, number):
    if number is None:
        return "风格示例" if entry.get("example") else "审核库参考"
    if number not in entry["styles"]:
        return "跨风格摄影参考"
    return "风格自带示例" if entry.get("example") else "同风格参考"


def _choice(key, entry, number, hints, conflict):
    return {
        "id": key, "url": "/api/studio/references/" + key,
        "reason": entry["reason"], "basis": _basis(entry, number),
        "match": hints, "different_pet": conflict,
    }


def ranked_references(files, topic, style, excluded=(), *, selected=()):
    number = int(style.split("_")[1]) if style != "glumoo" else None
    metadata = _metadata()
    for key, hints, conflict in ranked_keys(files, metadata, topic, number, selected, excluded):
        yield _choice(key, metadata[key], number, hints, conflict)


@lru_cache(maxsize=512)
def _preview_digest(path, mtime, size):
    # Cache only verified content hashes. A changed library file is re-read.
    return hashlib.sha256(_read_reference(path)).digest()


def reference_catalog(topic, style):
    files = library_files()
    items = list(ranked_references(files, topic, style))
    seen = {item["id"] for item in items}
    number = int(style.split("_")[1]) if style != "glumoo" else None
    # Keep alternate shots in a series available for manual selection.
    for key in files:
        if key in seen:
            continue
        entry = _metadata().get(key)
        if entry:
            _, _, hints, conflict = score_photo(topic, number, entry)
            items.append(_choice(key, entry, number, hints, conflict))
        else:
            items.append({"id": key, "url": "/api/studio/references/" + key, "reason": "图库照片"})
    return items


def resolve_references(topic, style, uploads=(), selected_ids=(), limit=6, *,
                       excluded_ids=(), preview=False):
    """Keep uploads and explicit picks first, then fill available slots with readable unique images."""
    if (not isinstance(excluded_ids, (list, tuple)) or len(excluded_ids) > 512
            or any(not isinstance(k, str) or len(k) > 128 for k in excluded_ids)):
        raise ValueError("排除的参考图列表无效。")
    if (not isinstance(selected_ids, (list, tuple)) or any(not isinstance(k, str) for k in selected_ids)
            or type(limit) is not int or not 0 <= limit <= 6
            or len(set(selected_ids)) != len(selected_ids) or len(uploads) + len(selected_ids) > limit):
        raise ValueError("最多可选择 6 张不同的画面参考图。")
    images = list(dict.fromkeys(uploads))
    choices = []
    if len(images) == limit:
        return images, choices

    files = library_files()
    number = int(style.split("_")[1]) if style != "glumoo" else None
    confirmed = []
    for key in selected_ids:
        entry = _metadata().get(key)
        if entry:
            _, _, hints, conflict = score_photo(topic, number, entry)
            confirmed.append(_choice(key, entry, number, hints, conflict))
        else:
            confirmed.append({"id": key, "url": "/api/studio/references/" + key,
                              "reason": "本次已确认", "basis": "已选参考"})

    seen = {hashlib.sha256(data).digest() for data in images}
    ranked = ranked_references(files, topic, style, excluded_ids, selected=selected_ids)
    for choice in chain(confirmed, ranked):
        path = files.get(choice["id"])
        if path is None:
            continue
        try:
            if preview:
                stat = path.stat()
                digest = _preview_digest(path, stat.st_mtime_ns, stat.st_size)
            else:
                data = _read_reference(path)
                digest = hashlib.sha256(data).digest()
        except (OSError, ValueError):
            logger.warning("跳过无法读取的参考图 %s", choice["id"])
            continue
        if digest in seen:
            continue
        seen.add(digest)
        if not preview:
            images.append(data)
        choices.append(choice)
        if len(seen) == limit:
            return images, choices
    if preview and excluded_ids:
        raise ValueError("可替换的不同场景已用完，请重置匹配或从参考库选图。")
    raise OSError("参考库和内置风格示例暂时无法提供六张可用图，请重试。")


def binding_numbers(pages):
    """Keep explicit 1-based page assignments and use each unclaimed photo once."""
    import re
    pattern = re.compile(r"(?:绑定的)?主?参考图(?:序号|编号)?[ \t*：:#第]*([1-6１-６])(?!\d)")
    remaining = list(range(1, 7))
    chosen = []
    for page in pages:
        match = pattern.search(page.get("content", ""))
        number = int(match.group(1)) if match else None
        if number in remaining:
            remaining.remove(number)
            chosen.append(number)
        else:
            chosen.append(None)
    return [n or remaining.pop(0) for n in chosen]


def guidance(choice):
    traits = "、".join(choice.get("match", []))
    if choice.get("different_pet"):
        return f"仅借鉴{traits or '构图和光线'}，参考图的宠物不同，必须按用户主题选用宠物。"
    if choice.get("basis") == "跨风格摄影参考":
        return f"仅借鉴{traits or '摄影构图'}，整体风格服从本次选定的风格。"
    return f"重点参考{traits}。" if traits else ""


def bind_references(pages, ids, topic, style):
    body = [p for p in pages if p.get("type") != "cover"]
    if len(body) != 6:
        return
    number = int(style.split("_")[1]) if style != "glumoo" else None
    photos = [None] * (6 - len(ids)) + list(ids)
    for page, slot in zip(body, binding_numbers(body)):
        page["reference_number"] = slot
        entry = _metadata().get(photos[slot - 1])
        if entry:
            _, _, hints, conflict = score_photo(topic, number, entry)
            page["reference_guidance"] = guidance(_choice(photos[slot - 1], entry, number, hints, conflict))
        else:
            page["reference_guidance"] = ""
