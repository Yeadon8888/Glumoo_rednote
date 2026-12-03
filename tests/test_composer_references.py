"""Inputs prepared in the creation center reach the very first outline request."""
import io
import json
from unittest.mock import Mock

import pytest

from backend.services import tikhub


LINK = "https://www.xiaohongshu.com/explore/697c0eee000000000a03c308"
NOTE = {"url": LINK, "title": "窗边的梳毛日常", "excerpt": "参考逆光下的毛发细节"}


@pytest.mark.parametrize("multipart", [False, True])
def test_first_outline_uses_and_records_prepared_references(client, monkeypatch, multipart):
    service = Mock()
    service.generate_outline.return_value = {"success": True, "pages": [], "outline": ""}
    monkeypatch.setattr("backend.routes.outline_routes.get_outline_service", lambda: service)
    monkeypatch.setattr("backend.services.studio.comparable_works", lambda *_: [])
    params = {"topic": "宠物梳毛", "style_id": "glumoo_2" if multipart else "general"}
    if multipart:
        response = client.post("/api/outline", data={**params, "note_references": json.dumps([NOTE]),
            "images": [(io.BytesIO(bytes([i])), f"{i}.png") for i in range(6)],
            "product_images": (io.BytesIO(b"product"), "can.png")})
    else:
        response = client.post("/api/outline", json={**params, "note_references": [NOTE]})
    assert response.status_code == 200
    args, kwargs = service.generate_outline.call_args
    assert args[3] == params["style_id"]
    assert kwargs["research_notes"] == [{"title": NOTE["title"], "excerpt": NOTE["excerpt"]}]
    assert response.json["context"]["note_references"] == [NOTE]


def test_import_short_link_before_choosing_topic(client, monkeypatch):
    monkeypatch.setattr(tikhub, "setting", lambda _: "test")
    reply = Mock()
    reply.json.return_value = {"code": 200, "data": {"data": [{"note_list": [{
        "title": NOTE["title"], "desc": NOTE["excerpt"]}]}]}}
    http = Mock(return_value=reply)
    monkeypatch.setattr(tikhub.requests, "get", http)
    link = "https://xhslink.com/a/demo"
    result = client.post("/api/studio/research/note", json={"url": f"复制分享 {link} 打开小红书"})
    assert result.json["note"] == {**NOTE, "url": link}
    assert http.call_args.kwargs["params"] == {"share_text": link}
    assert client.post("/api/studio/research/note", json={"url": "https://example.org/abc"}).status_code == 400
    assert http.call_count == 1


def test_outline_rejects_a_link_without_research_content(client):
    response = client.post("/api/outline", json={"topic": "draft", "note_references": [{"url": LINK}]})
    assert response.status_code == 400


@pytest.mark.parametrize("uploaded, selected", [(0, 0), (0, 3), (2, 2), (5, 0), (6, 0)])
def test_generate_with_empty_history_library_keeps_same_six_through_image_generation(
    client, monkeypatch, tmp_path, uploaded, selected
):
    import base64
    import hashlib
    from backend.services.visual_research import library_files

    monkeypatch.setenv("HISTORY_DIR", str(tmp_path))
    matches = client.post("/api/studio/references", json={"style": "glumoo_22", "topic": "阅读陪伴"})
    choices = matches.json["items"]
    assert len({p["id"] for p in choices}) == 6
    assert [p["basis"] for p in choices[:2]] == ["风格自带示例"] * 2
    ids = [p["id"] for p in choices[:selected]]
    uploads = [f"custom-{n}".encode() for n in range(uploaded)]
    outline_service = Mock()
    outline_service.generate_outline.return_value = {"success": True, "pages": [{"index": 0, "content": "阅读陪伴"}]}
    monkeypatch.setattr("backend.routes.outline_routes.get_outline_service", lambda: outline_service)
    monkeypatch.setattr("backend.services.studio.comparable_works", lambda *_: [])
    reply = client.post("/api/outline", data={
        "topic": "阅读陪伴", "style_id": "glumoo_22", "reference_ids": json.dumps(ids),
        "images": [(io.BytesIO(blob), f"upload-{n}.png") for n, blob in enumerate(uploads)],
        "product_images": (io.BytesIO(b"product"), "product.png"),
    })
    assert reply.status_code == 200, reply.json
    ordered_images = outline_service.generate_outline.call_args.args[1]
    assert ordered_images[:uploaded] == uploads
    context = reply.json["context"]
    assert len(set(context["reference_hashes"])) == len(ordered_images) == 6
    saved = [p["id"] for p in context["reference_choices"]]
    assert saved[:selected] == ids
    assert [hashlib.sha256(data).hexdigest() for data in ordered_images] == context["reference_hashes"]
    assert all(i in library_files() for i in saved)
    service = Mock()
    service.generate_images.return_value = []
    monkeypatch.setattr("backend.routes.image_routes.get_image_service", lambda: service)
    result = client.post("/api/generate", json={
        "pages": reply.json["pages"], "user_topic": "阅读陪伴", "style_id": "glumoo_22",
        "user_images": [base64.b64encode(b).decode() for b in uploads],
        "product_names": ["product.png"], "product_images": [base64.b64encode(b"product").decode()],
    })
    assert result.status_code == 200, result.data
    assert service.generate_images.call_args.kwargs["user_images"] == ordered_images
    assert service.generate_images.call_args.kwargs["product_images"] == [b"product"]


def test_unreadable_saved_pick_is_replaced_during_creation(client, monkeypatch, tmp_path):
    monkeypatch.setenv("HISTORY_DIR", str(tmp_path))
    result = client.post("/api/studio/references", json={
        "style": "glumoo_11", "topic": "晚间散步", "selected_ids": ["missing"], "limit": 4,
    })
    assert result.status_code == 200
    assert len({p["id"] for p in result.json["items"]}) == 4
    assert all(p["id"] != "missing" for p in result.json["items"])


def test_repeated_upload_uses_one_slot(monkeypatch, tmp_path):
    from backend.services.visual_research import resolve_references
    monkeypatch.setenv("HISTORY_DIR", str(tmp_path))
    images, picks = resolve_references("窗边", "glumoo", [b"photo"] * 6)
    assert images[0] == b"photo"
    assert len(set(images)) == 6 and len(picks) == 5


def test_bundled_reference_is_served_with_its_actual_image_type(client, monkeypatch, tmp_path):
    from backend.services.visual_research import style_examples
    monkeypatch.setenv("HISTORY_DIR", str(tmp_path))
    key = next(iter(style_examples()))
    monkeypatch.setattr("mimetypes.guess_type", lambda *_args, **_kw: (None, None))
    response = client.get("/api/studio/references/" + key)
    assert response.mimetype == "image/webp"
    assert response.data.startswith(b"RIFF") and response.data[8:12] == b"WEBP"
