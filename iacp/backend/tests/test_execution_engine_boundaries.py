"""执行引擎结构护栏：守住拆分后的规模与职责边界。

拆分后 ``execution_engine`` 是包：单文件上限压到子模块级，总量仍取旧口径防止
职责被"拆成十个大文件"的方式重新堆回来。
"""
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app" / "core"
ENGINE_PATH = APP / "execution_engine"
ENGINE_INIT = ENGINE_PATH / "__init__.py"
IO_PATH = APP / "execution_project_io.py"

# 单子模块上限：现有最大的是 subtask.py（子任务主流程），留少量注释缓冲。
MAX_PART_LINES = 900
# 包总量上限：拆分前 1649 行，现 1981 行（各子模块头部导入与文档开销），留约 10% 余量。
MAX_TOTAL_LINES = 2200


def _part_files() -> list[Path]:
    return sorted(p for p in ENGINE_PATH.glob("*.py"))


def test_execution_engine_parts_are_size_bounded():
    for path in _part_files():
        line_count = sum(1 for _ in path.open("r", encoding="utf-8"))
        assert line_count <= MAX_PART_LINES, (
            f"{path.name} 已达 {line_count} 行，超过子模块上限 {MAX_PART_LINES}；"
            "请继续按职责拆分，不要堆回单个子模块。"
        )
    total = sum(sum(1 for _ in p.open("r", encoding="utf-8")) for p in _part_files())
    assert total <= MAX_TOTAL_LINES, f"execution_engine 包已达 {total} 行，超过总量上限 {MAX_TOTAL_LINES}"


def test_execution_engine_records_split_plan():
    source = ENGINE_INIT.read_text(encoding="utf-8")
    assert "上下文装配/证据调度" in source
    assert "产物落盘与最终化" in source
    assert "自愈重跑" in source
    assert "竞速" in source and "Agent 调用" in source


def test_project_io_module_holds_extracted_duties():
    """产物落盘职责确已落到独立模块，且引擎包不再重复定义。"""
    io_source = IO_PATH.read_text(encoding="utf-8")
    engine_source = "\n".join(p.read_text(encoding="utf-8") for p in _part_files())
    for name in (
        "_collect_planned",
        "_persist_planned",
        "_flush_subtask_output",
        "_finalize_project",
        "_settle_aborted_project",
        "_save_code_to_project",
    ):
        assert f"def {name}(" in io_source, f"{name} 未落到 execution_project_io.py"
        # 引擎包内只允许兼容 import，不允许再次定义函数体
        assert f"def {name}(" not in engine_source, f"{name} 在两处重复定义"


def test_historical_imports_still_resolve():
    """拆分不能破坏历史导入面：所有名字仍可从 execution_engine 导入且为同一对象。"""
    from app.core import execution_engine as ee
    from app.core import execution_project_io as io

    for name in (
        "_node_label",
        "_collect_planned",
        "_persist_planned",
        "_flush_subtask_output",
        "_settle_aborted_project",
        "_finalize_project",
        "_status_message",
        "_save_code_to_project",
    ):
        assert getattr(ee, name) is getattr(io, name), f"{name} 重导出不是同一对象"


def test_patching_package_reaches_submodule():
    """拆包后打桩方向一致性：打包装上的名字，子模块内部调用必须看到。"""
    import asyncio

    from app.core import execution_engine as ee

    original = ee.subtask._record_message_sync

    def fake(*args, **kwargs):  # pragma: no cover - 只验证打桩生效
        return None

    ee._record_message_sync = fake  # __setattr__ 转发到 subtask
    try:
        assert ee.subtask._record_message_sync is fake
        assert ee._record_message_sync is fake
    finally:
        ee._record_message_sync = original
    assert asyncio.iscoroutinefunction(ee.subtask._execute_subtask)
