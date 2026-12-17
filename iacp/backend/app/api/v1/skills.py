import re

import yaml
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.models.skill import SkillConfig
from app.schemas.skill import SkillConfigCreate, SkillConfigResponse, SkillConfigUpdate
from app.services import skill_service

router = APIRouter(prefix="/skills", tags=["skills"])


def _parse_skill_md(content: str) -> dict:
    """解析 SKILL.md 文件：提取 YAML frontmatter 和 markdown body。"""
    # 匹配 YAML frontmatter: 以 `---` 开头和结尾
    match = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', content, re.DOTALL)
    if not match:
        # 没有 frontmatter，整个文件作为 content，name 从文件名提取
        return {"content": content.strip()}

    try:
        frontmatter = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        frontmatter = {}

    # safe_load 对空内容返回 None，对标量/列表返回非 dict；
    # 未校验就 .get() 会抛 AttributeError -> HTTP 500。统一按空字典处理。
    if not isinstance(frontmatter, dict):
        frontmatter = {}

    body = match.group(2).strip()

    def _text(key: str, default: str = "") -> str:
        # 字段类型错误（如 name: 123、name: [a,b]）不能污染 SkillConfigCreate
        value = frontmatter.get(key)
        return value if isinstance(value, str) else default

    name = _text("name")
    config = frontmatter.get("config")
    if not isinstance(config, dict):
        config = {}

    return {
        "name": name,
        "display_name": _text("display_name", name),
        "description": _text("description"),
        "content": body,
        "config": config,
        "enabled": frontmatter.get("enabled", True) if isinstance(frontmatter.get("enabled"), bool) else True,
    }


@router.get("", response_model=list[SkillConfigResponse])
async def list_skills(
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_permission("agent:manage")),
):
    # content/config 是技能管理数据，可能含模型参数或内部凭据；普通用户
    # 只需要 /skills/triggers 的名字+简介，不应拿到全量正文。
    return await skill_service.list_skills(db)


@router.get("/triggers")
async def list_skill_triggers(db: AsyncSession = Depends(get_db)):
    """可用技能的触发词清单（给需求输入框做快捷插入）。

    只返回名字与简介，不带 content：技能正文动辄上万字符，前端只是为了
    让用户知道可以写 `@技能名`，没必要拉全量。
    注意路由顺序——必须定义在 `/{skill_id}` 之前，否则 "triggers" 会被当成 ID。
    """
    from app.core.skill_loader import describe_skills, load_enabled_skills

    skills = await load_enabled_skills(db, agent_type=None)
    described = describe_skills(skills)

    # 补上简介（load_enabled_skills 不查 description，避免多一次映射）
    rows = await db.execute(
        select(SkillConfig.name, SkillConfig.description).where(
            SkillConfig.enabled.is_(True)
        )
    )
    desc_by_name = {name: (desc or "") for name, desc in rows.all()}
    for item in described:
        text = desc_by_name.get(item["name"], "")
        item["description"] = text[:120]
    return described


@router.get("/{skill_id}", response_model=SkillConfigResponse)
async def get_skill(
    skill_id: str,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_permission("agent:manage")),
):
    skill = await skill_service.get_skill(db, skill_id)
    if skill is None:
        raise HTTPException(status_code=404, detail="技能配置不存在")
    return skill


@router.post("", response_model=SkillConfigResponse, status_code=201)
async def create_skill(data: SkillConfigCreate, db: AsyncSession = Depends(get_db)):
    return await skill_service.create_skill(db, data)


@router.put("/{skill_id}", response_model=SkillConfigResponse)
async def update_skill(skill_id: str, data: SkillConfigUpdate, db: AsyncSession = Depends(get_db)):
    skill = await skill_service.update_skill(db, skill_id, data)
    if skill is None:
        raise HTTPException(status_code=404, detail="技能配置不存在")
    return skill


@router.delete("/{skill_id}")
async def delete_skill(skill_id: str, db: AsyncSession = Depends(get_db)):
    ok = await skill_service.delete_skill(db, skill_id)
    if not ok:
        raise HTTPException(status_code=404, detail="技能配置不存在")
    return {"deleted": True}


@router.post("/{skill_id}/toggle", response_model=SkillConfigResponse)
async def toggle_skill(skill_id: str, db: AsyncSession = Depends(get_db)):
    skill = await skill_service.toggle_skill(db, skill_id)
    if skill is None:
        raise HTTPException(status_code=404, detail="技能配置不存在")
    return skill


@router.post("/upload", response_model=SkillConfigResponse, status_code=201)
async def upload_skill_file(file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    """上传 SKILL.md 文件，自动解析 YAML frontmatter 并创建/更新技能配置。"""
    if not file.filename or not file.filename.endswith('.md'):
        raise HTTPException(status_code=400, detail="仅支持 .md 文件上传")

    max_bytes = 1024 * 1024
    declared = getattr(file, "size", None)
    if declared and declared > max_bytes:
        raise HTTPException(status_code=413, detail="SKILL.md 不能超过 1MB")
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail="SKILL.md 不能超过 1MB")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as _exc:
        raise HTTPException(status_code=400, detail="文件编码不支持，请使用 UTF-8") from _exc

    parsed = _parse_skill_md(text)

    if not parsed.get("name"):
        # 从文件名提取 name
        name = file.filename.replace(".md", "").replace(" ", "_").lower()
        parsed["name"] = name

    if not parsed.get("display_name"):
        parsed["display_name"] = parsed["name"]

    if not parsed.get("content"):
        parsed["content"] = text.strip()

    # 如果 name 已存在则更新，否则创建
    result = await db.execute(select(SkillConfig).where(SkillConfig.name == parsed["name"]))
    existing = result.scalar_one_or_none()

    if existing:
        existing.display_name = parsed["display_name"]
        existing.description = parsed["description"]
        existing.content = parsed["content"]
        existing.config = parsed["config"]
        existing.enabled = parsed["enabled"]
        await db.commit()
        await db.refresh(existing)
        return existing
    else:
        data = SkillConfigCreate(**{k: v for k, v in parsed.items() if k in SkillConfigCreate.model_fields})
        return await skill_service.create_skill(db, data)
