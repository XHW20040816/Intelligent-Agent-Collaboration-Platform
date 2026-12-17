# -*- coding: utf-8 -*-
"""ZIP 内容级检测：嵌套压缩包递归检查与可执行内容识别。

已有防护（projects.py 解压路径）只做扩展名白名单、条目数上限与按真实
写入字节的解压炸弹限流；本模块补齐内容级两件事：

1. 嵌套归档递归：zip 里再套 zip/tar/7z 时逐层检查，超过 ``zip_max_nested_depth``
   直接拒绝——解压炸弹最常用的载体就是层层嵌套的归档；
2. 可执行内容识别：条目字节流里出现 PE（MZ）/ELF/Mach-O 魔数即拒绝，
   白名单拦不住改名为 .txt 的二进制载荷。

所有检查在解压**之前**对原始归档进行，异常一律抛 HTTPException(400/413)。
"""
from __future__ import annotations

import io
import tempfile
import zipfile
from pathlib import Path

from fastapi import HTTPException

ARCHIVE_SUFFIXES = (".zip", ".tar", ".gz", ".tgz", ".7z", ".rar")
EXECUTABLE_MAGICS = (b"MZ", b"\x7fELF", b"\xfe\xed\xfa", b"\xcf\xfa\xed\xfe")

# 嵌套归档检查时的读取上限：只检内容不落盘，防检查环节本身被炸弹拖垮
MAX_NESTED_READ_BYTES = 20 * 1024 * 1024


def _is_nested_archive(name: str) -> bool:
    lower = name.lower()
    return lower.endswith(ARCHIVE_SUFFIXES)


def _looks_executable(head: bytes) -> bool:
    return any(head.startswith(magic) for magic in EXECUTABLE_MAGICS)


def inspect_zip_safety(
    zip_path: Path | str,
    max_depth: int = 2,
    reject_executables: bool = True,
    _current_depth: int = 0,
    _label: str = "",
) -> dict:
    """递归检查 zip 的嵌套深度与可执行内容，返回摘要；违规直接抛 400/413。"""
    path = Path(zip_path)
    findings: dict = {"entries": 0, "max_depth": _current_depth, "nested": [], "executables": []}
    try:
        zf = zipfile.ZipFile(path if _current_depth == 0 else io.BytesIO(path.read_bytes()))
    except zipfile.BadZipFile as _exc:
        if _current_depth == 0:
            raise HTTPException(status_code=400, detail="上传文件不是合法的 zip 压缩包") from _exc
        return findings  # 嵌套层损坏归档只记录，不放大异常
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        findings["entries"] += len(infos)
        for info in infos:
            name = f"{_label}{info.filename}"
            # 说明：只有 *.zip 能被 ZipFile 真正读入并递归做内容级检查；
            # 嵌套的 .tar/.tar.gz/.7z 到这里只会被计入层级（超限即拒），
            # 其内部文件不解包，因此也不会被解压到项目目录，不存在执行面。
            is_archive = _is_nested_archive(info.filename or "")
            if not is_archive and reject_executables:
                try:
                    with zf.open(info, "r") as src:
                        head = src.read(4)
                except (zipfile.BadZipFile, RuntimeError, OSError):
                    continue
                if _looks_executable(head):
                    findings["executables"].append(name)
                    raise HTTPException(
                        status_code=400,
                        detail=f"压缩包内检测到可执行内容，已拒绝: {name}",
                    )
            if is_archive and _current_depth + 1 > max_depth:
                findings["nested"].append(name)
                raise HTTPException(
                    status_code=400,
                    detail=f"压缩包嵌套层级超过上限 {max_depth}: {name}",
                )
            if is_archive:
                # 递归检查嵌套归档（受读取上限保护）
                try:
                    with zf.open(info, "r") as src:
                        data = src.read(MAX_NESTED_READ_BYTES + 1)
                except (zipfile.BadZipFile, RuntimeError, OSError):
                    continue
                if len(data) > MAX_NESTED_READ_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"嵌套归档过大，检查中止: {name}",
                    )
                suffix = ".zip" if (info.filename or "").lower().endswith(".zip") else ".tar"
                # 探针写进程 CWD 时，容器根只读会 500，也可能与业务文件撞名。
                # 统一写系统临时目录，并保留临时文件名避免并发冲突。
                with tempfile.NamedTemporaryFile(
                    prefix=f"_zip_probe_{_current_depth}_", suffix=suffix, delete=False
                ) as handle:
                    probe = Path(handle.name)
                try:
                    probe.write_bytes(data)
                    nested = inspect_zip_safety(
                        probe, max_depth, reject_executables,
                        _current_depth + 1, f"{name}/",
                    )
                    findings["nested"].append(f"{name} ({nested['entries']} entries)")
                    findings["max_depth"] = max(findings["max_depth"], nested["max_depth"])
                    findings["entries"] += nested["entries"]
                finally:
                    try:
                        probe.unlink(missing_ok=True)
                    except OSError:
                        pass
    return findings
