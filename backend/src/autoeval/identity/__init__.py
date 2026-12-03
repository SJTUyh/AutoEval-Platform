"""Identity domain: OAuth users, one-time authorize states and server-side sessions."""

import logging
from datetime import UTC, datetime

from sqlalchemy import delete, func, or_, select, tuple_

from autoeval.identity.models import OAuthState, PasswordCredential, PlatformUser, UserSession
from autoeval.identity.providers import available_providers
from autoeval.identity.routes import router

logger = logging.getLogger("autoeval.identity")

__all__ = [
    "cleanup_expired_identity_rows",
    "ensure_superadmin_bootstrap",
    "router",
]


async def ensure_superadmin_bootstrap(sessions, settings) -> None:
    """确认生产环境有可登录的超管，或有可首次登录建号的超管白名单条目。"""
    if settings.environment != "production":
        return
    providers = set(available_providers(settings))
    candidates = set()
    for entry in settings.superadmin_accounts:
        provider, _, uid = entry.strip().partition(":")
        if provider in providers and uid and ":" not in uid and not any(c.isspace() for c in uid):
            candidates.add((provider, uid))

    async with sessions() as session:
        active = select(PlatformUser.id).where(
            or_(
                PlatformUser.provider.in_(providers),
                (PlatformUser.provider == "password")
                & select(PasswordCredential.user_id)
                .where(PasswordCredential.user_id == PlatformUser.id)
                .exists(),
            ),
            PlatformUser.role == "superadmin",
            PlatformUser.suspended_at.is_(None),
            # 透传账号无法从原生入口登录后台，不能算作可用的超管。
            PlatformUser.provider != "aiclusterhub",
        )
        if await session.scalar(select(active.exists())):
            return
        if candidates:
            # 白名单只在建号时赋权，已降级或停用的账号无法用于首次引导。
            registered = await session.scalar(
                select(func.count())
                .select_from(PlatformUser)
                .where(tuple_(PlatformUser.provider, PlatformUser.provider_uid).in_(candidates))
            )
            if registered < len(candidates):
                return
    raise RuntimeError(
        "Production requires an active superadmin or an unregistered AE_SUPERADMIN_ACCOUNTS "
        "identity from a configured OAuth provider"
    )


async def cleanup_expired_identity_rows(sessions) -> None:
    """Delete expired one-time OAuth states and expired server-side sessions.

    被放弃或过期的登录 state、以及到期未登出的会话行会持续累积；
    由 API 生命周期在启动时执行一次并周期调用，保持两表规模受控。
    任何数据库异常只记日志（尽力而为），不拖垮应用启动与运行。
    """
    now = datetime.now(UTC)
    try:
        async with sessions() as session:
            await session.execute(delete(OAuthState).where(OAuthState.expires_at < now))
            await session.execute(delete(UserSession).where(UserSession.expires_at < now))
            await session.commit()
    except Exception:  # 尽力而为：连接失败可能是 OSError/TimeoutError，与配置叠加策略一致
        logger.warning("identity cleanup failed", exc_info=True)
