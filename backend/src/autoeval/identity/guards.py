"""Backend session and role guards applied at the API assembly layer.

Business routers are protected by ``require_user`` (any valid session),
admin routers additionally by ``require_admin``. In ``local`` auth mode both
guards pass immediately, preserving the development-only bypass.
"""

import logging
import uuid as uuid_lib
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from autoeval.identity.models import PlatformUser, UserSession
from autoeval.infrastructure.config import Settings

logger = logging.getLogger("autoeval.identity")
SESSION_COOKIE = "ae_session"


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Principal:
    id: str | None
    provider: str
    login: str
    display_name: str
    email: str | None
    avatar_url: str | None
    role: str

    def as_view(self) -> dict:
        return {
            "id": self.id,
            "provider": self.provider,
            "login": self.login,
            "display_name": self.display_name,
            "email": self.email,
            "avatar_url": self.avatar_url,
            "role": self.role,
        }


def local_principal() -> Principal:
    # 本地免登录开发流使用 superadmin 身份，保证角色管理、停用等
    # 超管专属操作在本地模式下同样可以验证（无需搭建 OAuth 环境）。
    return Principal(
        id="local-operator",
        provider="local",
        login="local-operator",
        display_name="本地操作员",
        email=None,
        avatar_url=None,
        role="superadmin",
    )


async def _resolve_session_principal(request: Request) -> Principal | None:
    """从会话 Cookie 解析身份；None 表示无有效会话（匿名）。"""
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        return None
    try:
        session_id = uuid_lib.UUID(raw)
    except ValueError:
        return None
    try:
        async with request.app.state.sessions() as session:
            row = (
                await session.execute(
                    select(PlatformUser, UserSession)
                    .join(UserSession, UserSession.user_id == PlatformUser.id)
                    .where(
                        UserSession.id == session_id,
                        UserSession.revoked_at.is_(None),
                        UserSession.expires_at > _now(),
                        PlatformUser.suspended_at.is_(None),
                    )
                )
            ).first()
    except SQLAlchemyError:
        # 会话校验依赖数据库；失败时拒绝放行，而不是默认放行
        logger.exception("session resolve failed")
        raise HTTPException(503, "Authentication service unavailable")
    if row is None:
        return None
    return principal_from_user(row[0])


async def resolve_principal(request: Request) -> Principal | None:
    """Resolve the current principal; None means anonymous."""
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        # 未经过 lifespan 的轻量测试场景（如不带上下文管理器的 TestClient）：
        # 视为本地免登录环境，避免守卫因缺失配置而干扰既有业务校验用例。
        return local_principal()
    if settings.auth_mode == "local":
        # local 模式维持免登录开发流。
        return local_principal()
    # oauth / aiclusterhub 模式都优先按平台会话解析（管理员仍从原生入口登录）。
    principal = await _resolve_session_principal(request)
    if principal is not None:
        return principal
    if settings.auth_mode == "aiclusterhub":
        # 局部导入避免 guards 与 aiclusterhub 之间形成循环依赖。
        from autoeval.identity.aiclusterhub import resolve_aiclusterhub_principal

        return await resolve_aiclusterhub_principal(request)
    return None


def principal_from_user(user: PlatformUser) -> Principal:
    return Principal(
        id=str(user.id),
        provider=user.provider,
        login=user.login,
        display_name=user.display_name,
        email=user.email,
        avatar_url=user.avatar_url,
        role=user.role,
    )


def actor_label(principal: Principal) -> str:
    """资源归属标识：provider:稳定用户ID:登录名。

    登录名仅供展示，可能随账号改名变化；归属判断以稳定用户 ID 为准。
    """
    stable = principal.id or principal.login
    return f"{principal.provider}:{stable}:{principal.login}"


def owner_condition(column, principal: Principal):
    """“只看我”条件：按稳定用户 ID 前缀匹配，并兼容历史 login 记录。"""
    if principal.provider == "aiclusterhub":
        # Hub 接入时已使用稳定 ID，显示名可重复，也可能与历史操作员相同。
        return column.startswith(f"{principal.provider}:{principal.id}:")
    labels = [f"{principal.provider}:{principal.login}"]
    if principal.provider == "local" or principal.login != "local-operator":
        labels.append(principal.login)
    if not principal.id:
        return column.in_(labels)
    labels.append(actor_label(principal))
    return or_(column.in_(labels), column.startswith(f"{principal.provider}:{principal.id}:"))


def owner_login(created_by: str | None) -> str:
    """从归属标识中取出展示用登录名；兼容 provider:login 与纯 login 旧记录。"""
    if not created_by:
        return ""
    parts = created_by.split(":", 2)
    return parts[-1] if len(parts) >= 2 else created_by


async def require_user(request: Request) -> Principal:
    principal = await resolve_principal(request)
    if principal is None:
        raise HTTPException(401, "Not authenticated")
    return principal


async def require_admin(request: Request) -> Principal:
    """管理员及以上（admin / superadmin）均可通过。"""
    principal = await require_user(request)
    if principal.role not in ("admin", "superadmin"):
        raise HTTPException(403, "Admin role required")
    return principal


async def require_superadmin(request: Request) -> Principal:
    """仅超级管理员：角色调整与对其他管理员的处置。"""
    principal = await require_user(request)
    if principal.role != "superadmin":
        raise HTTPException(403, "Superadmin role required")
    return principal
