import pytest

from app.config import settings
from app.core.llm_client import (
    ApiFormat,
    ModelConfig,
    _get_or_create_openai_client,
    resolve_env_model_config,
    resolve_first_agent_config,
)


class EmptyResult:
    def scalars(self):
        return self

    def all(self):
        return []


class EmptyDB:
    async def execute(self, statement):
        return EmptyResult()


@pytest.mark.asyncio
async def test_resolve_first_agent_config_falls_back_to_env(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "deepseek")
    monkeypatch.setattr(settings, "llm_api_key", "env-key")
    monkeypatch.setattr(settings, "llm_model", "deepseek-chat")
    monkeypatch.setattr(settings, "llm_base_url", "https://api.deepseek.com/v1")
    monkeypatch.setattr(settings, "llm_api_format", "openai_chat")

    config = await resolve_first_agent_config(EmptyDB())

    assert config.provider == "deepseek"
    assert config.api_key == "env-key"
    assert config.model == "deepseek-chat"
    assert config.api_format == ApiFormat.OPENAI_CHAT
    assert config.base_url == "https://api.deepseek.com/v1"


def test_env_config_uses_provider_endpoint_when_url_missing(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "deepseek")
    monkeypatch.setattr(settings, "llm_api_key", "env-key")
    monkeypatch.setattr(settings, "llm_model", "custom-model-name")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_format", "openai_chat")

    config = resolve_env_model_config()

    assert config.base_url == "https://api.deepseek.com/v1"


def test_env_config_rejects_unknown_endpoint(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "custom")
    monkeypatch.setattr(settings, "llm_api_key", "env-key")
    monkeypatch.setattr(settings, "llm_model", "custom-model-name")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_format", "openai_chat")

    with pytest.raises(ValueError, match="base_url"):
        resolve_env_model_config()


def test_openai_client_rejects_empty_base_url():
    config = ModelConfig(
        provider="custom",
        api_key="secret",
        base_url="",
        model="custom-model-name",
    )

    with pytest.raises(ValueError, match="base_url"):
        _get_or_create_openai_client(config)


@pytest.mark.asyncio
async def test_resolve_first_agent_config_reports_missing_config(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_model", "")

    with pytest.raises(RuntimeError, match="未找到可用模型配置"):
        await resolve_first_agent_config(EmptyDB())
