"""Resolve one ordered set of six visual references for a Glumoo creation."""
import hashlib
import json
import logging
from itertools import chain
import re
from functools import lru_cache
from pathlib import Path

from backend.services.glumoo_reference_library import GlumooReferenceLibrary
from backend.style_profiles import get_glumoo_style_instruction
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


def _terms(text):
    words = re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", text.casefold().replace("犬", "狗"))
    terms = {w[i:i+2] for w in words for i in range(len(w)-1)}
    terms.update(c for c in "猫狗爪窗碗布木光叶篮" if any(c in w for w in words))
    return terms


# Photographic features shared by style briefs and visually reviewed captions.
VISUAL_CUES = (
    ("俯拍", "俯看", "俯视", "从上方"), ("仰拍", "底视", "仰视", "低机位"),
    ("近距", "微距", "近拍", "特写"), ("轮廓", "剪影", "逆光"),
    ("错层", "层次", "前后景", "纵深", "通道"), ("木格", "书墙", "书架", "木架"),
    ("光差", "斜影", "阴影", "光影"), ("植物", "蕨叶", "叶脉", "草木"),
    ("编纹", "编织", "藤编", "篮"), ("动作", "奔跑", "跳起", "追逐"),
)


@lru_cache(maxsize=1)
def _metadata():
    return {**feature_index(), **{k: entry for k, (_, entry) in style_examples().items()}}


def _basis(entry, number):
    if number is None:
        return "风格示例" if entry.get("example") else "审核库参考"
    if number not in entry["styles"]:
        return "跨风格摄影参考"
    return "风格自带示例" if entry.get("example") else "同风格参考"


def ranked_references(files, topic, style, excluded=()):
    number = int(style.split("_")[1]) if style != "glumoo" else None
    brief = ""
    if number:
        instruction = get_glumoo_style_instruction(style)
        brief = next((line for line in instruction.splitlines() if "**视觉语言**" in line), instruction.splitlines()[0])
    topic_terms, style_terms = _terms(topic), _terms(brief)
    cues = [group for group in VISUAL_CUES if any(word in brief for word in group)]
    ranked = []
    metadata = _metadata()
    for key in files:
        entry = metadata.get(key)
        if key in excluded or not entry:
            continue
        description = entry["reason"].replace("犬", "狗")
        exact = number in entry["styles"] if number else not entry.get("example")
        score = sum(len(t) for t in topic_terms if t in description)
        score += sum(len(t) for t in style_terms if t in description)
        score += 4 * sum(any(w in description for w in group) for group in cues)
        tie = hashlib.sha256((topic + style + key).encode()).digest()
        # Prefer the reviewed photo library over examples of a different style.
        tier = 0 if exact else 2 if entry.get("example") else 1
        basis = _basis(entry, number)
        ranked.append((tier, -score, tie, key, entry, basis))
    used_groups = {metadata[k]["group"] for k in excluded if k in metadata}
    for _, _, _, key, entry, basis in sorted(ranked):
        if entry["group"] not in used_groups:
            used_groups.add(entry["group"])
            yield {"id": key, "url": "/api/studio/references/" + key, "reason": entry["reason"], "basis": basis}


def resolve_references(topic, style, uploads=(), selected_ids=(), limit=6):
    """Keep uploads and explicit picks first, then fill available slots with readable unique images."""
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
        confirmed.append({"id": key, "url": "/api/studio/references/" + key,
                          "reason": entry["reason"] if entry else "本次已确认",
                          "basis": _basis(entry, number) if entry else "已选参考"})

    seen = {hashlib.sha256(data).digest() for data in images}
    ranked = ranked_references(files, topic, style, selected_ids)
    for choice in chain(confirmed, ranked):
        path = files.get(choice["id"])
        if path is None:
            continue
        try:
            data = _read_reference(path)
        except (OSError, ValueError):
            logger.warning("跳过无法读取的参考图 %s", choice["id"])
            continue
        digest = hashlib.sha256(data).digest()
        if digest in seen:
            continue
        seen.add(digest)
        images.append(data)
        choices.append(choice)
        if len(images) == limit:
            return images, choices
    raise OSError("参考库和内置风格示例暂时无法提供六张可用图，请重试。")
