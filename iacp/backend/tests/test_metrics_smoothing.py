"""成功率贝叶斯平滑：冷启动与低样本下权重稳定。"""
from app.core.agent_metrics import smoothed_rate
from app.core.agent_scheduler import rank_candidates


def test_smoothed_rate_pulls_extremes_toward_center():
    # 1/1 的偶然成功不再是满分
    assert smoothed_rate(1, 1) < 0.9
    # 0/1 的偶然失败不再是零分
    assert smoothed_rate(1, 0) > 0.1
    # 大样本下平滑影响趋近于零
    assert abs(smoothed_rate(1000, 1000) - 1.0) < 0.01
    assert abs(smoothed_rate(1000, 500) - 0.5) < 0.01


class _FakeAgent:
    def __init__(self, agent_id: str, semantic: float):
        self.id = agent_id
        self.status = "online"
        self.last_heartbeat = None
        self.capabilities = []
        self._semantic = semantic


def test_low_sample_agent_does_not_dominate():
    # 两个语义分相同的 Agent：a 刚上线 1/1，b 稳定 10/10
    # 平滑后 a=0.667, b=0.923 → b 仍应排在前面
    a = _FakeAgent("newcomer", 0.5)
    b = _FakeAgent("steady", 0.5)
    ranked = rank_candidates(
        [a, b],
        semantic_scores={"newcomer": 0.5, "steady": 0.5},
        success_rates={"newcomer": smoothed_rate(1, 1), "steady": smoothed_rate(10, 10)},
    )
    assert ranked[0].id == "steady"
