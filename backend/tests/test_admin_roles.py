"""R08 admin endpoints: user administration, config management and audit trails."""

import secrets
import uuid as uuid_lib
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import delete, select

from autoeval.entrypoints.api import create_app
from autoeval.identity.models import PasswordCredential, PlatformUser, UserSession
from autoeval.infrastructure.audit import AuditEvent
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.platform_config import (
    PlatformConfig,
    load_config_overlay,
)


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _make_app(settings: Settings):
    app = create_app(settings)
    engine, sessions = create_database(settings)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessions = sessions
    return app


async def test_admin_endpoints_require_session_without_cookie():
    settings = _settings(auth_mode="oauth", oauth_enabled_providers=[])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_make_app(settings)), base_url="http://test"
    ) as client:
        users = await client.get("/api/autoeval/v1/admin/users")
        config = await client.get("/api/autoeval/v1/admin/config")
        patch = await client.patch(
            f"/api/autoeval/v1/admin/users/{uuid_lib.uuid4()}",
            json={"role": "admin"},
        )
    assert users.status_code == 401
    assert config.status_code == 401
    assert patch.status_code == 401


async def test_budget_entrypoints_fail_closed_until_config_ready(tmp_path):
    """平台配置未加载完成时，依赖预算判断的执行入口一律 503（失败关闭）；
    加载完成后恢复常规预算判断（开启预算时直接执行入口 409）。"""
    settings = _settings(auth_mode="local", oauth_enabled_providers=[])
    app = create_app(settings)
    app.state.settings = settings
    app.state.platform_config_ready = False
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        blocked_runs = await client.post("/api/autoeval/v1/runs", json={})
        blocked_probes = await client.post("/api/autoeval/v1/planning/probes", json={})
        # 统一测评提交同样依赖预算判断：配置未就绪时不得创建任务
        blocked_tasks = await client.post("/api/autoeval/v1/evaluation-tasks", json={})
    assert blocked_runs.status_code == 503
    assert blocked_probes.status_code == 503
    assert blocked_tasks.status_code == 503
    app.state.platform_config_ready = True
    settings.enforce_task_budget = True
    settings.billing_execution_config = tmp_path / "budget.json"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        active = await client.post("/api/autoeval/v1/runs", json={})
        # 就绪后统一提交走正式预算路径：不被直接执行入口的 409 拦截
        ready_tasks = await client.post("/api/autoeval/v1/evaluation-tasks", json={})
    assert active.status_code == 409
    assert ready_tasks.status_code not in (409, 503)


async def test_load_config_overlay_failure_returns_false():
    """数据库不可达时 load_config_overlay 返回 False（调用方据此重试/失败关闭）。"""

    class BrokenSessions:
        def __call__(self):
            @asynccontextmanager
            async def broken():
                raise OSError("db down")
                yield

            return broken()

    assert await load_config_overlay(BrokenSessions(), _settings()) is False


async def test_admin_users_regular_forbidden_live(isolated_database_url):
    settings = _settings(
        auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    user, session_id = await _make_user(sessions, "regular")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(session_id)},
        ) as client:
            users = await client.get("/api/autoeval/v1/admin/users")
            config = await client.get("/api/autoeval/v1/admin/config")
        assert users.status_code == 403
        assert config.status_code == 403
    finally:
        await _cleanup_user(sessions, user.id)
        await engine.dispose()


async def test_admin_provisions_password_user_and_session_lifecycle(isolated_database_url):
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    admin, admin_id = await _make_user(sessions, "admin")
    name = f"Member-{uuid_lib.uuid4().hex[:8]}"
    credentials = {"username": name, "password": secrets.token_urlsafe(22)}
    prefix = "/api/autoeval/v1"
    created_id = None
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(admin_id)}
            ) as manager,
            httpx.AsyncClient(transport=transport, base_url="http://test") as member,
        ):
            users, login = f"{prefix}/admin/users", f"{prefix}/auth/password"
            assert (await member.post(users, json=credentials)).status_code == 401
            assert (
                await manager.post(users, json={**credentials, "role": "admin"})
            ).status_code == 422
            assert (
                await manager.post(users, json={**credentials, "password": "short"})
            ).status_code == 422
            created = await manager.post(users, json=credentials)
            assert created.status_code == 201
            user = created.json()["data"]
            created_id = uuid_lib.UUID(user["id"])
            assert (user["role"], user["provider"]) == ("regular", "password")
            assert "password_hash" not in user and credentials["password"] not in created.text
            credentials["username"] = name.swapcase()
            assert (await manager.post(users, json=credentials)).status_code == 409
            wrong = {**credentials, "password": "incorrect"}
            invalid = await member.post(login, json=wrong)
            unknown = await member.post(login, json={**wrong, "username": "missing-" + name})
            assert invalid.status_code == unknown.status_code == 401
            assert invalid.json()["error"] == unknown.json()["error"]
            valid = await member.post(login, json=credentials)
            assert valid.status_code == 200 and valid.json()["data"]["id"] == user["id"]
            assert (
                valid.json()["data"]["login"] == name and "HttpOnly" in valid.headers["set-cookie"]
            )
            assert (await member.get(f"{prefix}/auth/me")).json()["data"]["login"] == name
            assert (await member.post(users, json=credentials)).status_code == 403
            cookie = member.cookies["ae_session"]
            assert (await member.post(f"{prefix}/auth/logout")).status_code == 200
            member.cookies.set("ae_session", cookie, domain="test.local", path="/")
            assert (await member.get(f"{prefix}/auth/me")).status_code == 401
            for _ in range(8):
                assert (await member.post(login, json=wrong)).status_code == 401
            assert (await member.post(login, json=credentials)).status_code == 401
            async with sessions() as session:
                credential = await session.get(PasswordCredential, created_id)
                assert credential.password_hash != credentials["password"]
                credential.locked_until = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()
            assert (await member.post(login, json=credentials)).status_code == 200
            assert (
                await manager.patch(f"{users}/{created_id}", json={"suspended": True})
            ).status_code == 200
            assert (await member.get(f"{prefix}/auth/me")).status_code == 401
            assert (await member.post(login, json=credentials)).status_code == 401
    finally:
        if created_id:
            await _cleanup_user(sessions, created_id)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()


async def test_admin_users_list_search_and_pagination_live(isolated_database_url):
    settings = _settings(
        auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    admin, admin_session = await _make_user(sessions, "admin")
    marker = f"needle-{uuid_lib.uuid4().hex[:6]}"
    needle, _ = await _make_user(sessions, "regular", login=marker)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_session)},
        ) as client:
            all_rows = await client.get("/api/autoeval/v1/admin/users?offset=0&limit=100")
            assert all_rows.status_code == 200
            logins = {row["login"] for row in all_rows.json()["data"]}
            assert admin.login in logins and marker in logins
            assert all_rows.json()["total"] >= 2
            hit = await client.get(f"/api/autoeval/v1/admin/users?limit=100&q={marker}")
            assert hit.status_code == 200
            assert [row["login"] for row in hit.json()["data"]] == [marker]
            assert hit.json()["total"] == 1
            bad_page = await client.get("/api/autoeval/v1/admin/users?limit=0")
            assert bad_page.status_code == 422
    finally:
        await _cleanup_user(sessions, admin.id)
        await _cleanup_user(sessions, needle.id)
        await engine.dispose()


async def test_role_changes_require_superadmin_live(isolated_database_url):
    """角色变更收归超管：管理员不能提拔/降级任何人、不能停用管理员；
    超管可任免三角色；最后一位有效超管受保护；降级即时生效（旧会话 403）。"""
    settings = _settings(
        auth_mode="oauth",
        oauth_enabled_providers=["github"],
        github_client_id="test",
        github_client_secret="test",
        database_url=isolated_database_url,
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    superadmin, sup_session = await _make_user(
        sessions, "superadmin", login=f"sa-{uuid_lib.uuid4().hex[:6]}"
    )
    admin_a, admin_a_session = await _make_user(
        sessions, "admin", login=f"op-{uuid_lib.uuid4().hex[:6]}"
    )
    admin_b, admin_b_session = await _make_user(sessions, "admin")
    regular, _ = await _make_user(sessions, "regular")
    # 本用例在隔离测试库运行：开发库的真实超管不受任何影响。
    # 仅当隔离库残留此前中断运行留下的超管时才临时降级，保证"最后一位超管"场景可复现。
    displaced = await _demote_superadmins_except(sessions, [superadmin.id])
    try:
        # —— 管理员矩阵：不可改角色、不可停用管理员，可停用/恢复普通用户 ——
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_a_session)},
        ) as client:
            denied_promote = await client.patch(
                f"/api/autoeval/v1/admin/users/{regular.id}", json={"role": "admin"}
            )
            assert denied_promote.status_code == 403
            denied_demote = await client.patch(
                f"/api/autoeval/v1/admin/users/{admin_b.id}", json={"role": "regular"}
            )
            assert denied_demote.status_code == 403
            denied_super = await client.patch(
                f"/api/autoeval/v1/admin/users/{admin_b.id}", json={"role": "superadmin"}
            )
            assert denied_super.status_code == 403
            denied_suspend = await client.patch(
                f"/api/autoeval/v1/admin/users/{admin_b.id}", json={"suspended": True}
            )
            assert denied_suspend.status_code == 403
            # 管理员保留的权力：停用/恢复普通用户
            ok_suspend = await client.patch(
                f"/api/autoeval/v1/admin/users/{regular.id}", json={"suspended": True}
            )
            assert ok_suspend.status_code == 200
            assert ok_suspend.json()["data"]["suspended_at"] is not None
            ok_restore = await client.patch(
                f"/api/autoeval/v1/admin/users/{regular.id}", json={"suspended": False}
            )
            assert ok_restore.status_code == 200
            assert ok_restore.json()["data"]["suspended_at"] is None
            # 目标不存在与空更新的错误码
            missing = await client.patch(
                f"/api/autoeval/v1/admin/users/{uuid_lib.uuid4()}", json={"role": "admin"}
            )
            assert missing.status_code == 404
            empty = await client.patch(f"/api/autoeval/v1/admin/users/{regular.id}", json={})
            assert empty.status_code == 422
            # 管理员唯一允许的角色变更：把自己降级为普通用户
            self_demote = await client.patch(
                f"/api/autoeval/v1/admin/users/{admin_a.id}", json={"role": "regular"}
            )
            assert self_demote.status_code == 200
            assert self_demote.json()["data"]["role"] == "regular"
            # 自我降级立即生效：原会话再访问管理接口 403
            stale_self = await client.get("/api/autoeval/v1/admin/users")
            assert stale_self.status_code == 403
        # 角色全部未被改动
        async with sessions() as session:
            roles = dict(
                (
                    await session.execute(
                        select(PlatformUser.id, PlatformUser.role).where(
                            PlatformUser.id.in_([regular.id, admin_b.id])
                        )
                    )
                ).all()
            )
        assert roles[admin_b.id] == "admin" and roles[regular.id] == "regular"

        # —— 超管矩阵：任免三角色 + 降级即时生效 + 最后超管保护 ——
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(sup_session)},
        ) as client:
            promoted = await client.patch(
                f"/api/autoeval/v1/admin/users/{regular.id}", json={"role": "admin"}
            )
            assert promoted.status_code == 200
            assert promoted.json()["data"]["role"] == "admin"
            appointed = await client.patch(
                f"/api/autoeval/v1/admin/users/{admin_b.id}", json={"role": "superadmin"}
            )
            assert appointed.status_code == 200
            assert appointed.json()["data"]["role"] == "superadmin"
            # 仍有一位超管时，可降级另一位超管
            demoted_b = await client.patch(
                f"/api/autoeval/v1/admin/users/{admin_b.id}", json={"role": "regular"}
            )
            assert demoted_b.status_code == 200
            assert demoted_b.json()["data"]["role"] == "regular"
            # 只剩自己一位有效超管：降级 / 停用自己都必须 409
            last_demote = await client.patch(
                f"/api/autoeval/v1/admin/users/{superadmin.id}", json={"role": "admin"}
            )
            assert last_demote.status_code == 409
            assert "最后一个有效超级管理员" in last_demote.json()["error"]["message"]
            last_suspend = await client.patch(
                f"/api/autoeval/v1/admin/users/{superadmin.id}", json={"suspended": True}
            )
            assert last_suspend.status_code == 409
        # 被降级管理员的旧会话立即 403（角色按请求实时校验）
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_b_session)},
        ) as stale:
            assert (await stale.get("/api/autoeval/v1/admin/users")).status_code == 403
        # 审计事件必须记录操作人与变更内容
        async with sessions() as session:
            audit_rows = (
                (
                    await session.execute(
                        select(AuditEvent).where(
                            AuditEvent.resource_type == "platform_user",
                            AuditEvent.resource_id == str(regular.id),
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert audit_rows, "操作必须写入 audit_event"
        role_rows = [
            row
            for row in audit_rows
            if "role" in row.details.get("changes", {})
            and row.actor == f"github:{superadmin.login}"
        ]
        assert role_rows, "超管的角色变更必须写入 audit_event"
        assert role_rows[0].actor == f"github:{superadmin.login}"
        assert role_rows[0].details["changes"]["role"]["to"] == "admin"
    finally:
        await _restore_superadmins(sessions, displaced)
        for uid in (superadmin.id, admin_a.id, admin_b.id, regular.id):
            await _cleanup_user(sessions, uid)
        await engine.dispose()


async def test_admin_suspend_revokes_sessions_and_restore_live(isolated_database_url):
    settings = _settings(
        auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    admin, admin_session = await _make_user(sessions, "admin")
    regular, regular_session = await _make_user(sessions, "regular")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_session)},
        ) as client:
            suspended = await client.patch(
                f"/api/autoeval/v1/admin/users/{regular.id}", json={"suspended": True}
            )
            assert suspended.status_code == 200
            assert suspended.json()["data"]["suspended_at"] is not None
        # 停用即吊销会话：旧 Cookie 立刻失效
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(regular_session)},
        ) as victim:
            me = await victim.get("/api/autoeval/v1/auth/me")
        assert me.status_code == 401
        # 恢复后 suspended_at 清空
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_session)},
        ) as client:
            restored = await client.patch(
                f"/api/autoeval/v1/admin/users/{regular.id}", json={"suspended": False}
            )
            assert restored.status_code == 200
            assert restored.json()["data"]["suspended_at"] is None
    finally:
        await _cleanup_user(sessions, admin.id)
        await _cleanup_user(sessions, regular.id)
        await engine.dispose()


async def test_admin_config_read_write_and_startup_overlay_live(isolated_database_url):
    # 本用例会改写 platform_config：只在独立测试库（AE_INFRA_DATABASE_URL）上运行，
    # 绝不触碰共享开发库的预算、跟进与 Langfuse 配置。
    settings = _settings(
        auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    admin, admin_session = await _make_user(sessions, "admin")
    # 快照既有平台配置，结束后精确还原：独立库上是第二道防线，
    # 防止 AE_INFRA_DATABASE_URL 误指向共享库时丢失配置。
    async with sessions() as session:
        snapshot = {
            row.key: {"value": row.value, "updated_by": row.updated_by}
            for row in (await session.scalars(select(PlatformConfig))).all()
        }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_session)},
        ) as client:
            initial = await client.get("/api/autoeval/v1/admin/config")
            assert initial.status_code == 200
            assert initial.json()["data"]["enforce_task_budget"] is False
            # 归档清单已从平台配置中移除：响应不得包含该键
            assert "archived_manifest_ids" not in initial.json()["data"]

            saved = await client.put(
                "/api/autoeval/v1/admin/config",
                json={
                    "updates": {
                        "enforce_task_budget": True,
                        "evaluation_follow_up_enabled": True,
                        "langfuse_browser_url": "http://langfuse.example",
                    }
                },
            )
            assert saved.status_code == 200
            body = saved.json()["data"]
            assert body["enforce_task_budget"] is True
            assert body["evaluation_follow_up_enabled"] is True
            assert body["langfuse_browser_url"] == "http://langfuse.example"
            # GET/PUT 返回同一配置视图：预算执行文件路径一并返回，
            # 避免前端用 PUT 响应整体替换视图后把已有文件显示成“未配置”
            assert "billing_execution_config" in body
            assert body["billing_execution_config"] is None
            # 运行时生效：settings 实例被直接更新（预算中间件在同一对象上读取）
            assert settings.enforce_task_budget is True
            assert settings.evaluation_follow_up_enabled is True

            bad_key = await client.put(
                "/api/autoeval/v1/admin/config",
                json={"updates": {"s3_bucket": "hacked"}},
            )
            assert bad_key.status_code == 422
            bad_type = await client.put(
                "/api/autoeval/v1/admin/config",
                json={"updates": {"enforce_task_budget": "yes"}},
            )
            assert bad_type.status_code == 422
            # 已删除的键一律按未知键拒绝
            removed_key = await client.put(
                "/api/autoeval/v1/admin/config",
                json={"updates": {"archived_manifest_ids": []}},
            )
            assert removed_key.status_code == 422
        # 模拟重启：新进程用全新 Settings 启动时从库里重新叠加
        fresh = _settings(
            auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url
        )
        await load_config_overlay(sessions, fresh)
        assert fresh.enforce_task_budget is True
        assert fresh.evaluation_follow_up_enabled is True
        assert fresh.langfuse_browser_url == "http://langfuse.example"
        # 审计写入（audit_event 不可变，按本次操作人过滤避开历史运行残留）
        async with sessions() as session:
            audit_rows = (
                (
                    await session.execute(
                        select(AuditEvent).where(AuditEvent.resource_type == "platform_config")
                    )
                )
                .scalars()
                .all()
            )
        ours = [row for row in audit_rows if row.actor == f"github:{admin.login}"]
        assert ours, "配置更新必须写入 audit_event"
        assert ours[0].details["updates"]["enforce_task_budget"] is True
    finally:
        # 精确还原：快照内的键恢复原值与操作者，测试期间新建的键删除，
        # 未触碰的键保持原样。断言失败同样走这里；独立库上保持干净，
        # 即使 URL 误指向共享库也不会丢失配置。
        async with sessions() as session:
            current = {
                row.key: row for row in (await session.scalars(select(PlatformConfig))).all()
            }
            for key, original in snapshot.items():
                if key in current:
                    current[key].value = original["value"]
                    current[key].updated_by = original["updated_by"]
                else:
                    session.add(
                        PlatformConfig(
                            key=key,
                            value=original["value"],
                            updated_by=original["updated_by"],
                        )
                    )
            for key, row in current.items():
                if key not in snapshot:
                    await session.delete(row)
            await session.commit()
        await _cleanup_user(sessions, admin.id)
        await engine.dispose()


async def test_production_maintenance_endpoints_stay_guarded_live(isolated_database_url):
    """正式环境（oauth）下维护接口不被测试/本地放行：匿名 401、普通用户 403、管理员可执行。"""
    settings = _settings(
        environment="production",
        auth_mode="oauth",
        oauth_enabled_providers=["github"],
        github_client_id="gid",
        github_client_secret="gsec",
        oauth_redirect_base="https://app.example.com",
        frontend_origin="https://app.example.com",
        superadmin_accounts=["github:1"],
        database_url=isolated_database_url,
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    regular, regular_session = await _make_user(sessions, "regular")
    admin, admin_session = await _make_user(sessions, "admin")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as anon:
            assert (await anon.get("/api/autoeval/v1/admin/users")).status_code == 401
            assert (await anon.get("/api/autoeval/v1/admin/config")).status_code == 401
            assert (await anon.get("/api/autoeval/v1/audit-events")).status_code == 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(regular_session)},
        ) as regular_client:
            assert (await regular_client.get("/api/autoeval/v1/admin/users")).status_code == 403
            assert (await regular_client.get("/api/autoeval/v1/admin/config")).status_code == 403
            assert (await regular_client.get("/api/autoeval/v1/audit-events")).status_code == 403
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_session)},
        ) as admin_client:
            assert (await admin_client.get("/api/autoeval/v1/admin/users")).status_code == 200
            assert (await admin_client.get("/api/autoeval/v1/admin/config")).status_code == 200
            assert (await admin_client.get("/api/autoeval/v1/audit-events")).status_code == 200
    finally:
        await _cleanup_user(sessions, regular.id)
        await _cleanup_user(sessions, admin.id)
        await engine.dispose()


async def _make_user(sessions, role: str, login: str | None = None):
    session_id = uuid_lib.uuid4()
    async with sessions() as session:
        user = PlatformUser(
            provider="github",
            provider_uid=f"g-{uuid_lib.uuid4().hex[:10]}",
            login=login or f"u-{uuid_lib.uuid4().hex[:8]}",
            display_name="Admin Tester",
            role=role,
        )
        session.add(user)
        await session.flush()
        session.add(
            UserSession(
                id=session_id,
                user_id=user.id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await session.commit()
        return user, session_id


async def _cleanup_user(sessions, user_id):
    async with sessions() as session:
        await session.execute(delete(UserSession).where(UserSession.user_id == user_id))
        await session.execute(delete(PlatformUser).where(PlatformUser.id == user_id))
        await session.commit()


async def _demote_superadmins_except(sessions, keep_ids):
    """临时把其余有效超管降为管理员（直改数据库，绕过接口守卫）。

    仅供隔离测试库使用：只可能触碰到此前中断运行残留的测试账号，
    绝不涉及共享开发库的真实超管。
    """
    async with sessions() as session:
        rows = (
            (
                await session.execute(
                    select(PlatformUser).where(
                        PlatformUser.role == "superadmin",
                        PlatformUser.suspended_at.is_(None),
                        PlatformUser.id.notin_(keep_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            row.role = "admin"
        await session.commit()
        return [row.id for row in rows]


async def _restore_superadmins(sessions, user_ids):
    async with sessions() as session:
        rows = (
            (await session.execute(select(PlatformUser).where(PlatformUser.id.in_(user_ids))))
            .scalars()
            .all()
        )
        for row in rows:
            row.role = "superadmin"
        await session.commit()
