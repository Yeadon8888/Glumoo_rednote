"""Production image route and async protocol, with no billable calls."""
import base64
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
import yaml
from PIL import Image

from backend.config import Config
from backend.generators.image_api import ImageApiGenerator
from backend.services.image import ImageService


@pytest.fixture
def deployment(monkeypatch):
    config = yaml.safe_load(Path("docker/image_providers.yaml").read_text())
    monkeypatch.setattr(Config, "_image_providers_config", config)
    monkeypatch.setenv("CANGYUAN_IMAGE_API_KEY", "offline")
    return config


def test_only_cangyuan_image_key_is_accepted(deployment, monkeypatch):
    assert deployment["active_provider"] == "cangyuan_gpt_image"
    raw = deployment["providers"]["cangyuan_gpt_image"]
    assert raw["api_key_env"] == "CANGYUAN_IMAGE_API_KEY" and "api_key" not in raw
    assert raw["output_size"] == "1536x2048" and not raw.get("model_order")
    monkeypatch.delenv("CANGYUAN_IMAGE_API_KEY")
    for key in ["CPA_IMAGE_API_KEY", "GOOGLE_API_KEY", "TOKENSFACTORY_API_KEY"]:
        monkeypatch.setenv(key, "other")
    with pytest.raises(ValueError, match="API Key"):
        Config.get_image_provider_config()


def test_studio_reports_actual_image_model(client, deployment, monkeypatch):
    fake = Mock(status_code=200)
    fake.json.return_value = {"data": [{"id": "gpt-image-2.6-sunburst-2k"}, {"id": "other"}]}
    get = Mock(return_value=fake)
    monkeypatch.setattr(requests, "get", get)
    assert client.get("/api/studio/models").json["models"] == ["gpt-image-2.6-sunburst-2k"]
    assert get.call_args.args[0] == "https://direct-api.cangyuansuanli.cn/v1/models"
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer offline"
    settings = client.get("/api/studio/settings").json
    assert settings["fixed_model"] and settings["models"] == ["gpt-image-2.6-sunburst-2k"]
    assert client.put("/api/studio/settings", json={"models": ["gpt-image-2"]}).status_code == 400


def reply(data, status=200):
    response = Mock(status_code=status)
    response.json.return_value = data
    return response


def test_single_page_resumes_without_another_submission(deployment, tmp_path, monkeypatch):
    buffer = io.BytesIO()
    Image.new("RGB", (60, 80), "green").save(buffer, format="PNG")
    data = base64.b64encode(buffer.getvalue()).decode()
    post = Mock(return_value=reply({"data": {"task_id": "job-1"}}, 202))
    get = Mock(side_effect=[reply({}, 403), reply({}, 503), reply({"status": "running"}),
                            reply({"result": {"data": [{"b64_json": data}]}})])
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr("time.sleep", lambda _: None)
    deployment["providers"]["cangyuan_gpt_image"]["request_interval_seconds"] = 0
    service = ImageService()
    service.history_root_dir = str(tmp_path)
    page = dict(index=0, type="content", content="今天出门散步")
    assert not service._generate_single_image(page, "task_single")[1]
    assert service._generate_single_image(page, "task_single")[1]
    assert post.call_count == 1
    assert post.call_args.kwargs["json"]["async"] is True
    assert post.call_args.kwargs["json"]["quality"] == "high"
    assert get.call_args.args[0].endswith("/v1/images/generations/job-1")
    receipt = json.loads((tmp_path/"task_single/0.model.json").read_text())
    assert receipt["upstream_task_id"] == "job-1" and receipt["model"] == "gpt-image-2.6-sunburst-2k"


def test_image_download_does_not_forward_key_to_another_host(deployment, monkeypatch):
    generator = ImageApiGenerator(Config.get_image_provider_config())
    get = Mock(return_value=Mock(status_code=200, headers={}, content=b"picture"))
    monkeypatch.setattr(requests, "get", get)
    generator._download_image("https://direct-api.cangyuansuanli.cn.example.org/result.png")
    assert "Authorization" not in get.call_args.kwargs["headers"]


def test_reference_job_returns_download_link(deployment, tmp_path, monkeypatch):
    raw = io.BytesIO()
    Image.new("RGB", (60, 80)).save(raw, format="PNG")
    generator = ImageApiGenerator(Config.get_image_provider_config())
    post = Mock(return_value=reply({"task_id": "job-2"}))
    get = Mock(side_effect=[reply({"status": "success", "data": [{"url": "https://cdn.example.org/a.png"}]}),
                            Mock(status_code=200, headers={}, content=raw.getvalue())])
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr("time.sleep", lambda _: None)
    assert generator.generate_image("dog", reference_images=[raw.getvalue()], job_dir=tmp_path) == raw.getvalue()
    assert get.call_args_list[0].args[0].endswith("/v1/images/edits/job-2")
    assert get.call_args_list[1].kwargs["headers"] == {}
    with pytest.raises(ValueError, match="16"):
        generator.generate_image("dog", reference_images=[raw.getvalue()] * 17, job_dir=tmp_path)
    assert post.call_count == 1
