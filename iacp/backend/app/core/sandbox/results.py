"""`sandbox` 的 results 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class StageResult:
    name: str
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped: str = ""
    # 本阶段"因为环境/语言不支持而没真验"的原因。带上它，上层才不会把
    # skipped 的阶段当成"验证通过"。
    degraded: str = ""

    def to_dict(self) -> dict:
        data = {"name": self.name, "ok": self.ok}
        if self.errors:
            data["errors"] = self.errors[:10]
        if self.warnings:
            data["warnings"] = self.warnings[:10]
        if self.skipped:
            data["skipped"] = self.skipped
        if self.degraded:
            data["degraded"] = self.degraded
        return data


@dataclass
class SandboxResult:
    ok: bool
    language: str
    stages: list[StageResult] = field(default_factory=list)
    duration_ms: int = 0
    # 编译/导入失败的文件 → 用来定位是哪次生成的产物，便于回灌重试
    broken_files: list[str] = field(default_factory=list)
    # 验证强度不足的原因（没装 tsc、缺依赖…）。ok=True 但有 degraded 时，
    # 语义是"语法/编译过了，但没做完整验证"，不能说成"验证通过"。
    degraded: list[str] = field(default_factory=list)
    # 是否真的跑过一次编译/类型检查。False 表示这一轮什么都没验
    # （语言不支持、目录为空、开关关闭…），此时 ok=True 只代表"没发现问题"，
    # 不代表"验证通过"。
    verified: bool = False

    def to_dict(self) -> dict:
        data = {
            "ok": self.ok,
            "language": self.language,
            "verified": self.verified,
            "duration_ms": self.duration_ms,
            "stages": [s.to_dict() for s in self.stages],
            "broken_files": self.broken_files[:20],
            "errors": [e for s in self.stages for e in s.errors][:10],
            "warnings": [w for s in self.stages for w in s.warnings][:10],
        }
        if self.degraded:
            data["degraded"] = self.degraded[:5]
        return data

    def summary(self) -> str:
        """一行结论，写进项目状态与日志。"""
        if self.ok:
            if not self.verified:
                reason = "；".join(self.degraded) or "没有可验证的内容"
                return f"未做编译验证（{reason}）"
            if self.degraded:
                return "编译通过，但未完成完整验证（" + "；".join(self.degraded) + "）"
            test_stage = next((s for s in self.stages if s.name == "test"), None)
            if (
                test_stage is not None
                and test_stage.ok
                and not test_stage.skipped
                and not test_stage.degraded
            ):
                return "编译与测试验证通过"
            return "编译验证通过"
        parts = []
        for stage in self.stages:
            if stage.errors:
                parts.append(f"{stage.name}: {stage.errors[0]}")
        return "；".join(parts)[:500] or "编译验证未通过"
