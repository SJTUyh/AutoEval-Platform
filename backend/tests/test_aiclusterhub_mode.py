"""AiClusterHub 透传身份模式：自动建号、角色固定、管理员原生登录与兼容性。"""

import uuid as uuid_lib
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError

from autoeval.entrypoints.api import create_app
from autoeval.identity.aiclusterhub import (
    PROVIDER,
    TOKEN_HEADER,
    USER_ID_HEADER,
    USER_NAME_HEADER,
)
from autoeval.identity.models import PasswordCredential, PlatformUser, UserSession
from autoeval.identity.passwords import hash_password
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database

TOKEN = "hub-shared-token"


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _make_app(settings: Settings):
    app = create_app(settings)
    engine, sessions = create_database(settings)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessions = sessions
    return app


def _hub_settings(database_url: str, **overrides) -> Settings:
    return _settings(
        auth_mode="aiclusterhub",
        aiclusterhub_token=TOKEN,
        database_url=database_url,
        **overrides,
    )


def _uid(prefix: str = "hub") -> str:
    return f"{prefix}-{uuid_lib.uuid4().hex[:12]}"


def _hub_headers(user_id: str, name: str = "Hub User", token: str = TOKEN) -> dict:
    return {TOKEN_HEADER: token, USER_ID_HEADER: user_id, USER_NAME_HEADER: name.encode("utf-8")}


async def _fetch_hub_user(sessions, user_id: str):
    async with sessions() as session:
        return (
            await session.execute(
                select(PlatformUser).where(
                    PlatformUser.provider == PROVIDER,
                    PlatformUser.provider_uid == user_id,
                )
            )
        ).scalar_one_or_none()


async def _count_hub_users(sessions, user_id: str) -> int:
    async with sessions() as session:
        return (
            await session.execute(
                select(func.count())
                .select_from(PlatformUser)
                .where(
                    PlatformUser.provider == PROVIDER,
                    PlatformUser.provider_uid == user_id,
                )
            )
        ).scalar_one()


async def _cleanup_hub_user(sessions, user_id: str) -> None:
    async with sessions() as session:
        await session.execute(
            delete(UserSession).where(
                UserSession.user_id.in_(
                    select(PlatformUser.id).where(
                        PlatformUser.provider == PROVIDER,
                        PlatformUser.provider_uid == user_id,
                    )
                )
            )
        )
        await session.execute(
            delete(PlatformUser).where(
                PlatformUser.provider == PROVIDER,
                PlatformUser.provider_uid == user_id,
            )
        )
        await session.commit()


async def _cleanup_user(sessions, user_id) -> None:
    async with sessions() as session:
        await session.execute(delete(UserSession).where(UserSession.user_id == user_id))
        await session.execute(delete(PlatformUser).where(PlatformUser.id == user_id))
        await session.commit()


async def _make_password_admin(sessions, username: str, password: str, role: str = "admin"):
    """直接插入原生入口的管理员账号、密码凭据与有效会话。"""
    session_id = uuid_lib.uuid4()
    async with sessions() as session:
        user = PlatformUser(
            provider="password",
            provider_uid=username.lower(),
            login=username,
            display_name=username,
            role=role,
        )
        session.add(user)
        await session.flush()
        session.add(PasswordCredential(user_id=user.id, password_hash=hash_password(password)))
        session.add(
            UserSession(
                id=session_id,
                user_id=user.id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await session.commit()
        return user, session_id


async def test_t_id_01_hub_identity_creates_regular_user_live(isolated_database_url):
    user_id = _uid("alice")
    app = _make_app(_hub_settings(isolated_database_url))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/api/autoeval/v1/auth/me", headers=_hub_headers(user_id, "张敏")
            )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["provider"] == PROVIDER
        assert data["role"] == "regular"
        assert data["login"] == "张敏"
        stored = await _fetch_hub_user(app.state.sessions, user_id)
        assert stored is not None
        assert str(stored.id) == data["id"]
        assert stored.role == "regular"
    finally:
        await _cleanup_hub_user(app.state.sessions, user_id)
        await app.state.engine.dispose()


async def test_t_id_02_hub_user_is_reused_across_requests_live(isolated_database_url):
    user_id = _uid("bob")
    app = _make_app(_hub_settings(isolated_database_url))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            first = await client.get(
                "/api/autoeval/v1/auth/me", headers=_hub_headers(user_id, "Bob Hub")
            )
            second = await client.get(
                "/api/autoeval/v1/auth/me", headers=_hub_headers(user_id, "Bob Hub Renamed")
            )
        assert first.status_code == second.status_code == 200
        assert first.json()["data"]["id"] == second.json()["data"]["id"]
        assert await _count_hub_users(app.state.sessions, user_id) == 1
    finally:
        await _cleanup_hub_user(app.state.sessions, user_id)
        await app.state.engine.dispose()


async def test_t_id_03_missing_token_is_401():
    app = _make_app(_settings(auth_mode="aiclusterhub", aiclusterhub_token=TOKEN))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/api/autoeval/v1/auth/me", headers={USER_ID_HEADER: _uid()}
            )
        assert response.status_code == 401
    finally:
        await app.state.engine.dispose()


async def test_t_id_04_wrong_token_is_401():
    app = _make_app(_settings(auth_mode="aiclusterhub", aiclusterhub_token=TOKEN))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/api/autoeval/v1/auth/me",
                headers=_hub_headers(_uid(), token="wrong-token"),
            )
        assert response.status_code == 401
    finally:
        await app.state.engine.dispose()


async def test_t_id_05_missing_user_id_is_401():
    app = _make_app(_settings(auth_mode="aiclusterhub", aiclusterhub_token=TOKEN))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/autoeval/v1/auth/me", headers={TOKEN_HEADER: TOKEN})
        assert response.status_code == 401
    finally:
        await app.state.engine.dispose()


async def test_t_id_06_suspended_hub_user_is_401_live(isolated_database_url):
    user_id = _uid("suspended")
    app = _make_app(_hub_settings(isolated_database_url))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.get("/api/autoeval/v1/auth/me", headers=_hub_headers(user_id))
            assert created.status_code == 200
            stored = await _fetch_hub_user(app.state.sessions, user_id)
            async with app.state.sessions() as session:
                row = await session.get(PlatformUser, stored.id)
                row.suspended_at = datetime.now(UTC)
                await session.commit()
            blocked = await client.get(
                "/api/autoeval/v1/auth/me", headers=_hub_headers(user_id, "新姓名")
            )
        assert blocked.status_code == 401
        refreshed = await _fetch_hub_user(app.state.sessions, user_id)
        assert (refreshed.login, refreshed.display_name) == (stored.login, stored.display_name)
    finally:
        await _cleanup_hub_user(app.state.sessions, user_id)
        await app.state.engine.dispose()


async def test_t_id_07_role_stays_regular_even_if_db_promoted_live(isolated_database_url):
    user_id = _uid("promoted")
    app = _make_app(_hub_settings(isolated_database_url))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (
                await client.get("/api/autoeval/v1/auth/me", headers=_hub_headers(user_id))
            ).status_code == 200
            stored = await _fetch_hub_user(app.state.sessions, user_id)
            async with app.state.sessions() as session:
                row = await session.get(PlatformUser, stored.id)
                row.role = "admin"
                await session.commit()
            me = await client.get("/api/autoeval/v1/auth/me", headers=_hub_headers(user_id))
            users = await client.get("/api/autoeval/v1/admin/users", headers=_hub_headers(user_id))
        assert me.status_code == 200
        assert me.json()["data"]["role"] == "regular"
        assert users.status_code == 403
    finally:
        await _cleanup_hub_user(app.state.sessions, user_id)
        await app.state.engine.dispose()


async def test_t_id_08_business_api_accessible_with_hub_identity_live(isolated_database_url):
    user_id = _uid("business")
    app = _make_app(_hub_settings(isolated_database_url))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/api/autoeval/v1/evaluation-tasks", headers=_hub_headers(user_id)
            )
        assert response.status_code == 200
        payload = response.json()
        assert isinstance(payload.get("data"), list)
    finally:
        await _cleanup_hub_user(app.state.sessions, user_id)
        await app.state.engine.dispose()


async def test_t_id_09_identity_store_failure_is_503(monkeypatch):
    app = _make_app(_settings(auth_mode="aiclusterhub", aiclusterhub_token=TOKEN))

    class BrokenSession:
        async def execute(self, *args, **kwargs):
            raise SQLAlchemyError("db failure")

    class BrokenContext:
        async def __aenter__(self):
            return BrokenSession()

        async def __aexit__(self, *args):
            return False

    class BrokenFactory:
        def __call__(self):
            return BrokenContext()

    app.state.sessions = BrokenFactory()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/autoeval/v1/auth/me", headers=_hub_headers(_uid()))
        assert response.status_code == 503
    finally:
        await app.state.engine.dispose()


async def test_t_adm_01_admin_session_cookie_takes_precedence_live(isolated_database_url):
    app = _make_app(_hub_settings(isolated_database_url))
    username = f"admin-{uuid_lib.uuid4().hex[:8]}"
    user, session_id = await _make_password_admin(app.state.sessions, username, "admin-pass-123")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(session_id)},
        ) as client:
            response = await client.get(
                "/api/autoeval/v1/auth/me", headers=_hub_headers(_uid("ignored"))
            )
        assert response.status_code == 200
        assert response.json()["data"]["provider"] == "password"
        assert response.json()["data"]["id"] == str(user.id)
    finally:
        await _cleanup_user(app.state.sessions, user.id)
        await app.state.engine.dispose()


async def test_t_adm_02_password_login_works_in_hub_mode_live(isolated_database_url):
    app = _make_app(_hub_settings(isolated_database_url))
    username = f"admin-{uuid_lib.uuid4().hex[:8]}"
    user, _ = await _make_password_admin(app.state.sessions, username, "admin-pass-123")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/autoeval/v1/auth/password",
                json={"username": username, "password": "admin-pass-123"},
            )
        assert response.status_code == 200
        assert response.json()["data"]["provider"] == "password"
    finally:
        await _cleanup_user(app.state.sessions, user.id)
        await app.state.engine.dispose()


async def test_t_adm_03_admin_session_can_use_admin_api_live(isolated_database_url):
    app = _make_app(_hub_settings(isolated_database_url))
    username = f"admin-{uuid_lib.uuid4().hex[:8]}"
    user, session_id = await _make_password_admin(app.state.sessions, username, "admin-pass-123")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(session_id)},
        ) as client:
            response = await client.get("/api/autoeval/v1/admin/users")
        assert response.status_code == 200
    finally:
        await _cleanup_user(app.state.sessions, user.id)
        await app.state.engine.dispose()


async def test_t_adm_04_logout_then_anonymous_is_401_live(isolated_database_url):
    app = _make_app(_hub_settings(isolated_database_url))
    username = f"admin-{uuid_lib.uuid4().hex[:8]}"
    user, session_id = await _make_password_admin(app.state.sessions, username, "admin-pass-123")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(session_id)},
        ) as client:
            assert (await client.post("/api/autoeval/v1/auth/logout")).status_code == 200
            response = await client.get("/api/autoeval/v1/auth/me")
        assert response.status_code == 401
    finally:
        await _cleanup_user(app.state.sessions, user.id)
        await app.state.engine.dispose()


async def test_t_compat_01_local_mode_unchanged():
    app = _make_app(_settings(auth_mode="local", oauth_enabled_providers=[]))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            me = await client.get("/api/autoeval/v1/auth/me")
            login = await client.post(
                "/api/autoeval/v1/auth/password",
                json={"username": "someone", "password": "whatever"},
            )
        assert me.status_code == 200
        assert me.json()["data"]["provider"] == "local"
        assert me.json()["data"]["role"] == "superadmin"
        assert login.status_code == 409
    finally:
        await app.state.engine.dispose()


def test_t_cfg_01_hub_mode_requires_token():
    with pytest.raises(ValidationError):
        _settings(auth_mode="aiclusterhub", aiclusterhub_token="")
    settings = _settings(auth_mode="aiclusterhub", aiclusterhub_token="hub-secret")
    assert settings.auth_mode == "aiclusterhub"
    assert settings.aiclusterhub_token.get_secret_value() == "hub-secret"


def test_t_cfg_02_production_hub_mode_requires_https_public_endpoints():
    # 生产环境下 AiClusterHub 模式不要求 OAuth 凭据，但端点必须是公网 HTTPS。
    settings = _settings(
        environment="production",
        auth_mode="aiclusterhub",
        aiclusterhub_token="hub-secret",
        frontend_origin="https://app.example.com",
        oauth_redirect_base="https://app.example.com",
    )
    assert settings.auth_mode == "aiclusterhub"
    with pytest.raises(ValueError):
        _settings(
            environment="production",
            auth_mode="aiclusterhub",
            aiclusterhub_token="hub-secret",
            frontend_origin="http://app.example.com",
            oauth_redirect_base="https://app.example.com",
        )
    with pytest.raises(ValueError):
        _settings(
            environment="production",
            auth_mode="aiclusterhub",
            aiclusterhub_token="hub-secret",
            frontend_origin="https://localhost",
            oauth_redirect_base="https://app.example.com",
        )


def test_t_cfg_03_token_must_be_visible_ascii():
    with pytest.raises(ValidationError):
        _settings(auth_mode="aiclusterhub", aiclusterhub_token="密钥")
    with pytest.raises(ValidationError):
        _settings(auth_mode="aiclusterhub", aiclusterhub_token="has space")
    with pytest.raises(ValidationError):
        _settings(auth_mode="aiclusterhub", aiclusterhub_token=" token")


def test_t_cfg_04_hub_mode_with_oauth_provider_requires_same_hostname():
    with pytest.raises(ValidationError):
        _settings(
            environment="production",
            auth_mode="aiclusterhub",
            aiclusterhub_token="hub-secret",
            oauth_enabled_providers=["github"],
            github_client_id="gid",
            github_client_secret="gsec",
            frontend_origin="https://app.example.com",
            oauth_redirect_base="https://auth.example.com",
        )


async def test_t_id_10_name_refresh_on_later_request_live(isolated_database_url):
    user_id = _uid("rename")
    app = _make_app(_hub_settings(isolated_database_url))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            first = await client.get(
                "/api/autoeval/v1/auth/me",
                headers={TOKEN_HEADER: TOKEN, USER_ID_HEADER: user_id},
            )
            assert first.status_code == 200
            assert first.json()["data"]["login"] == f"hub-{user_id}"
            second = await client.get(
                "/api/autoeval/v1/auth/me", headers=_hub_headers(user_id, name="李明")
            )
            assert second.status_code == 200
            assert second.json()["data"]["login"] == "李明"
            assert second.json()["data"]["display_name"] == "李明"
        stored = await _fetch_hub_user(app.state.sessions, user_id)
        assert stored.login == "李明"
        assert stored.display_name == "李明"
    finally:
        await _cleanup_hub_user(app.state.sessions, user_id)
        await app.state.engine.dispose()


async def test_t_adm_05_cannot_promote_hub_account_live(isolated_database_url):
    app = _make_app(_hub_settings(isolated_database_url))
    username = f"admin-{uuid_lib.uuid4().hex[:8]}"
    admin_user, session_id = await _make_password_admin(
        app.state.sessions, username, "admin-pass-123", role="superadmin"
    )
    user_id = _uid("promote")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (
                await client.get("/api/autoeval/v1/auth/me", headers=_hub_headers(user_id))
            ).status_code == 200
        stored = await _fetch_hub_user(app.state.sessions, user_id)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(session_id)},
        ) as admin_client:
            response = await admin_client.patch(
                f"/api/autoeval/v1/admin/users/{stored.id}", json={"role": "admin"}
            )
        assert response.status_code == 403
        refreshed = await _fetch_hub_user(app.state.sessions, user_id)
        assert refreshed.role == "regular"
    finally:
        await _cleanup_hub_user(app.state.sessions, user_id)
        await _cleanup_user(app.state.sessions, admin_user.id)
        await app.state.engine.dispose()


async def test_t_adm_06_last_superadmin_ignores_hub_account_live(isolated_database_url):
    app = _make_app(_hub_settings(isolated_database_url))
    username = f"admin-{uuid_lib.uuid4().hex[:8]}"
    admin_user, session_id = await _make_password_admin(
        app.state.sessions, username, "admin-pass-123", role="superadmin"
    )
    user_id = _uid("ghost")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (
                await client.get("/api/autoeval/v1/auth/me", headers=_hub_headers(user_id))
            ).status_code == 200
        stored = await _fetch_hub_user(app.state.sessions, user_id)
        # 模拟历史数据：透传账号曾被提升为超管。
        async with app.state.sessions() as session:
            row = await session.get(PlatformUser, stored.id)
            row.role = "superadmin"
            github = PlatformUser(
                provider="github",
                provider_uid=user_id,
                login=user_id,
                display_name=user_id,
                role="superadmin",
            )
            session.add(github)
            await session.commit()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(session_id)},
        ) as admin_client:
            suspend_self = await admin_client.patch(
                f"/api/autoeval/v1/admin/users/{admin_user.id}", json={"suspended": True}
            )
            downgrade_self = await admin_client.patch(
                f"/api/autoeval/v1/admin/users/{admin_user.id}", json={"role": "regular"}
            )
            demote_ghost = await admin_client.patch(
                f"/api/autoeval/v1/admin/users/{stored.id}", json={"role": "regular"}
            )
        assert suspend_self.status_code == 409
        assert downgrade_self.status_code == 409
        assert demote_ghost.status_code == 200
        refreshed = await _fetch_hub_user(app.state.sessions, user_id)
        assert refreshed.role == "regular"
    finally:
        async with app.state.sessions() as session:
            await session.execute(
                delete(PlatformUser).where(
                    PlatformUser.provider == "github", PlatformUser.provider_uid == user_id
                )
            )
            await session.commit()
        await _cleanup_hub_user(app.state.sessions, user_id)
        await _cleanup_user(app.state.sessions, admin_user.id)
        await app.state.engine.dispose()
