"""第 35 轮：多模型路由修复回归测试。

覆盖：
1. 意图解析优先级：环境变量显式配置 > 数据库 Agent（可指定解析专用模型）
2. search_agents 按 valid_ids 过滤结果（跨类型候选不再混入排序）
3. _match_best_agent 语义分数 <= 0.3 时退回类型匹配默认顺序
"""
import pytest

from app.config import settings
from app.core import agent_discovery
from app.core.llm_client import resolve_first_agent_config
from app.services.task_service import _match_best_agent


class FakeAgent:
    def __init__(self, id: str, name: str):
        self.id = id
        self.name = name
        self.model = "m"
        self.api_key_hash = "k"
        self.status = "online"
        self.created_at = None


class FirstAgentResult:
    def __init__(self, agent):
        self._agent = agent

    def scalars(self):
        return self

    def all(self):
        return [self._agent]


class FakeDB:
    def __init__(self, agent):
        self._agent = agent

    async def execute(self, statement):
        return FirstAgentResult(self._agent)


class FakeModelConfig:
    def __init__(self, model):
        self.model = model


@pytest.mark.asyncio
async def test_env_config_beats_first_agent(monkeypatch):
    """环境变量显式配置时，意图解析不再取数据库第一个 Agent 的模型。"""
    agent = FakeAgent("agent-1", "CodeAgent-01")
    monkeypatch.setattr(
        "app.core.llm_client.resolve_model_config",
        lambda a: FakeModelConfig("agent-model"),
    )
    monkeypatch.setattr(settings, "llm_api_key", "env-key")
    monkeypatch.setattr(settings, "llm_model", "env-model")
    # 自定义模型名无法安全推断 base_url，需显式给出，否则按设计抛 ValueError
    monkeypatch.setattr(settings, "llm_base_url", "https://example.invalid/v1")

    config = await resolve_first_agent_config(FakeDB(agent))

    assert config.model == "env-model"


@pytest.mark.asyncio
async def test_first_agent_used_when_env_missing(monkeypatch):
    """环境变量未配置时，仍回退到数据库第一个可用 Agent。"""
    agent = FakeAgent("agent-1", "CodeAgent-01")
    monkeypatch.setattr(
        "app.core.llm_client.resolve_model_config",
        lambda a: FakeModelConfig("agent-model"),
    )
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_model", "")

    config = await resolve_first_agent_config(FakeDB(agent))

    assert config.model == "agent-model"


def test_search_agents_filters_by_valid_ids(monkeypatch):
    """语义检索只返回有效候选集内的 Agent，跨类型结果被过滤。"""
    import numpy as np

    class FakeModel:
        def encode(self, texts, normalize_embeddings=False):
            return np.ones((len(texts), 4), dtype=np.float32)

    monkeypatch.setattr(agent_discovery, "get_embedding_model", lambda: FakeModel())
    agent_discovery.build_index(
        [
            {"id": "code-1", "name": "code", "type": "code_agent", "capabilities": []},
            {"id": "review-1", "name": "review", "type": "review_agent", "capabilities": []},
        ]
    )

    results = agent_discovery.search_agents("写代码", top_k=5, valid_ids={"code-1"})

    assert results, "过滤后不应为空"
    assert all(agent_id == "code-1" for agent_id, _ in results)


@pytest.mark.asyncio
async def test_match_best_agent_low_score_falls_back(monkeypatch):
    """最高语义分数 <= 0.3 时，退回类型匹配默认顺序（第一个候选）。"""
    a1, a2 = FakeAgent("x1", "first"), FakeAgent("x2", "second")

    def fake_low_score(*args, **kwargs):
        return [("x2", 0.12), ("x1", 0.05)]

    monkeypatch.setattr(agent_discovery, "search_agents", fake_low_score)

    best = await _match_best_agent(
        "无关描述", "code_agent", {"code_agent": [a1, a2]}
    )

    assert best is a1


@pytest.mark.asyncio
async def test_match_best_agent_high_score_uses_semantic_order(monkeypatch):
    """最高语义分数 > 0.3 时，采用语义排序结果。"""
    a1, a2 = FakeAgent("x1", "first"), FakeAgent("x2", "second")

    def fake_high_score(*args, **kwargs):
        return [("x2", 0.85), ("x1", 0.20)]

    monkeypatch.setattr(agent_discovery, "search_agents", fake_high_score)

    best = await _match_best_agent(
        "高度匹配二号", "code_agent", {"code_agent": [a1, a2]}
    )

    assert best is a2
