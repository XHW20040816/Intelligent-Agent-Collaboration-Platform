"""创建答辩演示用的超级账号（role=admin，拥有全部功能）。

用途：答辩现场需要一个"能进所有页面、能点所有按钮"的账号，而生产默认关闭
自助注册、首个管理员又绑定 BOOTSTRAP_ADMIN_TOKEN。本脚本直接在数据库层
建号/重置号，不经过注册接口，因此也不受注册开关与邀请码限制。

用法：
    # 本机 / 能连数据库的环境（backend 依赖已安装）
    python iacp/scripts/create_demo_admin.py --username demo_admin

    # 集群内（数据库端口不对外时），脚本从 stdin 读入
    kubectl exec -i -n iacp deploy/iacp-api -- python - --username demo_admin \
        < iacp/scripts/create_demo_admin.py

    # 演示结束删除（管理员不能在 Users 页被禁用，必须走这里）
    python iacp/scripts/create_demo_admin.py --delete --username demo_admin

行为：
- 账号不存在：创建并设为 admin/active，关闭 MFA；
- 账号已存在：重置密码、提为 admin、恢复 active、关闭 MFA，并撤销其全部
  refresh token（演示账号不继承任何旧登录态）；
- 密码优先取 --password；未提供时随机生成，只在终端打印一次，不落盘、不写日志；
- ENVIRONMENT=production 时必须显式加 --yes，避免误在生产留下后门账号。
"""
from __future__ import annotations

import argparse
import asyncio
import secrets
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if (BACKEND_DIR / "app").is_dir():
    sys.path.insert(0, str(BACKEND_DIR))

# 去掉 0/O、1/l/I 等易混淆字符，便于现场口述与输入
_PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def _default_password() -> str:
    """生成看起来像"初始口令"的随机密码：Iacp@ + 10 位混合字符。

    比纯随机串好读、好输入，熵约 58bit，配合登录限流足以抵抗在线爆破。
    """
    return "Iacp@" + "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(10))


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


async def main() -> int:
    parser = argparse.ArgumentParser(description="创建/删除答辩演示超级账号")
    parser.add_argument("--username", default="demo_admin")
    parser.add_argument("--password", default="", help="留空则随机生成并只打印一次")
    parser.add_argument("--nickname", default="Demo Admin")
    parser.add_argument("--delete", action="store_true", help="删除该账号（演示结束后清理）")
    parser.add_argument("--yes", action="store_true", help="生产环境必须显式确认")
    args = parser.parse_args()

    import app.models  # noqa: F401 - 确保所有模型注册到 Base.metadata
    from sqlalchemy import delete, select, update

    from app.config import settings
    from app.db import async_session
    from app.models.refresh_token import RefreshToken
    from app.models.user import User
    from app.services.auth_service import _hash_password

    if settings.environment == "production" and not args.yes:
        return _fail(
            "当前 ENVIRONMENT=production：演示超管会绕过常规权限边界。\n"
            "确认要创建/删除请加 --yes，并在演示结束后立即执行 --delete。"
        )

    async with async_session() as db:
        user = (
            await db.execute(select(User).where(User.username == args.username))
        ).scalars().first()

        if args.delete:
            if user is None:
                print(f"账号不存在，无需删除: {args.username}")
                return 0
            await db.execute(delete(RefreshToken).where(RefreshToken.user_id == user.id))
            await db.delete(user)
            await db.commit()
            print(f"已删除账号: {args.username}")
            return 0

        password = args.password or _default_password()
        if len(password) < 8:
            return _fail("密码至少 8 位")
        if len(password.encode("utf-8")) > 72:
            return _fail("密码超过 bcrypt 72 字节上限，请缩短")

        password_hash = _hash_password(password)
        if user is None:
            user = User(
                username=args.username,
                nickname=args.nickname,
                email="",
                role="admin",
                status="active",
                password_hash=password_hash,
                mfa_enabled=False,
                mfa_secret=None,
            )
            db.add(user)
            action = "已创建"
        else:
            user.role = "admin"
            user.status = "active"
            user.password_hash = password_hash
            user.mfa_enabled = False
            user.mfa_secret = None
            await db.execute(
                update(RefreshToken)
                .where(RefreshToken.user_id == user.id, RefreshToken.revoked.is_(False))
                .values(revoked=True, rotated_at=None)
            )
            action = "已重置"
        await db.commit()
        await db.refresh(user)

    print(f"{action}答辩演示账号：")
    print(f"  用户名: {user.username}")
    print(f"  密码:   {password}")
    print(f"  user_id: {user.id}")
    print("  角色:   admin（通配权限 *，含用户/角色/Agent/配置/审计/存储）")
    print("  MFA:    已关闭")
    print("\n提醒：")
    print("  1. 密码只在这里显示一次，请勿写入仓库或截图外发；")
    print("  2. 演示结束立即执行：")
    print(f"     python iacp/scripts/create_demo_admin.py --delete --username {user.username}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
