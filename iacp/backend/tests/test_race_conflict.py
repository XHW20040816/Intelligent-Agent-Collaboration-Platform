"""竞速合并：文件冲突不再静默覆盖、逐条留痕；冲突裁决接口。"""
import asyncio
import uuid

import pytest

from app.core.agent_race import (
    RaceCandidate,
    RaceNoConsensus,
    _merge_outputs,
    run_race,
)


def _candidate(agent_id: str, files: dict, passed: bool = True, warnings: int = 0) -> RaceCandidate:
    return RaceCandidate(agent_id=agent_id, output={"files": files}, passed=passed, warnings=warnings)


def test_merge_outputs_collects_conflicts():
    best = _candidate("agent-a", {"app/main.py": "A-version", "shared.py": "S"})
    other = _candidate("agent-b", {"app/main.py": "B-version", "utils.py": "U"})
    merged, conflicts = _merge_outputs(best, [best, other])
    # 冲突路径保留胜出者内容
    assert merged["files"]["app/main.py"] == "A-version"
    # 非冲突路径正常合并
    assert merged["files"]["utils.py"] == "U"
    # 冲突逐条留痕
    assert len(conflicts) == 1
    assert conflicts[0]["path"] == "app/main.py"
    assert conflicts[0]["winner_agent_id"] == "agent-a"
    assert conflicts[0]["other_agent_id"] == "agent-b"


def test_merge_outputs_no_conflict_when_identical():
    best = _candidate("agent-a", {"main.py": "same"})
    other = _candidate("agent-b", {"main.py": "same"})
    merged, conflicts = _merge_outputs(best, [best, other])
    assert conflicts == []
    assert merged["files"]["main.py"] == "same"


@pytest.mark.asyncio
async def test_run_race_returns_file_conflicts():
    async def dispatch(agent_id: str):
        return {"files": {"main.py": f"impl-{agent_id}"}}

    async def validate(agent_id: str, output):
        class R:
            passed = True
            warnings = []

        return R()

    result = await run_race(["a1", "a2"], dispatch, validate, min_agree=1)
    assert result.passed_count == 2
    assert result.conflict is True
    assert len(result.file_conflicts) == 1
    assert result.file_conflicts[0]["path"] == "main.py"


@pytest.mark.asyncio
async def test_run_race_prefers_longer_output_when_warnings_tie():
    """警告数相同时应选内容更长的候选，而不是最短的。"""

    async def dispatch(agent_id: str):
        return {"code": "short" if agent_id == "a1" else "a much longer implementation"}

    async def validate(agent_id: str, output):
        class R:
            passed = True
            warnings = []

        return R()

    result = await run_race(["a1", "a2"], dispatch, validate, min_agree=1)
    assert result.winner_id == "a2"
    assert len(result.output["code"]) > len("short")


@pytest.mark.asyncio
async def test_run_race_awaits_cancelled_candidates_on_timeout():
    """超时 cancel 后必须 await，确保底层协程清理完成再返回。"""
    cleaned = asyncio.Event()

    async def dispatch(agent_id: str):
        try:
            await asyncio.sleep(5)
        finally:
            cleaned.set()

    async def validate(agent_id: str, output):
        class R:
            passed = True
            warnings = []

        return R()

    with pytest.raises(RaceNoConsensus):
        await run_race(["a1", "a2"], dispatch, validate, timeout=0.01)
    assert cleaned.is_set()


@pytest.mark.asyncio
async def test_race_conflict_persisted_and_resolved():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.config import settings
    from app.models.race_conflict import RaceConflict

    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    task_id = f"t-{uuid.uuid4().hex[:8]}"
    async with factory() as db:
        row = RaceConflict(
            task_id=task_id,
            subtask_id="st-1",
            agent_type="code_agent",
            path="app/main.py",
            winner_agent_id="agent-a",
            other_agent_id="agent-b",
            resolution="winner",
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        assert row.status == "pending"
        row.resolution = "loser"
        row.status = "resolved"
        await db.commit()
        check = (
            await db.execute(
                __import__("sqlalchemy").select(RaceConflict).where(RaceConflict.task_id == task_id)
            )
        ).scalars().first()
        assert check.status == "resolved" and check.resolution == "loser"
    await engine.dispose()
