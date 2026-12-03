"""Admin-only endpoints: user administration and platform configuration.

Every mutating operation is recorded in ``audit_event`` with the acting
principal, so role changes, suspensions and configuration updates are
traceable through the existing audit query endpoint.
"""

import logging
import uuid as uuid_lib
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from autoeval.identity.guards import Principal, require_admin
from autoeval.identity.models import PasswordCredential, PlatformUser, UserSession
from autoeval.identity.passwords import hash_password
from autoeval.identity.schemas import AdminConfigView, AdminUserView, CreatePasswordUser
from autoeval.infrastructure.audit import record_audit
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.platform_config import (
    MANAGED_KEYS,
    apply_config_values,
    effective_value,
    persist_config_values,
    validate_config_updates,
)
from autoeval.infrastructure.responses import Envelope, TotalPageEnvelope

logger = logging.getLogger("autoeval.admin")
router = APIRouter(prefix="/api/autoeval/v1/admin", tags=["admin"])

# 路由级统一挂载管理员依赖（共享单例，避免 B008 参数默认值内调用）
ADMIN_GUARD = Depends(require_admin)


def _now() -> datetime:
    return datetime.now(UTC)


def _actor(principal: Principal) -> str:
    return f"{principal.provider}:{principal.login}"


def _user_view(user: PlatformUser) -> dict:
    return {
        "id": str(user.id),
        "provider": user.provider,
        "login": user.login,
        "display_name": user.display_name,
        "email": user.email,
        "avatar_url": user.avatar_url,
        "role": user.role,
        "suspended_at": user.suspended_at.isoformat() if user.suspended_at else None,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


def _audit(
    request: Request,
    session,
    principal: Principal,
    *,
    action: str,
    resource_id: str,
    resource_type: str,
    details: dict,
) -> None:
    record_audit(
        session,
        action=action,
        resource_id=resource_id,
        run_id=None,
        outcome="succeeded",
        request_id=request.state.request_id,
        details=details,
        resource_type=resource_type,
        actor=_actor(principal),
    )


def _ensure_not_last_superadmin(locked_superadmins, user_id, action: str) -> None:
    """处置超级管理员前校验：必须存在另一位未停用的超级管理员。

    调用方已用单一 ``SELECT ... FOR UPDATE``（按 id 排序）锁定全部有效超管行，
    此处只数锁内行，保证并发请求串行化后校验无法被竞态绕过。
    """
    if not any(row.id != user_id for row in locked_superadmins):
        raise HTTPException(409, f"最后一个有效超级管理员不可{action}")


@router.get("/users", response_model=TotalPageEnvelope[AdminUserView])
async def list_users(
    request: Request,
    principal: Principal = ADMIN_GUARD,
    offset: int = 0,
    limit: int = 50,
    q: str | None = None,
):
    if offset < 0 or not 1 <= limit <= 200:
        raise HTTPException(422, "Invalid pagination")
    try:
        async with request.app.state.sessions() as session:
            query = select(PlatformUser)
            if q:
                pattern = f"%{q.strip()}%"
                query = query.where(
                    or_(
                        PlatformUser.login.ilike(pattern),
                        PlatformUser.display_name.ilike(pattern),
                        PlatformUser.email.ilike(pattern),
                    )
                )
            total = (
                await session.execute(select(func.count()).select_from(query.subquery()))
            ).scalar_one()
            rows = (
                await session.scalars(
                    query.order_by(PlatformUser.created_at.desc(), PlatformUser.id.desc())
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).all()
            data = [_user_view(row) for row in rows[:limit]]
    except SQLAlchemyError as exc:
        logger.exception("list users failed")
        raise HTTPException(503, "用户数据库不可用") from exc
    return {
        "data": data,
        "total": total,
        "next_offset": offset + limit if len(rows) > limit else None,
        "request_id": request.state.request_id,
    }


@router.post("/users", status_code=201, response_model=Envelope[AdminUserView])
async def create_password_user(
    request: Request, body: CreatePasswordUser, principal: Principal = ADMIN_GUARD
):
    encoded = await run_in_threadpool(hash_password, body.password.get_secret_value())
    try:
        async with request.app.state.sessions() as session:
            user = await session.scalar(
                insert(PlatformUser)
                .values(
                    provider="password",
                    provider_uid=body.username.lower(),
                    login=body.username,
                    display_name=body.username,
                    role="regular",
                )
                .on_conflict_do_nothing(constraint="uq_platform_user_provider_uid")
                .returning(PlatformUser)
            )
            if user is None:
                raise HTTPException(409, "用户名已被使用")
            session.add(PasswordCredential(user_id=user.id, password_hash=encoded))
            _audit(
                request,
                session,
                principal,
                action="user.create",
                resource_id=str(user.id),
                resource_type="platform_user",
                details={"login": user.login, "provider": "password"},
            )
            await session.commit()
    except SQLAlchemyError:
        logger.error("create password user failed")
        raise HTTPException(503, "账号创建失败，请重试") from None
    return {"data": _user_view(user), "request_id": request.state.request_id}


class UserPatch(BaseModel):
    role: Literal["superadmin", "admin", "regular"] | None = None
    suspended: bool | None = None


@router.patch("/users/{user_id}", response_model=Envelope[AdminUserView])
async def update_user(
    request: Request,
    user_id: uuid_lib.UUID,
    patch: UserPatch,
    principal: Principal = ADMIN_GUARD,
):
    if patch.role is None and patch.suspended is None:
        raise HTTPException(422, "没有需要更新的字段")
    try:
        async with request.app.state.sessions() as session:
            # 单一查询、按 id 排序锁定全部有效超管行：并发角色/停用操作在此串行化，
            # 后续“最后一位有效超管”校验读的是锁内行，不会被 TOCTOU 竞态绕过。
            # AiClusterHub 透传账号无法从原生入口登录后台，不计入有效超管。
            locked_superadmins = list(
                await session.scalars(
                    select(PlatformUser)
                    .where(
                        PlatformUser.role == "superadmin",
                        PlatformUser.suspended_at.is_(None),
                        PlatformUser.provider != "aiclusterhub",
                    )
                    .order_by(PlatformUser.id)
                    .with_for_update()
                )
            )
            target = await session.get(PlatformUser, user_id)
            if target is None:
                raise HTTPException(404, "用户不存在")
            changes: dict[str, Any] = {}
            if patch.role is not None and patch.role != target.role:
                # AiClusterHub 透传账号不能提升角色：它们无法从原生入口登录后台，
                # 提升后既不能提供管理能力，还会让“最后一位有效超管”判断失真。
                if target.provider == "aiclusterhub" and patch.role != "regular":
                    raise HTTPException(403, "AiClusterHub 接入账号固定为普通用户，不能提升角色")
                # 角色调整收归超管；唯一例外：管理员可以把自己降级为普通用户
                # （不能提拔任何人、不能动其他管理员、不能动超管）。
                self_demotion = (
                    principal.role == "admin"
                    and str(target.id) == principal.id
                    and patch.role == "regular"
                )
                if principal.role != "superadmin" and not self_demotion:
                    raise HTTPException(403, "仅超级管理员可以调整角色")
                if (
                    target.role == "superadmin"
                    and patch.role != "superadmin"
                    and target.provider != "aiclusterhub"
                ):
                    _ensure_not_last_superadmin(locked_superadmins, target.id, action="降级")
                changes["role"] = {"from": target.role, "to": patch.role}
                target.role = patch.role
            if patch.suspended is not None and (target.suspended_at is not None) != patch.suspended:
                if target.role != "regular" and principal.role != "superadmin":
                    # 管理员只能停用/恢复普通用户，不能互相停用，不能动超管
                    raise HTTPException(403, "仅超级管理员可以停用管理员或超级管理员")
                if patch.suspended and target.role == "superadmin":
                    _ensure_not_last_superadmin(locked_superadmins, target.id, action="停用")
                if patch.suspended:
                    # 停用即吊销该用户全部会话，已登录会话立刻失效
                    revoked = (
                        await session.execute(
                            delete(UserSession)
                            .where(UserSession.user_id == target.id)
                            .returning(UserSession.id)
                        )
                    ).all()
                    target.suspended_at = _now()
                    changes["suspended"] = {"to": True, "revoked_sessions": len(revoked)}
                else:
                    target.suspended_at = None
                    changes["suspended"] = {"to": False}
            if not changes:
                return {"data": _user_view(target), "request_id": request.state.request_id}
            _audit(
                request,
                session,
                principal,
                action="user.update",
                resource_id=str(target.id),
                resource_type="platform_user",
                details={"changes": changes},
            )
            await session.commit()
    except SQLAlchemyError as exc:
        logger.exception("update user failed user_id=%s", user_id)
        raise HTTPException(503, "用户更新失败，请重试") from exc
    return {"data": _user_view(target), "request_id": request.state.request_id}


def _config_view(settings: Settings) -> dict:
    """GET/PUT 共用同一配置视图：托管键 + 预算执行文件路径。

    前端在保存后用 PUT 响应整体替换视图，缺少任一字段都会把已有状态
    显示成“未配置”，因此两个端点必须返回完全相同的字段集合。
    """
    data = {key: effective_value(settings, key) for key in MANAGED_KEYS}
    data["billing_execution_config"] = (
        str(settings.billing_execution_config) if settings.billing_execution_config else None
    )
    return data


@router.get("/config", response_model=Envelope[AdminConfigView])
async def get_config(request: Request, principal: Principal = ADMIN_GUARD):
    settings: Settings = request.app.state.settings
    return {"data": _config_view(settings), "request_id": request.state.request_id}


class ConfigUpdate(BaseModel):
    updates: dict[str, Any]


@router.put("/config", response_model=Envelope[AdminConfigView])
async def update_config(
    request: Request,
    body: ConfigUpdate,
    principal: Principal = ADMIN_GUARD,
):
    settings: Settings = request.app.state.settings
    if not body.updates:
        raise HTTPException(422, "没有需要更新的配置")
    try:
        converted = validate_config_updates(body.updates)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        # 配置写入与审计记录在同一事务提交：审计失败则配置一并回滚，
        # 预算等关键变更不会出现"已生效但不可追溯"的状态
        async with request.app.state.sessions() as session:
            applied = await persist_config_values(session, converted, _actor(principal))
            _audit(
                request,
                session,
                principal,
                action="config.update",
                resource_id="platform-config",
                resource_type="platform_config",
                details={"updates": applied},
            )
            await session.commit()
    except SQLAlchemyError as exc:
        logger.exception("save platform_config failed")
        raise HTTPException(503, "配置保存失败，请重试") from exc
    # 事务提交成功后才应用到运行时设置
    apply_config_values(settings, converted)
    return {"data": _config_view(settings), "request_id": request.state.request_id}
