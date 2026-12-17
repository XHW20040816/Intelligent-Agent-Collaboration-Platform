"""覆盖率补充：应用 lifespan 启停主路径。

用 Starlette TestClient 触发 startup/shutdown，覆盖 schema 检查、权限 seed、
孤儿任务回收与后台维护 loop 的装配逻辑；不连接外部 LLM/Kafka/Neo4j。
"""
from fastapi.testclient import TestClient

from app.main import app


def test_app_startup_and_shutdown():
    with TestClient(app) as client:
        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        assert "status" in resp.json()
