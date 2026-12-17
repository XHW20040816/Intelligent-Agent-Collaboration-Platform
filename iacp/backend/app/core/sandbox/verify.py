"""`sandbox` 的 verify 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

from loguru import logger

from app.config import settings

from . import node, probe, python_static, python_tests, results, runtime, workspace


async def verify_project(
    project_dir: Path | str,
    *,
    language: str = "",
    entry_points: list[str] | None = None,
    allow_run: bool | None = None,
    timeout: int | None = None,
) -> results.SandboxResult:
    """对项目目录做编译 + 导入 + 测试 + （可选）启动验证。

    任何异常都收敛成"验证未通过 + 原因"，绝不向外抛：验证是后置副作用，
    不能因为它把已经跑完的任务判成崩溃。
    """
    started = time.monotonic()
    root_src = Path(project_dir)
    if not root_src.is_dir():
        result = results.SandboxResult(
            ok=True, language=language or "unknown",
            stages=[results.StageResult("compile", True, skipped="项目目录不存在")],
        )
        # 什么都没验证 → 必须记入 degraded，否则上层会把它写成"编译验证通过"
        result.degraded.append("项目目录不存在，未做编译验证")
        return result

    files = workspace._iter_rel_paths(root_src)
    lang = (language or "").lower() or workspace._guess_language(files)
    if lang in ("py",):
        lang = "python"
    if lang in ("js", "jsx"):
        lang = "javascript"
    if lang in ("ts", "tsx"):
        lang = "typescript"

    result = results.SandboxResult(ok=True, language=lang)
    if not settings.sandbox_enabled:
        result.stages.append(results.StageResult("compile", True, skipped="沙箱验证已关闭"))
        # "关掉验证"和"验证通过"是两件事：不记 degraded，项目页会写着
        # "编译验证通过"——一个从来没跑过的结论。
        result.degraded.append("沙箱验证已关闭，未做编译验证")
        return result
    if lang not in ("python", "javascript", "typescript"):
        result.stages.append(
            results.StageResult("compile", True, skipped=f"暂不支持 {lang} 的编译验证")
        )
        # Java/Go/C++/未知语言：一个字都没编译过。给 ok=True 且不标 degraded，
        # 项目直接被判成 ready + "编译验证通过"，与 TS 的 node --check 假阳性同类。
        result.degraded.append(f"暂不支持 {lang} 的编译验证")
        result.duration_ms = int((time.monotonic() - started) * 1000)
        return result

    total_timeout = max(20, int(timeout or settings.sandbox_timeout))
    tmp_dir = Path(tempfile.mkdtemp(prefix="iacp_sandbox_"))
    try:
        copied = workspace._copy_tree_for_sandbox(root_src, tmp_dir)
        if copied == 0:
            result.stages.append(results.StageResult("compile", True, skipped="项目为空"))
            result.degraded.append("项目目录为空，未做编译验证")
            return result

        if lang == "python":
            compile_stage = await python_static._compile_python(tmp_dir, total_timeout)
            broken = [
                w.split(":", 1)[1] for w in compile_stage.warnings if w.startswith("__broken__:")
            ]
            compile_stage.warnings = [
                w for w in compile_stage.warnings if not w.startswith("__broken__:")
            ]
            # compileall 的路径可能是绝对路径或 ./ 开头，统一转回项目相对路径
            rel_broken = [python_static._relativize(path, tmp_dir) for path in broken]
            result.broken_files.extend(rel_broken)
            result.stages.append(compile_stage)
            # compileall 真跑过了（无论成败），这就是一次真实编译
            result.verified = True

            if compile_stage.ok:
                # 静态导入检查：不执行生成代码，但能判出"内部模块缺失"
                static_stage, static_broken = python_static._static_import_check(tmp_dir)
                result.stages.append(static_stage)
                result.broken_files.extend(static_broken)

                # 真正跑生成的测试：这是"代码能 import"与"功能正确"之间
                # 唯一可自动化的证据。测试失败会进入 broken_files，触发修复轮。
                # 没有测试文件时不新增阶段，保持"编译验证通过"的原口径。
                test_files = python_tests._find_python_tests(tmp_dir)

                # 宿主路径补装依赖：带第三方库的项目不再因为主机没装包而
                # 把 import/测试全部降级；装不上则明确标注"未完整验证"。
                should_run = settings.sandbox_run_enabled if allow_run is None else allow_run
                entries = probe._pick_entries(tmp_dir, entry_points)
                needs_deps = (
                    (settings.sandbox_test_enabled and bool(test_files))
                    or settings.sandbox_import_exec
                    or (should_run and bool(entries))
                )
                deps_stage: results.StageResult | None = None
                deps_dir = ""
                if settings.sandbox_install_deps and needs_deps:
                    deps_stage, deps_dir = await python_tests._install_host_deps(
                        tmp_dir,
                        max(20, min(settings.sandbox_install_timeout, total_timeout)),
                    )
                    if deps_stage is not None:
                        result.stages.append(deps_stage)
                deps_ok = deps_stage is None or (
                    deps_stage.ok
                    and not deps_stage.skipped
                    and not deps_stage.degraded
                )
                if not deps_ok:
                    result.degraded.append(
                        "依赖未就绪，跳过 import/测试/启动验证（环境问题，不判代码 broken）"
                    )

                if settings.sandbox_test_enabled and static_stage.ok and test_files and deps_ok:
                    test_stage, test_broken = await python_tests._run_python_tests(
                        tmp_dir,
                        test_files,
                        max(10, min(settings.sandbox_test_timeout, total_timeout)),
                        deps_dir=deps_dir,
                    )
                    result.stages.append(test_stage)
                    result.broken_files.extend(test_broken)

                # 真实执行导入是可选加强项（会跑模块顶层代码），默认关闭
                if settings.sandbox_import_exec and static_stage.ok and deps_ok:
                    for entry in probe._pick_entries(tmp_dir, entry_points):
                        stage = await python_static._import_entry(
                            tmp_dir, entry, min(45, total_timeout), deps_dir=deps_dir
                        )
                        result.stages.append(stage)
                        if not stage.ok:
                            result.broken_files.append(entry)

                if should_run and entries and deps_ok:
                    for entry in entries[:1]:
                        stage = await probe._run_probe(
                            tmp_dir, entry, max(3, settings.sandbox_run_timeout),
                            deps_dir=deps_dir,
                        )
                        result.stages.append(stage)
                        if not stage.ok:
                            result.broken_files.append(entry)
                elif should_run and entries and not deps_ok:
                    result.degraded.append("依赖未就绪，未做启动验证")
                else:
                    # "没跑过"必须说出来。默认配置下 RUN 是关的，不记录就说不清验没验过，
                    # 项目页就写着"编译验证通过"，用户以为"能起来"已经验过了。
                    service_file = probe._find_service_file(tmp_dir, entries)
                    if service_file:
                        result.degraded.append(
                            "未做启动验证（SANDBOX_RUN_ENABLED=false）："
                            f"{service_file} 看起来是要长期运行的服务，但这一轮只编译过，"
                            "没有真正启动过"
                        )
                    elif should_run:
                        result.degraded.append(
                            "开启启动验证但未找到可识别的入口文件（main.py/app.py…）"
                        )
        elif lang == "typescript":
            # TS：先做真正的类型检查（只有它才能发现"少传参数/字段写错"）
            ts_stage, ts_broken, degraded = await node._typecheck_ts(root_src, total_timeout)
            result.stages.append(ts_stage)
            result.broken_files.extend(ts_broken)
            if degraded:
                result.degraded.append(degraded)
            else:
                result.verified = True
            # JS 文件仍然过一遍 node --check（tsc 不管 .js 的语法细节由 node 兜底）
            js_stage = await node._compile_node(tmp_dir, total_timeout)
            if not js_stage.skipped or js_stage.errors:
                result.stages.append(js_stage)
                if not js_stage.ok:
                    result.broken_files.extend(
                        e.split(":", 1)[0] for e in js_stage.errors if ":" in e
                    )

            if (
                settings.sandbox_test_enabled
                and ts_stage.ok
                and js_stage.ok
                and node._find_node_tests(root_src)
            ):
                test_stage, test_broken = await node._run_node_tests(
                    root_src,
                    max(10, min(settings.sandbox_test_timeout, total_timeout)),
                )
                result.stages.append(test_stage)
                result.broken_files.extend(test_broken)

            # 启动验证：tsc --noEmit 通过不等于 express 服务能起来。
            # 在原始目录启动（沙箱副本跳过了 node_modules，无法 require 依赖）。
            should_run = settings.sandbox_run_enabled if allow_run is None else allow_run
            node_code, _, _ = await runtime._run_cmd(
                ["node", "--version"], cwd=root_src, timeout=15
            )
            node_available = node_code == 0
            entry, note = node._find_js_entry(root_src)
            if should_run:
                if not node_available:
                    result.degraded.append("环境缺少 node，未做启动验证")
                elif not entry:
                    result.degraded.append("未找到可启动的 JS 入口，未做启动验证")
                elif note == "ts-source":
                    result.degraded.append(
                        "入口是 .ts 源文件，node 无法直接启动（需先编译），未做启动验证"
                    )
                else:
                    stage = await node._run_node_probe(
                        root_src, entry, max(3, settings.sandbox_run_timeout)
                    )
                    result.stages.append(stage)
                    if not stage.ok:
                        result.broken_files.append(entry)
            elif node_available:
                service = node._js_service_file(root_src)
                if service:
                    result.degraded.append(
                        f"未做启动验证（SANDBOX_RUN_ENABLED=false）：{service} "
                        "看起来是要长期运行的服务，但这一轮只编译过"
                    )
        else:
            stage = await node._compile_node(tmp_dir, total_timeout)
            result.stages.append(stage)
            if not stage.skipped:
                result.verified = True
            if not stage.ok:
                result.broken_files.extend(
                    e.split(":", 1)[0] for e in stage.errors if ":" in e
                )
            if (
                settings.sandbox_test_enabled
                and stage.ok
                and node._find_node_tests(root_src)
            ):
                test_stage, test_broken = await node._run_node_tests(
                    root_src,
                    max(10, min(settings.sandbox_test_timeout, total_timeout)),
                )
                result.stages.append(test_stage)
                result.broken_files.extend(test_broken)
    except Exception as exc:  # 验证自身出错不能影响任务
        logger.warning(f"[Sandbox] 验证异常（按未通过处理）: {exc}")
        result.stages.append(results.StageResult("compile", False, errors=[f"验证过程异常: {exc}"]))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    result.ok = all(s.ok for s in result.stages)
    # 各阶段自报的"没验到"原因统一收进 result.degraded：只要有一处没真验，
    # 结论就不能是"编译验证通过"。
    for stage in result.stages:
        if stage.degraded and stage.degraded not in result.degraded:
            result.degraded.append(stage.degraded)
    result.broken_files = list(dict.fromkeys(f for f in result.broken_files if f))
    result.duration_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        f"[Sandbox] {lang} 验证 {'通过' if result.ok else '未通过'} "
        f"({result.duration_ms}ms, {len(result.stages)} 个阶段)"
    )
    return result
