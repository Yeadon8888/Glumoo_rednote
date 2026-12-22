import base64
import io
import json
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
import yaml
from docx import Document
from PIL import Image

from backend.config import Config
from backend.services import content, dual, history, image


def story():
    pages = [dict(type="content", index=i, content=f"[内容]\n参考图：{i+1}\n上图短句：一起去散步吧") for i in range(6)]
    pages.append(dict(type="cover", index=6, content="[封面]\n封面主标题：每天的第一步\n封面副标题：Glumoo"))
    return dict(raw="<page>".join(p["content"] for p in pages), pages=pages,
                context=dict(platform="dual", style="glumoo", products=["dog.png"]))


def copy_data():
    return dict(
        xiaohongshu=dict(titles=["散步前做什么", "出门前的准备", "牵绳在门边"],
                        body="今天出门前，你家小狗在做什么？", comment="它有自己的散步节奏吗？",
                        tags=[f"散步{i}" for i in range(10)] + ["#NAGLUMOO"]),
        instagram=dict(title="First steps", subtitle="Glumoo", comment="What gets tails wagging?",
                       body="The leash is by the door. Ready for a walk?", tags=["DogWalk", "Dogs", "naglumoo"],
                       translation="Before a walk. Getting ready. The leash. What is your dog doing?",
                       slides=["Let's go for a walk."] * 6),
    )


def photo():
    buf = io.BytesIO()
    Image.new("RGB", (300, 400), "#f5eee2").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def setup_offline(tmp_path, monkeypatch):
    h = history.HistoryService.__new__(history.HistoryService)
    h.history_dir, h.index_file = str(tmp_path), str(tmp_path / "index.json")
    h._init_index()
    monkeypatch.setattr(history, "_service_instance", h)
    monkeypatch.setattr(image, "_dual_instance", None)
    config = yaml.safe_load(Path("docker/image_providers.yaml").read_text())
    config["providers"]["cangyuan_gpt_image"]["request_interval_seconds"] = 0
    monkeypatch.setattr(Config, "_image_providers_config", config)
    monkeypatch.setenv("CANGYUAN_IMAGE_API_KEY", "offline")
    service = content.ContentService.__new__(content.ContentService)
    service.text_config = dict(active_provider="mock", providers={"mock": {"model": "text"}})
    service.client = Mock()
    service.client.generate_text.return_value = json.dumps(copy_data())
    monkeypatch.setattr(content, "get_content_service", lambda: service)
    response = Mock(status_code=200)
    response.json.return_value = {"data": [{"b64_json": photo()}]}
    post = Mock(return_value=response)
    monkeypatch.setattr("backend.generators.image_api.requests.post", post)
    return h, service.client, post


def test_dual_flow(client, tmp_path, monkeypatch):
    h, text, images = setup_offline(tmp_path, monkeypatch)
    outline = story()
    record = h.create_record("散步", outline)
    request = dict(record_id=record, pages=outline["pages"], platform="dual", style_id="glumoo",
                   product_names=["dog.png"], product_images=[photo()], user_images=[photo()] * 6)
    response = client.post("/api/generate", json=request, buffered=True)
    assert response.status_code == 200, response.data.decode()
    assert response.data.count(b"event: complete") == 7, response.data.decode()
    assert text.generate_text.call_count == 1 and images.call_count == 6
    for call in images.call_args_list:
        assert call.args[0] == "https://direct-api.cangyuansuanli.cn/v1/images/edits"
        assert call.kwargs["data"]["model"] == "gpt-image-2.6-sunburst-2k"
        assert [f[0] for f in call.kwargs["files"]] == ["image[]", "image[]"]
        assert "一起去散步吧" not in call.kwargs["data"]["prompt"]
        assert "上图短句" not in call.kwargs["data"]["prompt"]
        assert call.kwargs["data"]["async"] == "true"
        assert call.kwargs["data"]["size"] == "3:4"
    client.post("/api/generate", json=request, buffered=True)
    assert text.generate_text.call_count == 1 and images.call_count == 6
    entry = client.get("/api/history/" + record).json["record"]
    assert entry["status"] == "completed"
    task = entry["images"]["task_id"]
    image._dual_instance = None
    retry = client.post("/api/regenerate", json=dict(task_id=task, record_id=record, page=outline["pages"][6]))
    assert retry.status_code == 200 and images.call_count == 6
    archive = ZipFile(io.BytesIO(client.get(f"/api/history/{record}/download").data))
    assert len(archive.namelist()) == 16
    for key, height in [("xiaohongshu", 1440), ("instagram", 1440)]:
        post = entry["content"][key]["post"]
        assert post.count("#NAGLUMOO") == 1 and dual.NOTICE[key] in post
        for i in range(7):
            result = client.get(f"/api/images/{task}/{i}.png?platform={key}&thumbnail=false")
            assert Image.open(io.BytesIO(result.data)).size == (1080, height)
            name = "00-cover" if i == 6 else f"{i+1:02}"
            assert archive.read(f"{key}/{name}.png") == result.data
        document = next(f for f in archive.namelist() if f.startswith(key) and f.endswith("docx"))
        paragraphs = [p.text for p in Document(io.BytesIO(archive.read(document))).paragraphs]
        assert dual.NOTICE[key] in paragraphs
        single = client.get(f"/api/history/{record}/download?platform={key}")
        assert len(ZipFile(io.BytesIO(single.data)).namelist()) == 8
    assert "English translation for reference" in paragraphs
    retry = client.post("/api/regenerate", json=dict(task_id=task, record_id=record, page=outline["pages"][1]))
    assert retry.status_code == 200 and images.call_count == 7
    assert len(images.call_args.kwargs["files"]) == 2


@pytest.mark.parametrize("bad", ["slides", "language", "length", "edit"])
def test_invalid_draft_stops_before_images(client, tmp_path, monkeypatch, bad):
    h, text, images = setup_offline(tmp_path, monkeypatch)
    outline, data = story(), copy_data()
    record = h.create_record("散步", outline)
    if bad == "slides":
        data["instagram"]["slides"].pop()
    if bad == "language":
        data["instagram"]["comment"] = "中文"
    if bad == "length":
        data["xiaohongshu"]["body"] = "字" * 900
    if bad == "edit":
        outline["pages"][0]["content"] += "新"
    text.generate_text.return_value = json.dumps(data)
    response = client.post("/api/generate", json=dict(record_id=record, pages=outline["pages"],
                           platform="dual", style_id="glumoo", product_names=["dog.png"],
                           product_images=[photo()], user_images=[photo()] * 6))
    assert response.status_code == 400
    images.assert_not_called()


def test_job_survives_disconnected_reader(tmp_path):
    import threading
    from uuid import uuid4
    from filelock import FileLock

    record = uuid4()
    lock = FileLock(str(tmp_path / f".task_dual_{record}.lock"), thread_local=False)
    lock.acquire(timeout=0)
    proceed = threading.Event()
    finished = threading.Event()

    def generate():
        yield "start"
        proceed.wait(timeout=3)
        finished.set()
        yield "done"

    stream = dual.stream_job(generate, lock)
    assert next(stream) == "start" and dual.job_running(tmp_path, str(record))
    stream.close()
    proceed.set()
    assert finished.wait(timeout=2)
    with FileLock(lock.lock_file, timeout=2):
        pass
    assert not dual.job_running(tmp_path, str(record))


def test_body_steps_wait_for_proof_and_preserve_indices():
    from threading import Event

    release = Event()
    started = Event()
    calls = []

    def render(index):
        calls.append(index)
        if index == 1:
            started.set()
            assert release.wait(5)
        elif index == 2:
            assert started.wait(5)
        return index, True, f"{index}.png", None

    steps = image._body_steps(range(6), render, 2)
    assert next(steps) == (0, None)
    assert next(steps)[1][0] == 0
    assert calls == [0]
    assert next(steps) == (1, None)
    assert next(steps) == (2, None)
    assert next(steps) == (2, (2, True, "2.png", None))
    assert sorted(calls) == [0, 1, 2]
    release.set()
    assert sorted((i, r[2]) for i, r in steps if r) == [(i, f"{i}.png") for i in (1, 3, 4, 5)]
    assert sorted(calls) == list(range(6))


def test_body_steps_never_fan_out_on_failed_proof():
    render = Mock(return_value=(0, False, None, "unavailable"))
    assert list(image._body_steps(range(6), render, 2)) == [(0, None), (0, render.return_value)]
    render.assert_called_once_with(0)


def test_body_steps_respect_sequential_provider():
    steps = image._body_steps(range(3), lambda i: (i, True, str(i), None), 1)
    assert [(i, bool(r)) for i, r in steps] == [(i, done) for i in range(3) for done in (False, True)]
