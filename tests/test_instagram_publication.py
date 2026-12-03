import json
from unittest.mock import Mock

import pytest
from PIL import Image

from backend.services.content import ContentService
from backend.services.glumoo_postprocess import cover_copy, instagram_body_lines, render_body_text
from backend.services.image import ImageService
from backend.services.outline import OutlineService


def text_service(cls, response):
    service = cls.__new__(cls)
    service.text_config = {}
    service.client = Mock()
    service.client.generate_text.return_value = response
    return service


@pytest.mark.parametrize("style", ["glumoo", "glumoo_13"])
def test_instagram_glumoo_outline_keeps_internal_labels_and_english_copy(style):
    body = "[内容]\n生活时刻：带狗散步\n上图短句：Look for a steady stride."
    cover = "[封面]\n封面主标题：Walk With Me\n封面副标题：Glumoo PRO"
    service = text_service(OutlineService, "<page>".join([body] * 6 + [cover]))
    result = service.generate_outline("散步前观察它的步伐", platform="instagram", style_id=style)
    assert result["success"]
    assert [p["type"] for p in result["pages"]] == ["content"] * 6 + ["cover"]
    assert "自然英文" in service.client.generate_text.call_args.kwargs["prompt"]
    assert cover_copy(cover, "散步前", platform="instagram") == ("Walk With Me", "Glumoo PRO")
    with pytest.raises(ValueError, match="英文"):
        instagram_body_lines("[内容]\n上图短句：散步前观察")


def test_instagram_general_outline_and_publication_tags():
    outline = "[封面]\nTitle: Out for a stroll<page>[内容]\nTitle: The first steps"
    assert text_service(OutlineService, outline).generate_outline(
        "散步", platform="instagram")["pages"][0]["type"] == "cover"
    result = text_service(ContentService, json.dumps({
        "titles": ["A morning walk"], "copywriting": "Watch those first steps.", "tags": ["#Glumoo", "#DogWalk"]
    })).generate_content("散步", outline, platform="instagram", style_id="glumoo_13")
    assert result["success"]
    assert result["tags"] == ["Glumoo", "DogWalk"]


def test_english_body_and_cover_retry_use_instagram_canvas_after_restart(tmp_path):
    task_dir = tmp_path / "task_ig"
    task_dir.mkdir()
    photo = task_dir / "_cover_source.png"
    body = task_dir / "0.png"
    Image.new("RGB", (1080, 1440), "#e7e3df").save(photo)
    body.write_bytes(photo.read_bytes())
    caption = "Watch how your dog moves before the morning walk."
    assert instagram_body_lines("上图短句：" + caption).replace("\n", " ") == caption
    render_body_text(body, "上图短句：" + caption, "instagram")
    (task_dir / "_publication.json").write_text(json.dumps({"platform":"instagram","style_id":"glumoo"}))
    service = ImageService.__new__(ImageService)
    service._task_states = {}
    service._get_task_dir = lambda _: str(task_dir)
    page = {"type":"cover", "index":6, "content":"封面主标题：First Steps\n封面副标题：Glumoo PRO"}
    assert service._derive_glumoo_cover("task_ig", page, "散步", None, 7)[1]
    for path in (body, task_dir / "6.png"):
        with Image.open(path) as image:
            assert image.size == (1080, 1350)
            assert any(color == (7, 75, 188) for _, color in image.getcolors(2048))
