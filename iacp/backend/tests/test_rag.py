import pytest

from app.core import rag


@pytest.mark.asyncio
async def test_index_execution_result_includes_multifile_content(monkeypatch):
    captured = {}

    class FakeVector:
        def tolist(self):
            return [0.1, 0.2]

    class FakeModel:
        def encode(self, texts, normalize_embeddings=False):
            captured["document"] = texts[0]
            return FakeVector()

    class FakeCollection:
        def upsert(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(rag, "_get_model", lambda: FakeModel())
    monkeypatch.setattr(rag, "_get_collection", lambda: FakeCollection())

    doc_id = await rag.index_execution_result(
        "code_agent",
        "生成多文件项目",
        {
            "files": {
                "src/main.py": "print('indexed code')",
                "_language": "python",
            },
            "language": "python",
        },
        task_id="task-1",
    )

    assert doc_id
    assert "files/src/main.py" in captured["document"]
    assert "indexed code" in captured["document"]
    assert "_language" not in captured["document"]
