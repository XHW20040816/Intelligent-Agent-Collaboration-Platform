import re
import yaml
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import get_db
from app.schemas.skill import SkillConfigCreate, SkillConfigUpdate, SkillConfigResponse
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

    body = match.group(2).strip()

    return {
        "name": frontmatter.get("name", ""),
        "display_name": frontmatter.get("display_name", frontmatter.get("name", "")),
        "description": frontmatter.get("description", ""),
        "content": body,
        "config": frontmatter.get("config", {}),
        "enabled": frontmatter.get("enabled", True) if isinstance(frontmatter.get("enabled"), bool) else True,
    }


@router.get("", response_model=list[SkillConfigResponse])
async def list_skills(db: AsyncSession = Depends(get_db)):
    return await skill_service.list_skills(db)


@router.get("/{skill_id}", response_model=SkillConfigResponse)
async def get_skill(skill_id: str, db: AsyncSession = Depends(get_db)):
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
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="文件编码不支持，请使用 UTF-8")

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
    from app.models.skill import SkillConfig
    from sqlalchemy import select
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
