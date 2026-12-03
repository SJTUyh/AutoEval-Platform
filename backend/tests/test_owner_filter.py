"""创建人筛选（只看我/所有人）与列表元数据的契约和真实 PostgreSQL 验收。"""

import asyncio
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime

import asyncpg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from autoeval.catalog.models import TestConfigVersion
from autoeval.entrypoints.api import create_app
from autoeval.identity.guards import Principal, actor_label, owner_condition, owner_login
from autoeval.identity.models import PlatformUser
from autoeval.identity.routes import _bind_legacy_owners_before_rename
from autoeval.infrastructure.config import Settings, get_settings
from autoeval.infrastructure.models import Base, EvaluationRun, RunEvent, RunSnapshot


def test_owner_identity_uses_stable_user_id_and_login_for_display():
    principal = Principal(
        id="user-1",
        provider="gitcode",
        login="alice",
        display_name="Alice",
        email=None,
        avatar_url=None,
        role="user",
    )
    # 归属记录带稳定用户 ID，登录名仅用于展示。
    assert actor_label(principal) == "gitcode:user-1:alice"
    assert owner_login("gitcode:user-1:alice") == "alice"
    # 兼容历史 provider:login 与纯 login 记录。
    assert owner_login("gitcode:alice") == "alice"
    assert owner_login("local-operator") == "local-operator"
    assert owner_login(None) == ""
    assert owner_login("aiclusterhub:user-1:团队:甲") == "团队:甲"
    hub = replace(principal, provider="aiclusterhub", login="local-operator")
    hub_sql = str(
        owner_condition(TestConfigVersion.created_by, hub).compile(
            compile_kwargs={"literal_binds": True}
        )
    )
    assert "aiclusterhub:user-1:" in hub_sql
    assert "local-operator" not in hub_sql

    compiled = str(
        owner_condition(TestConfigVersion.created_by, principal).compile(
            compile_kwargs={"literal_binds": True}
        )
    )
    # 稳定 ID 前缀匹配保证改名后仍能找回资源；历史 login 记录继续命中。
    assert "gitcode:user-1:" in compiled
    assert "LIKE" in compiled
    assert "gitcode:alice" in compiled


def test_list_endpoints_expose_mine_filter_and_owner_metadata():
    schema = create_app(Settings(environment="test", auth_mode="local")).openapi()
    for path, model in [
        ("/api/autoeval/v1/test-configs", "ConfigListItem"),
        ("/api/autoeval/v1/evaluation-tasks", "TaskListItem"),
        ("/api/autoeval/v1/reports", "ReportView"),
    ]:
        parameters = {item["name"] for item in schema["paths"][path]["get"]["parameters"]}
        assert "mine" in parameters
        properties = schema["components"]["schemas"][model]["properties"]
        assert {"created_by", "created_by_name", "created_at", "updated_at"} <= set(properties)


async def _connect_admin():
    source = make_url(get_settings().database_url.get_secret_value())
    return await asyncpg.connect(
        host=source.host,
        port=source.port or 5432,
        user=source.username,
        password=source.password,
        database=source.database,
    )


async def _create_database(database: str) -> None:
    admin = await _connect_admin()
    try:
        await admin.execute(f'CREATE DATABASE "{database}"')
    finally:
        await admin.close()


async def _drop_database(database: str) -> None:
    admin = await _connect_admin()
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
    finally:
        await admin.close()


@pytest.mark.skipif(
    not os.getenv("AE_INFRA_TEST"), reason="Explicit PostgreSQL acceptance required"
)
def test_owner_filter_and_metadata_on_config_and_task_lists():
    database = "autoeval_owner_test_" + uuid.uuid4().hex
    asyncio.run(_create_database(database))
    try:
        _assert_owner_filter(database)
    finally:
        asyncio.run(_drop_database(database))


def _assert_owner_filter(database: str) -> None:
    source = make_url(get_settings().database_url.get_secret_value())
    settings = get_settings().model_copy(
        update={
            "database_url": SecretStr(
                source.set(database=database).render_as_string(hide_password=False)
            ),
            "environment": "test",
            "auth_mode": "local",
        }
    )
    engine = create_async_engine(settings.database_url.get_secret_value())
    other_config_key = "other-" + uuid.uuid4().hex
    owner_run_id = uuid.uuid4()
    other_run_id = uuid.uuid4()
    legacy_run_id = uuid.uuid4()

    async def setup():
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions() as session, session.begin():
                session.add(
                    TestConfigVersion(
                        config_key=other_config_key,
                        display_name="他人配置",
                        version=1,
                        version_label="v1",
                        kind="custom",
                        content_hash="0" * 64,
                        created_by="gitcode:other-user",
                    )
                )
                for run_id, created_by in [
                    (owner_run_id, "local:local-operator:local-operator"),
                    # 历史记录：provider:login 与纯 login 都应算作本人。
                    (legacy_run_id, "local-operator"),
                    (other_run_id, "gitcode:other-user"),
                ]:
                    session.add(
                        EvaluationRun(
                            id=run_id,
                            trigger_scope="local-operator:evaluation",
                            idempotency_key="owner-" + run_id.hex,
                            request_hash="a" * 64,
                            run_mode="exploration",
                            created_by=created_by,
                            created_at=datetime(2024, 1, 1, tzinfo=UTC),
                        )
                    )
                    session.add(
                        RunSnapshot(
                            run_id=run_id,
                            schema_version="planned-run.v1",
                            canonical_body={
                                "execution_origin": "real",
                                "remote_model": "owner-filter-model",
                                "resource_kind": "docker_local",
                                "inputs": {"tasks": [{"dataset": "GPQA"}]},
                            },
                            sha256="b" * 64,
                        )
                    )
                await session.flush()
                session.add(
                    RunEvent(
                        run_id=owner_run_id,
                        seq=1,
                        type="completed",
                        body={},
                        created_at=datetime(2024, 1, 2, tzinfo=UTC),
                    )
                )
        finally:
            await engine.dispose()

    asyncio.run(setup())
    config_key = "owner-" + uuid.uuid4().hex
    payload = {
        "config_key": config_key,
        "display_name": "我的配置",
        "version_label": "v1",
        "expected_version": 0,
        "items": {
            "GPQA": {
                "output": 100,
                "concurrency": 1,
                "temperature": 0.5,
                "top_p": 1,
                "scope": "全量",
            }
        },
    }
    with TestClient(create_app(settings)) as client:
        created = client.post("/api/autoeval/v1/test-configs", json=payload)
        assert created.status_code == 201, created.text
        created_data = created.json()["data"]
        assert created_data["created_by"] == "local:local-operator:local-operator"
        assert created_data["created_by_name"] == "local-operator"
        assert created_data["created_at"]

        async def append_other_version():
            async with engine.begin() as conn:
                await conn.execute(
                    TestConfigVersion.__table__.insert().values(
                        config_key=config_key,
                        display_name="共享配置",
                        version=2,
                        version_label="v2",
                        kind="custom",
                        content_hash="1" * 64,
                        created_by="gitcode:other-user",
                    )
                )
            await engine.dispose()

        asyncio.run(append_other_version())
        mine = client.get("/api/autoeval/v1/test-configs?limit=200&mine=true").json()["data"]
        assert {row["config_key"] for row in mine} == {config_key}
        assert {
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        } <= set(mine[0])

        assert [(row["version"], row["latest_version"]) for row in mine] == [(1, 2)]
        payload.update(version_label="v3", expected_version=mine[0]["latest_version"])
        assert client.post("/api/autoeval/v1/test-configs", json=payload).status_code == 201
        payload.update(version_label="stale")
        assert client.post("/api/autoeval/v1/test-configs", json=payload).status_code == 409

        everyone = client.get("/api/autoeval/v1/test-configs?limit=200").json()["data"]
        others = [row for row in everyone if row["config_key"] == other_config_key]
        assert others and others[0]["created_by"] == "gitcode:other-user"
        assert others[0]["created_by_name"] == "other-user"

        mine_tasks = client.get("/api/autoeval/v1/evaluation-tasks?limit=50&mine=true").json()
        assert {row["id"] for row in mine_tasks["data"]} == {
            str(owner_run_id),
            str(legacy_run_id),
        }
        assert mine_tasks["statistics"]["total"] == 2
        owner_row = next(row for row in mine_tasks["data"] if row["id"] == str(owner_run_id))
        assert owner_row["created_by_name"] == "local-operator"
        assert owner_row["updated_at"].startswith("2024-01-02")
        assert owner_row["created_at"].startswith("2024-01-01")

        all_tasks = client.get("/api/autoeval/v1/evaluation-tasks?limit=50").json()
        assert all_tasks["statistics"]["total"] == 3
        assert {row["id"] for row in all_tasks["data"]} >= {str(other_run_id)}


@pytest.mark.parametrize("shared_login", [False, True])
async def test_rename_binds_only_unambiguous_legacy_owners(isolated_database_url, shared_login):
    engine = create_async_engine(isolated_database_url)
    login = uuid.uuid4().hex
    try:
        async with async_sessionmaker(engine)() as session:
            user = PlatformUser(
                provider="github", provider_uid=login, login=login, display_name=login
            )
            session.add(user)
            if shared_login:
                session.add(
                    PlatformUser(
                        provider="gitcode", provider_uid=login, login=login, display_name=login
                    )
                )
            rows = [
                TestConfigVersion(
                    config_key=login,
                    display_name=login,
                    version=i,
                    version_label=str(i),
                    kind="custom",
                    content_hash="0" * 64,
                    created_by=label,
                )
                for i, label in enumerate([login, f"github:{login}", f"gitcode:{login}"], start=1)
            ]
            session.add_all(rows)
            await session.flush()
            stable = f"github:{user.id}:{login}"
            await _bind_legacy_owners_before_rename(session, user)
            assert [row.created_by for row in rows] == [
                login if shared_login else stable,
                stable,
                f"gitcode:{login}",
            ]
    finally:
        await engine.dispose()
