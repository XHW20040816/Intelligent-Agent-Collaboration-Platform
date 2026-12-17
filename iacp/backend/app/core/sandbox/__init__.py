"""沙箱验证：让"生成完"变成"编译过、测试过"。

已按职责拆成子模块；包本身只做惰性代理：
- `包.名字` 实时转发到拥有它的子模块（不是副本）；
- 对 `包.名字` 打桩会写进该子模块，两种打桩方向都生效；
- `from 包 import 名字` 与拆分前用法一致。
"""
from __future__ import annotations

import sys as _sys
import types as _types

from . import (
    constants,  # noqa: F401
    node,  # noqa: F401
    probe,  # noqa: F401
    python_static,  # noqa: F401
    python_tests,  # noqa: F401
    results,  # noqa: F401
    runtime,  # noqa: F401
    verify,  # noqa: F401
    workspace,  # noqa: F401
)

# ── 兼容层：名字实时解析 + 打桩转发（理由见本文件顶部） ────────────────
_OWNERS = {
    "ProcessLimiter": "runtime",
    "SandboxResult": "results",
    "StageResult": "results",
    "_COMPILE_ERR_RE": "constants",
    "_CONTAINER_SKIP_DIRS": "constants",
    "_CRASH_MARKERS": "constants",
    "_DRIVE_PATH_RE": "constants",
    "_ENV_ALLOWLIST": "constants",
    "_JS_ENTRY_CANDIDATES": "constants",
    "_JS_SERVICE_RE": "constants",
    "_MAX_ERROR_CHARS": "constants",
    "_NODE_BINARIES": "constants",
    "_NODE_NPROC_FLOOR": "constants",
    "_NODE_TEST_FILE_RE": "constants",
    "_PORT_IN_USE_RE": "constants",
    "_PYTEST_FAILED_RE": "constants",
    "_PYTEST_SUMMARY_RE": "constants",
    "_PY_TEST_FILE_RE": "constants",
    "_SERVER_LAUNCH_RE": "constants",
    "_SERVICE_FRAME_RE": "constants",
    "_SKIP_DIRS": "constants",
    "_TSC_ERR_RE": "constants",
    "_compile_node": "node",
    "_compile_python": "python_static",
    "_copy_tree_for_container_ctx": "workspace",
    "_copy_tree_for_sandbox": "workspace",
    "_execute_generated": "runtime",
    "_find_js_entry": "node",
    "_find_node_tests": "node",
    "_find_python_tests": "python_tests",
    "_find_service_file": "probe",
    "_find_tsc": "node",
    "_guess_language": "workspace",
    "_has_requirements": "python_tests",
    "_import_entry": "python_static",
    "_install_host_deps": "python_tests",
    "_is_node_command": "workspace",
    "_is_runtime_crash": "node",
    "_iter_rel_paths": "workspace",
    "_js_service_file": "node",
    "_local_module_exists": "python_static",
    "_module_name_for": "python_static",
    "_parse_compileall": "python_static",
    "_pick_entries": "probe",
    "_pick_ts_config": "node",
    "_pytest_failed_files": "python_tests",
    "_pytest_summary": "python_tests",
    "_pythonpath": "python_tests",
    "_read_entry_text": "probe",
    "_read_package_json": "node",
    "_relativize": "python_static",
    "_run_cmd": "runtime",
    "_run_node_probe": "node",
    "_run_node_tests": "node",
    "_run_probe": "probe",
    "_run_python_tests": "python_tests",
    "_sandbox_env": "workspace",
    "_static_import_check": "python_static",
    "_top_level_modules": "python_static",
    "_truncate": "workspace",
    "_typecheck_ts": "node",
    "verify_project": "verify",
}


def _children():
    prefix = "app.core.sandbox."
    out = []
    for part in ("results", "constants", "workspace", "runtime", "python_static", "python_tests", "probe", "node", "verify"):
        module = _sys.modules.get(prefix + part)
        if module is not None:
            out.append(module)
    return out


def _reader(name: str):
    """读方向的归属模块：先查归属表，再退回"哪个子模块导入过它"。"""
    owner = _OWNERS.get(name)
    if owner:
        return _sys.modules.get("app.core.sandbox." + owner)
    for module in _children():
        if hasattr(module, name):
            return module
    return None


def _writers(name: str) -> list:
    """写方向的模块集合。

    拆分前这些名字只存在于唯一的模块命名空间里，打一次桩就是全局生效。拆包后
    模块级导入（httpx / settings / _finalize_project ...）在每个子模块各有一份
    引用，只改一个子模块就会漏掉其它调用点，所以这里全部改。
    """
    owner = _OWNERS.get(name)
    if owner:
        module = _sys.modules.get("app.core.sandbox." + owner)
        return [module] if module is not None else []
    return [module for module in _children() if hasattr(module, name)]


class _FacadeModule(_types.ModuleType):
    """包命名空间不存副本：读走子模块，写也写子模块。"""

    def __getattr__(self, name: str):
        module = _reader(name)
        if module is not None:
            return getattr(module, name)
        raise AttributeError("module app.core.sandbox has no attribute " + repr(name))

    def __setattr__(self, name: str, value) -> None:
        targets = _writers(name)
        if targets:
            for module in targets:
                setattr(module, name, value)
            return
        super().__setattr__(name, value)


_sys.modules[__name__].__class__ = _FacadeModule
