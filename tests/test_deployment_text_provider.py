"""Check the deployed Sol model and isolated credentials without sending user data."""
import io
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from PIL import Image

from backend.services.content import ContentService
from backend.services.outline import OutlineService
from backend.utils.provider_config import resolve_api_key
from backend.utils.text_client import get_text_chat_client


@pytest.fixture
def text_config():
    return yaml.safe_load(Path("docker/text_providers.yaml").read_text())


def test_sol_is_only_text_route(text_config, monkeypatch):
    assert text_config["active_provider"] == "cangyuan_text"
    provider = text_config["providers"]["cangyuan_text"]
    assert provider["api_key_env"] == "CANGYUAN_TEXT_API_KEY"
    assert "api_key" not in provider
    assert provider["model"] == "gpt-6.2-sol"
    monkeypatch.delenv("CANGYUAN_TEXT_API_KEY", raising=False)
    for key in ["CPA_API_KEY", "CANGYUAN_IMAGE_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"]:
        monkeypatch.setenv(key, "other")
    assert not resolve_api_key(provider).get("api_key")


@pytest.mark.parametrize("service", [ContentService, OutlineService])
def test_multimodal_chat(service, text_config, monkeypatch):
    monkeypatch.setenv("CANGYUAN_TEXT_API_KEY", "text-fixture")
    monkeypatch.setattr(service, "_load_text_config", lambda self: text_config)
    result = Mock(status_code=200)
    result.json.return_value = {"choices": [{"message": {"content": [
        {"type": "reasoning", "text": "private"}, {"type": "text", "text": "散步日记"}
    ]}}]}
    post = Mock(return_value=result)
    monkeypatch.setattr("backend.utils.text_client.requests.post", post)
    raw = io.BytesIO()
    Image.new("RGB", (60, 80)).save(raw, format="PNG")
    client = service().client
    model = text_config["providers"]["cangyuan_text"]["model"]
    assert client.generate_text("散步", model=model, images=[raw.getvalue()]) == "散步日记"
    assert post.call_args.args[0] == "https://direct-api.cangyuansuanli.cn/v1/chat/completions"
    kw = post.call_args.kwargs
    assert kw["headers"]["Authorization"] == "Bearer text-fixture"
    assert not kw["allow_redirects"]
    assert kw["json"]["model"] == "gpt-6.2-sol"
    assert kw["json"]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/")


def test_unfinished_copy_is_rejected(text_config, monkeypatch):
    provider = text_config["providers"]["cangyuan_text"]
    client = get_text_chat_client(dict(provider, api_key="fixture"))
    result = Mock(status_code=200)
    result.json.return_value = {"choices": [{"finish_reason": "length", "message": {"content": "half"}}]}
    monkeypatch.setattr("backend.utils.text_client.requests.post", Mock(return_value=result))
    with pytest.raises(ValueError, match="截断"):
        client.generate_text("test", model=provider["model"])


def test_check_sol_catalog_is_read_only(client, text_config, monkeypatch):
    from backend.config import Config

    monkeypatch.setattr(Config, "_text_providers_config", text_config)
    monkeypatch.setenv("CANGYUAN_TEXT_API_KEY", "sol-secret")
    monkeypatch.setenv("CANGYUAN_IMAGE_API_KEY", "image-secret")
    get = Mock()
    get.return_value.json.return_value = {"data": [{"id": "gpt-6.2-sol"}]}
    monkeypatch.setattr("backend.routes.studio_routes.requests.get", get)
    response = client.get("/api/studio/models?kind=text")
    assert response.json == {"models": ["gpt-6.2-sol"]}
    assert get.call_args.args[0] == "https://direct-api.cangyuansuanli.cn/v1/models"
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer sol-secret"
    assert "secret" not in response.text
    assert client.get("/api/studio/settings").json["text_model"] == "gpt-6.2-sol"
