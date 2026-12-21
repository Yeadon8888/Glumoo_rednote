"""One approved storyboard, two editions. Only the six photographs need inference."""
import hashlib
import io
import json
import re
from pathlib import Path
from zipfile import ZipFile

from backend.services.glumoo_postprocess import (
    _cover_font, _headline_layout, cover_copy, extract_overlay_text, instagram_body_lines,
)
from backend.services.glumoo_product_scope import find_scope_conflict, product_scope_instruction
from backend.services.instagram import require_english_copy
from backend.style_profiles import is_glumoo_style

VERSION = "2026-12-20"
ZH = "xiaohongshu"
EN = "instagram"
NOTICE = {
    ZH: "图片为 AI 生成的模拟场景，非真实使用记录。",
    EN: "These AI-generated scenes are illustrative and do not document actual product use.",
}


def fingerprint(outline):
    fields = [(p["index"], p["type"], p["content"]) for p in outline["pages"]]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def check_cover(title, subtitle):
    try:
        _headline_layout(title)
        if _cover_font(38, False).getlength(subtitle) > 816:
            raise ValueError
    except ValueError:
        raise ValueError("封面文字超出安全区，请缩短主标题或副标题。") from None


def storyboard(outline):
    ctx, pages = outline.get("context") or {}, outline["pages"]
    if ctx.get("platform") != "dual" or not is_glumoo_style(ctx.get("style")):
        raise ValueError("双平台需要 Glumoo 风格大纲。")
    if ([p.get("type") for p in pages] != ["content"] * 6 + ["cover"]
            or [p.get("index") for p in pages] != list(range(7))):
        raise ValueError("请保留六页正文，封面放在最后。")
    conflict = find_scope_conflict(ctx.get("products", []), pages)
    if conflict:
        raise ValueError(conflict)
    slides = []
    for i, page in enumerate(pages[:6], 1):
        text = extract_overlay_text(page["content"], fallback="", platform="dual")
        if not re.search(r"[一-鿿]", text) or len(text) > 26:
            raise ValueError(f"第 {i} 页请填写一条 26 字以内的中文「上图短句」。")
        slides.append(text)
    title, subtitle = cover_copy(pages[6]["content"], "", ctx.get("products", []))
    if not re.search(r"[一-鿿]", title):
        raise ValueError("请在封面填写中文主标题。")
    check_cover(title, subtitle)
    return dict(title=title, subtitle=subtitle, slides=slides)


def clean(value):
    if isinstance(value, list):
        value = "\n\n".join(clean(v) for v in value)
    if not isinstance(value, str) or not value.strip() or re.search(r"\bSKU\s*\d", value, re.I):
        raise ValueError("双语文案缺少必要内容或含有内部编号。")
    return value.strip()


def edition(data, channel):
    if not isinstance(data, dict) or not isinstance(data.get("tags"), list):
        raise ValueError("缺少发布文案或话题列表。")
    english = channel == EN
    body, comment = clean(data.get("body")), clean(data.get("comment"))
    if "#" in body or "#" in comment:
        raise ValueError("请将话题独立放在 tags 中。")
    if english:
        require_english_copy(body, "帖文")
        require_english_copy(comment, "首评")
    elif not all(re.search(r"[一-鿿]", t) for t in (body, comment)):
        raise ValueError("小红书正文及评论需要中文。")
    tags = {}
    for value in data["tags"]:
        tag = clean(value).lstrip("#")
        if re.fullmatch(r"[A-Za-z0-9_]+" if english else r"\w+", tag) and tag.upper() != "NAGLUMOO":
            tags.setdefault(tag.casefold(), "#" + tag)
    low, high = (2, 4) if english else (9, 11)
    if len(tags) < low:
        raise ValueError("相关话题不足，请重新生成文案。")
    line = " ".join([*list(tags.values())[:high], "#NAGLUMOO"])
    post = "\n\n".join([body, NOTICE[channel], line])
    if len(post) > (2200 if english else 900):
        raise ValueError("发布文案过长，请缩短正文。")
    return dict(post=post, comment=comment)


def prepare_copy(record, service):
    outline = record["outline"]
    zh = storyboard(outline)
    ctx = outline["context"]
    prompt = (Path(__file__).parents[1] / "prompts/content_dual.txt").read_text()
    prompt += "\n" + product_scope_instruction(ctx.get("products", []))
    prompt += "\n" + json.dumps({
        "topic": record["title"], "pages": [p["content"] for p in outline["pages"]],
        "copy": zh, "research": ctx.get("note_references", []),
    }, ensure_ascii=False)
    cfg = service.text_config
    provider = cfg["providers"][cfg["active_provider"]]
    response = service.client.generate_text(
        prompt=prompt, model=provider["model"], temperature=0.55,
        max_output_tokens=provider.get("max_output_tokens", 4000),
    )
    data = service._parse_json_response(response)
    if not isinstance(data, dict):
        raise ValueError("双语文案格式不正确。")
    zh.update(edition(data.get(ZH), ZH))
    en = edition(data.get(EN), EN)
    titles = data[ZH].get("titles")
    if not isinstance(titles, list) or not 3 <= len(titles) <= 5:
        raise ValueError("请生成 3–5 条中文标题。")
    zh["titles"] = [clean(t) for t in titles]
    if any(len(t) > 20 or not re.search(r"[一-鿿]", t) for t in zh["titles"]):
        raise ValueError("中文标题请控制在 20 字内。")
    for key in ("title", "subtitle", "translation"):
        en[key] = require_english_copy(clean(data[EN].get(key)), key)
    en["translation"] += "\n\n" + NOTICE[EN]
    check_cover(en["title"], en["subtitle"])
    slides = data[EN].get("slides")
    if not isinstance(slides, list) or len(slides) != 6:
        raise ValueError("英文轮播需要对应的六句短文。")
    en["slides"] = [require_english_copy(clean(s), "轮播短句") for s in slides]
    for slide in en["slides"]:
        if "\n" in slide or len(slide.split()) > 12:
            raise ValueError("请精简英文轮播短句。")
        if instagram_body_lines("上图短句：" + slide).count("\n") > 1:
            raise ValueError("请把英文轮播文字压缩至两行。")
    return {"version": VERSION, "source": fingerprint(outline), ZH: zh, EN: en}


def word_file(copy, channel):
    from docx import Document
    doc = Document()
    english = channel == EN

    def section(label, paragraphs):
        doc.add_heading(label, level=1)
        for paragraph in paragraphs:
            doc.add_paragraph(paragraph)

    if not english:
        section("标题备选", copy["titles"])
    section("Instagram caption" if english else "小红书发布文案（正文＋标签）", copy["post"].split("\n\n"))
    section("First comment" if english else "评论区引导", [copy["comment"]])
    section("Cover" if english else "封面", [copy["title"], copy["subtitle"]])
    section("Carousel text" if english else "六页正文图上图短句",
            [f"{i:02}. {s}" if english else f"{i:02}：{s}" for i, s in enumerate(copy["slides"], 1)])
    if english:
        section("English translation for reference", copy["translation"].split("\n\n"))
    else:
        section("内部执行备注（不发布）", [
            f"正文、换行和标签合计 {len(copy['post'])}/900 字符。",
            "发布前核对包装、产品用法及两版画面。在小红书「笔记内容声明」选择「含 AI 合成内容」（待发布者操作）。",
        ])
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


def delivery(task_dir, content, channel):
    if channel not in (ZH, EN, "dual"):
        raise ValueError("请选择正确的下载平台。")
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for key in (ZH, EN) if channel == "dual" else (channel,):
            folder = Path(task_dir) / ("instagram" if key == EN else "")
            for index in (6, *range(6)):
                path = folder / f"{index}.png"
                if not path.is_file():
                    raise ValueError("双语图片尚未完成，请先补全缺页。")
                name = "00-cover" if index == 6 else f"{index + 1:02}"
                archive.write(path, f"{key}/{name}.png")
            filename = "Glumoo_Instagram_EN" if key == EN else "Glumoo_小红书产品种草文案最终版"
            archive.writestr(f"{key}/{filename}.docx", word_file(content[key], key))
    buffer.seek(0)
    return buffer


def prepare_job(history, record_id, pages, products, style):
    """Bind the confirmed pages to one record before dispatching any photos."""
    from backend.services.content import get_content_service
    record = history.get_record(record_id, sync_images=False)
    if not record:
        raise ValueError("请先保存大纲。")
    outline = record["outline"]
    ctx = outline.get("context") or {}
    if (ctx.get("style") != style or ctx.get("products") != products
            or fingerprint(outline) != fingerprint({"pages": pages})):
        raise ValueError("大纲或产品已变更，请返回大纲确认保存后重试。")
    storyboard(outline)
    content = record.get("content") or {}
    if content.get("source") != fingerprint(outline):
        if record["images"].get("task_id"):
            raise ValueError("已有图片的套装不能覆盖，请新建创作。")
        content = prepare_copy(record, get_content_service())
        if not history.update_record(record_id, content=content):
            raise ValueError("双语稿保存失败，请稍后重试。")
    return content


def persist_inputs(folder, state, content):
    """Save the exact, compressed inputs once so a deployment doesn't break retries."""
    from backend.services.history import atomic_json
    inputs = Path(folder) / "inputs"
    inputs.mkdir(exist_ok=True)
    meta = {k: state[k] for k in ("pages", "product_names", "user_topic", "style_id", "platform")}
    for group in ("user_images", "product_images"):
        for i, data in enumerate(state[group]):
            (inputs / f"{group}-{i}.bin").write_bytes(data)
    atomic_json(inputs / "job.json", {**meta, "content": content})


def reload_inputs(folder):
    inputs = Path(folder) / "inputs"
    state = json.loads((inputs / "job.json").read_text())
    for group, count in (("user_images", 6), ("product_images", len(state["product_names"]))):
        state[group] = [(inputs / f"{group}-{i}.bin").read_bytes() for i in range(count)]
    return dict(state, generated={}, failed={})


def render_pair(service, task_dir, content, index, photo):
    """Render both from clean bytes before exposing the tracked Chinese file."""
    from backend.services.glumoo_postprocess import render_slide, render_cover
    rendered = []
    for channel in (EN, ZH):
        copy = content[channel]
        output = io.BytesIO()
        if index == 6:
            render_cover(io.BytesIO(photo), output, copy["title"], copy["subtitle"])
        else:
            render_slide(photo, output, copy["slides"][index], channel == EN)
        folder = Path(task_dir) / ("instagram" if channel == EN else "")
        folder.mkdir(exist_ok=True)
        rendered.append((output.getvalue(), str(folder)))
    for data, directory in rendered:
        service._save_image(data, f"{index}.png", directory)


def stream_job(generate, lock):
    """Run confirmed work independently of the SSE reader and send idle heartbeats."""
    from queue import Empty, Queue
    from threading import Thread
    import logging

    events = Queue()

    def produce():
        try:
            for message in generate():
                events.put(message)
        except Exception:
            logging.getLogger(__name__).exception("双平台任务中断")
            events.put('event: interrupted\ndata: {}\n\n')
        finally:
            lock.release()
            events.put(None)

    def consume():
        while True:
            try:
                message = events.get(timeout=15)
            except Empty:
                yield ": keep-alive\n\n"
                continue
            if message is None:
                return
            yield message

    Thread(target=produce, daemon=True, name="glumoo-dual").start()
    return consume()


def job_running(root, record_id):
    from filelock import FileLock, Timeout
    from uuid import UUID
    path = Path(root) / f".task_dual_{UUID(record_id)}.lock"
    if not path.is_file():
        return False
    try:
        with FileLock(str(path), timeout=0):
            return False
    except Timeout:
        return True
