"""构建期供应链护栏：把已有的哈希锁与精确版本约束固化为回归检查。"""
from pathlib import Path

IACP_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = IACP_ROOT / "backend"


def _source(relative_path: str) -> str:
    return (IACP_ROOT / relative_path).read_text(encoding="utf-8")


def _requirement_lines(relative_path: str) -> list[str]:
    lines = []
    for line in (IACP_ROOT / relative_path).read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            lines.append(text)
    return lines


def test_python_production_images_require_hash_verified_install():
    """后端与 Agent 镜像必须走 --require-hashes，且不得追加额外索引。"""
    for dockerfile in ("backend/Dockerfile", "agents/Dockerfile"):
        src = _source(dockerfile)
        assert "--require-hashes" in src, f"{dockerfile} 未启用哈希校验"
        assert "PIP_INDEX_URL=https://pypi.org/simple" in src
        assert "--extra-index-url" not in src, f"{dockerfile} 不允许追加私有索引"
        assert "--retries 10" in src and "--timeout 60" in src


def test_python_hash_locks_contain_full_transitive_hashes():
    """哈希锁必须覆盖完整依赖树，不能只有直接依赖。"""
    for lockfile in (
        "backend/requirements.lock",
        "backend/requirements-pro.lock",
        "agents/shared/requirements.lock.txt",
    ):
        lines = _requirement_lines(lockfile)
        hash_count = sum("--hash=sha256:" in line for line in lines)
        pin_count = sum("==" in line for line in lines)
        assert hash_count > 500, f"{lockfile} 的 sha256 条目不足：{hash_count}"
        assert pin_count > 20, f"{lockfile} 的精确版本条目不足：{pin_count}"
        assert not any(
            line.startswith(("-e", "git+", "http://", "https://", "file:"))
            for line in lines
        ), f"{lockfile} 不允许本地路径或远端直接依赖"


def test_pro_images_install_from_hash_lock():
    """Pro 可选依赖必须从独立哈希锁安装，不能回退到未哈希的输入清单。"""
    for dockerfile in ("backend/Dockerfile", "agents/Dockerfile"):
        src = _source(dockerfile)
        assert "-r requirements-pro.lock" in src, f"{dockerfile} 未使用 Pro 哈希锁"
        assert "-r requirements-pro.txt -c requirements-base-constraints.txt" not in src


def test_pro_lock_pipeline_is_reproducible():
    """锁生成脚本与 CI 必须覆盖 Pro 哈希锁。"""
    script = (IACP_ROOT / "scripts" / "lock_requirements.py").read_text(
        encoding="utf-8"
    )
    assert "compile_pro_lock" in script
    assert "manylinux_2_28_x86_64" in script
    workflow = (
        IACP_ROOT.parent / ".github" / "workflows" / "dependency-lock.yml"
    ).read_text(encoding="utf-8")
    assert "iacp/backend/requirements-pro.lock" in workflow
    assert "uv>=0.13" in workflow


def test_optional_pro_dependencies_are_exact_pins():
    """Pro 输入清单必须精确版本且禁止路径/URL 依赖。"""
    lines = _requirement_lines("backend/requirements-pro.txt")
    assert lines
    for line in lines:
        assert "==" in line, f"Pro 依赖未精确锁版本：{line}"
        assert " @ " not in line, f"Pro 依赖不允许直接 URL：{line}"
        assert not line.startswith(
            ("-e", "git+", "http://", "https://", "file:", "--index-url", "-i ")
        ), f"Pro 依赖不允许自定义源或本地路径：{line}"


def test_frontend_image_uses_lockfile_install():
    """前端构建必须使用 npm ci，确保 package-lock.json 的完整性哈希生效。"""
    src = _source("frontend/Dockerfile")
    assert "COPY package.json package-lock.json" in src
    assert "npm ci" in src
    assert "npm install" not in src
