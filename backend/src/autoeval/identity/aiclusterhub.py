"""AiClusterHub 对接层透传身份：校验预共享 token 并复用/建立平台用户。

对接层在转发请求时注入 ``X-AE-Auth-Token`` 与用户头；平台校验 token 后
按 ``provider_uid`` 自动建立普通用户，从而跳过登录页。管理员仍从原生入口
使用账号密码登录，其会话 Cookie 优先于透传身份。
"""

import logging
import secrets

from fastapi import HTTPException, Request
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from autoeval.identity.guards import Principal
from autoeval.identity.models import PlatformUser

logger = logging.getLogger("autoeval.identity")

TOKEN_HEADER = "x-ae-auth-token"
USER_ID_HEADER = "x-ae-user-id"
USER_NAME_HEADER = "x-ae-user-name"
USER_ROLES_HEADER = "x-ae-user-roles"
PROVIDER = "aiclusterhub"

# 与 platform_user 列长度保持一致
MAX_PROVIDER_UID_LENGTH = 64
MAX_LOGIN_LENGTH = 128
MAX_DISPLAY_NAME_LENGTH = 256


def _invalid_identity() -> HTTPException:
    return HTTPException(401, "Invalid AiClusterHub identity")


async def resolve_aiclusterhub_principal(request: Request) -> Principal | None:
    """校验对接层 token 并返回平台用户；None 表示未携带身份，由上层返回 401。"""
    settings = request.app.state.settings
    token = (request.headers.get(TOKEN_HEADER) or "").strip()
    if not token:
        return None
    expected = settings.aiclusterhub_token.get_secret_value().strip()
    # 使用 bytes 比较：即使请求头包含非 ASCII 字符也不会抛 TypeError。
    if not secrets.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise _invalid_identity()
    user_id = (request.headers.get(USER_ID_HEADER) or "").strip()
    if not user_id or len(user_id) > MAX_PROVIDER_UID_LENGTH:
        raise _invalid_identity()
    # 姓名仅用于展示；区分“未提供姓名”与真实姓名，避免用回退值覆盖已同步的姓名。
    try:
        # ASGI preserves the wire bytes; Starlette exposes headers decoded as Latin-1.
        raw_name = (
            request.headers.get(USER_NAME_HEADER, "").encode("latin-1").decode("utf-8").strip()
        )
    except UnicodeDecodeError:
        raise _invalid_identity() from None
    name = raw_name or f"hub-{user_id}"
    login = name[:MAX_LOGIN_LENGTH]
    display_name = name[:MAX_DISPLAY_NAME_LENGTH]

    try:
        async with request.app.state.sessions() as session:
            user = (
                await session.execute(
                    select(PlatformUser).where(
                        PlatformUser.provider == PROVIDER,
                        PlatformUser.provider_uid == user_id,
                    )
                )
            ).scalar_one_or_none()
            if user is None:
                # 并发首次访问可能同时建号：依赖唯一约束兜底，冲突时回读已有行。
                user = await session.scalar(
                    insert(PlatformUser)
                    .values(
                        provider=PROVIDER,
                        provider_uid=user_id,
                        login=login,
                        display_name=display_name,
                        role="regular",
                    )
                    .on_conflict_do_nothing(constraint="uq_platform_user_provider_uid")
                    .returning(PlatformUser)
                )
                if user is None:
                    user = (
                        await session.execute(
                            select(PlatformUser).where(
                                PlatformUser.provider == PROVIDER,
                                PlatformUser.provider_uid == user_id,
                            )
                        )
                    ).scalar_one_or_none()
            if user is None or user.suspended_at is not None:
                raise _invalid_identity()
            if raw_name and (user.login != login or user.display_name != display_name):
                # 停用与改名并发时，写入前由数据库再次检查停用状态。
                user = await session.scalar(
                    update(PlatformUser)
                    .where(PlatformUser.id == user.id, PlatformUser.suspended_at.is_(None))
                    .values(login=login, display_name=display_name)
                    .returning(PlatformUser)
                    .execution_options(populate_existing=True)
                )
                if user is None:
                    raise _invalid_identity()
            await session.commit()
    except SQLAlchemyError:
        logger.exception("aiclusterhub identity resolve failed provider=%s", PROVIDER)
        raise HTTPException(503, "Identity store unavailable") from None

    # 日志只记录稳定的用户标识与来源，绝不输出 token。
    logger.debug("aiclusterhub identity resolved user_id=%s provider=%s", user_id, PROVIDER)
    # 角色固定为普通用户：不读取数据库 role，避免透传层影响平台授权。
    return Principal(
        id=str(user.id),
        provider=PROVIDER,
        login=user.login,
        display_name=user.display_name,
        email=user.email,
        avatar_url=user.avatar_url,
        role="regular",
    )
