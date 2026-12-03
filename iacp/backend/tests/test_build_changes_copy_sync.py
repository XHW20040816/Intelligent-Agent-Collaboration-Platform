"""守护测试：变异目标副本与真实实现保持逐字同步。

scripts/mutation_target_audit.py 是 mutmut 的变异对象，必须与
app/core/audit.py::build_changes 的源码完全一致，否则变异测试的结论
不再适用于真实代码。本测试放在常规 CI 测试集里（mutmut runner 不含它），
防止副本在业务代码演进后悄悄漂移。
"""
import importlib.util
import inspect
from pathlib import Path

from app.core import audit as real_audit

TARGET_PATH = Path(__file__).resolve().parents[1] / "scripts" / "mutation_target_audit.py"


def _load_target_module():
    spec = importlib.util.spec_from_file_location("mutation_target_audit", TARGET_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mutation_target_matches_real_build_changes():
    target = _load_target_module()
    assert inspect.getsource(real_audit.build_changes) == inspect.getsource(
        target.build_changes
    ), (
        "scripts/mutation_target_audit.py 与 app/core/audit.py::build_changes 源码不一致："
        "请把真实实现的函数体原样复制到副本，并删除 backend/.mutmut-cache 后重跑 mutmut"
    )
