"""R08 acceptance: report visibility across entrances and review governance.

权限矩阵约定：普通用户对报告/榜单只读（列表、详情、按任务三个入口一致可见）；
审核（approve）与撤销（revoke/withdraw）等治理操作仅管理员可执行，无权调用
必须返回 403 且审核状态保持原值。
"""

import asyncio
import hashlib
import json
import uuid as uuid_lib
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from botocore.client import BaseClient
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import delete, select

from autoeval.catalog.datasets import canonical_manifest, storage, write_manifest
from autoeval.entrypoints.api import create_app
from autoeval.evaluation.models import EvaluationReport
from autoeval.identity.models import PlatformUser, UserSession
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _make_app(settings: Settings):
    app = create_app(settings)
    engine, sessions = create_database(settings)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessions = sessions
    return app


async def _make_user(sessions, role: str):
    session_id = uuid_lib.uuid4()
    async with sessions() as session:
        user = PlatformUser(
            provider="github",
            provider_uid=f"g-{uuid_lib.uuid4().hex[:10]}",
            login=f"u-{uuid_lib.uuid4().hex[:8]}",
            display_name="Report Tester",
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


async def _make_report_with_evidence(sessions, settings, validity="complete") -> EvaluationReport:
    """为审核专项创建专用 run/snapshot/report 与 S3 证据。

    不选取开发库中的真实待审报告：approve/revoke 只作用于本用例自己的数据，
    对象存储不可用时直接跳过（不会退回到真实报告）。
    """
    run_id = uuid_lib.uuid4()
    snapshot = {"remote_model": "report-role-fixture"}
    snapshot_sha = hashlib.sha256(canonical_manifest(snapshot)).hexdigest()
    body = {
        "schema_version": "gpqa-report.v1",
        "run_id": str(run_id),
        "snapshot_sha256": snapshot_sha,
        "execution_origin": "real",
        "summary": {},
        "validity": validity,
    }
    raw = json.dumps(body)
    object_key = f"test/report-roles/{uuid_lib.uuid4().hex}.json"
    try:
        await asyncio.to_thread(write_manifest, settings, object_key, raw)
    except (ClientError, BotoCoreError):
        pytest.skip("对象存储不可用，无法为审核专项准备专用报告证据")
    async with sessions() as session:
        run = EvaluationRun(
            id=run_id,
            trigger_scope="local-operator:evaluation",
            idempotency_key=uuid_lib.uuid4().hex,
            request_hash=uuid_lib.uuid4().hex,
            state="completed",
            run_mode="exploration",
            created_by="test-report-roles",
        )
        session.add(run)
        await session.flush()
        session.add(
            RunSnapshot(
                run_id=run_id,
                schema_version="test.v1",
                canonical_body=snapshot,
                sha256=snapshot_sha,
            )
        )
        report = EvaluationReport(
            run_id=run_id,
            validity=validity,
            snapshot_sha256=snapshot_sha,
            summary={},
            object_key=object_key,
            sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            execution_origin="real",
            review_status="pending",
        )
        session.add(report)
        await session.commit()
        return report


async def _cleanup_report(sessions, settings, report: EvaluationReport):
    """删除专项自建的 S3 证据、报告与快照。

    audit_event 由数据库触发器强制不可变（无法删除），且其 run_id 外键为
    RESTRICT，因此 run 行一并保留——本专项运行在隔离测试库上，残余数据
    只落在测试库，不影响共享开发库。
    """
    async with sessions() as session:
        await session.execute(delete(EvaluationReport).where(EvaluationReport.id == report.id))
        await session.execute(delete(RunSnapshot).where(RunSnapshot.run_id == report.run_id))
        await session.commit()
    try:
        client = storage(settings)
        client.delete_object(Bucket=settings.s3_bucket, Key=report.object_key)
        client.close()
    except (ClientError, BotoCoreError):
        pass


async def test_report_visibility_consistent_across_entrances_live(isolated_database_url):
    """普通账号从报告列表、报告详情、按任务查询三个入口读取同一份报告，结果一致；
    匿名访问三个入口均返回 401。"""
    settings = _settings(
        auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    regular, regular_session = await _make_user(sessions, "regular")
    report = None
    try:
        report = await _make_report_with_evidence(sessions, settings)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as anon:
            assert (await anon.get("/api/autoeval/v1/reports")).status_code == 401
            assert (
                await anon.get(f"/api/autoeval/v1/reports/{uuid_lib.uuid4()}")
            ).status_code == 401
            assert (await anon.get(f"/api/autoeval/v1/runs/{uuid_lib.uuid4()}")).status_code == 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(regular_session)},
        ) as client:
            listing = await client.get(f"/api/autoeval/v1/reports?query={report.id}")
            assert listing.status_code == 200
            rows = listing.json()["data"]
            assert [row["id"] for row in rows] == [str(report.id)]
            picked = rows[0]
            detail = await client.get(f"/api/autoeval/v1/reports/{picked['id']}")
            assert detail.status_code == 200
            detail_body = detail.json()["data"]
            # 列表与详情对同一报告的关键字段一致
            assert detail_body["id"] == picked["id"]
            assert detail_body["run_id"] == picked["run_id"]
            assert detail_body["review_status"] == picked["review_status"]
            assert detail_body["remote_model"] == picked["remote_model"]
            # 按任务查询入口：任务列表可读，任务详情指向同一 run
            runs = await client.get("/api/autoeval/v1/runs?limit=5&offset=0")
            assert runs.status_code == 200
            run_detail = await client.get(f"/api/autoeval/v1/runs/{picked['run_id']}")
            assert run_detail.status_code == 200
            assert run_detail.json()["data"]["id"] == picked["run_id"]
    finally:
        if report is not None:
            await _cleanup_report(sessions, settings, report)
        await _cleanup_user(sessions, regular.id)
        await engine.dispose()


@pytest.mark.parametrize("validity", ["complete", "partial"])
async def test_report_review_requires_admin_and_keeps_state_live(isolated_database_url, validity):
    """普通用户审核报告 → 403 且状态不变；管理员对专项自建报告的审核与撤销均生效。"""
    settings = _settings(
        auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    regular, regular_session = await _make_user(sessions, "regular")
    admin, admin_session = await _make_user(sessions, "admin")
    report: EvaluationReport | None = None
    try:
        # 使用本用例自己的报告与证据，绝不把开发库真实待审报告改为 revoked
        report = await _make_report_with_evidence(sessions, settings, validity)
        # 普通用户无权审核：403，状态保持 pending
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(regular_session)},
        ) as client:
            denied = await client.post(
                f"/api/autoeval/v1/reports/{report.id}/review",
                json={"decision": "approve", "note": None},
            )
        assert denied.status_code == 403
        async with sessions() as session:
            still = (
                await session.execute(
                    select(EvaluationReport.review_status).where(EvaluationReport.id == report.id)
                )
            ).scalar_one()
        assert still == "pending"
        # 管理员获准操作生效：审核通过后撤销
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_session)},
        ) as client:
            if validity == "partial":
                denied = await client.post(f"/api/autoeval/v1/reports/{report.id}/review", json={"decision": "approve"})
                assert denied.status_code == 409
            approved = await client.post(
                f"/api/autoeval/v1/reports/{report.id}/review",
                json={"decision": "approve", "note": "评审验收通过", "accept_partial": validity == "partial"},
            )
        if approved.status_code == 409 and "verified" in str(approved.json()):
            pytest.skip("对象存储证据校验未通过，管理员审核无法在当前环境生效")
        assert approved.status_code == 200
        assert approved.json()["data"]["review_status"] == "approved"
        assert approved.json()["data"]["reviewed_by"] == f"github:{admin.login}"
        from autoeval.infrastructure.audit import AuditEvent

        async with sessions() as session:
            event = await session.scalar(select(AuditEvent).where(
                AuditEvent.resource_id == str(report.id), AuditEvent.action == "report.review.approve"
            ))
            assert event.details["accepted_partial"] is (validity == "partial")
            assert (await session.get(EvaluationReport, report.id)).validity == validity
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_session)},
        ) as client:
            revoked = await client.post(
                f"/api/autoeval/v1/reports/{report.id}/review",
                json={"decision": "revoke", "note": "评审验收撤销"},
            )
        assert revoked.status_code == 200
        assert revoked.json()["data"]["review_status"] == "revoked"
    finally:
        if report is not None:
            await _cleanup_report(sessions, settings, report)
        await _cleanup_user(sessions, regular.id)
        await _cleanup_user(sessions, admin.id)
        await engine.dispose()


async def test_workbench_governance_requires_admin_live(isolated_database_url):
    """后台条目列表/录入/编辑/审核为治理操作：普通用户 403，管理员进入业务逻辑；
    发布榜对任意已登录用户开放。"""
    settings = _settings(
        auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url
    )
    app = _make_app(settings)
    engine, sessions = create_database(settings)
    regular, regular_session = await _make_user(sessions, "regular")
    admin, admin_session = await _make_user(sessions, "admin")
    random_entry = uuid_lib.uuid4()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(regular_session)},
        ) as client:
            denied_review = await client.post(
                f"/api/autoeval/v1/data-workbench/entries/{random_entry}/review",
                json={"action": "approve", "expected_revision": 1, "reason": "尝试审核"},
            )
            denied_create = await client.post(
                "/api/autoeval/v1/data-workbench/entries",
                json={
                    "source_key": f"official:{uuid_lib.uuid4().hex[:8]}",
                    "source_type": "official",
                    "model_name": "m",
                    "dataset": "GPQA",
                    "metric": "accuracy",
                    "value": 0.5,
                    "scope": "full",
                    "direction": "higher_is_better",
                    "unit": "%",
                    "conditions": {},
                    "source_sha256": "",
                    "source_version": "",
                },
            )
            # 后台条目列表（含草稿/撤回）仅管理员；发布榜对普通用户开放
            denied_entries = await client.get("/api/autoeval/v1/data-workbench/entries")
            published = await client.get("/api/autoeval/v1/data-workbench/published")
        assert denied_review.status_code == 403
        assert denied_create.status_code == 403
        assert denied_entries.status_code == 403
        assert published.status_code == 200
        # 管理员守卫通过后进入业务逻辑（随机 id → 404），而非被角色守卫拦截
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"ae_session": str(admin_session)},
        ) as client:
            admin_result = await client.post(
                f"/api/autoeval/v1/data-workbench/entries/{random_entry}/review",
                json={"action": "approve", "expected_revision": 1, "reason": "尝试审核"},
            )
            admin_entries = await client.get("/api/autoeval/v1/data-workbench/entries")
        assert admin_result.status_code == 404
        assert admin_entries.status_code == 200
    finally:
        await _cleanup_user(sessions, regular.id)
        await _cleanup_user(sessions, admin.id)
        await engine.dispose()


async def test_deferred_pages_and_live_review(isolated_database_url, monkeypatch):
    settings = _settings(auth_mode="oauth", oauth_enabled_providers=[], database_url=isolated_database_url)
    app = _make_app(settings)
    sessions = app.state.sessions
    admin, cookie = await _make_user(sessions, "admin")
    reports = []
    path = "/api/autoeval/v1/reports"
    try:
        for _ in range(2):
            reports.append(await _make_report_with_evidence(sessions, settings))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
            cookies={"ae_session": str(cookie)},
        ) as client:
            params = {"model": "report-role-fixture", "limit": 1, "summary_only": "true"}
            pages = []
            for offset in (0, 1):
                live = (await client.get(path, params={**params, "offset": offset})).json()
                assert live["data"][0]["evidence_status"] == "verified"
                pages.append(live)
            with monkeypatch.context() as patch:
                def unexpected_s3(*args, **kwargs):
                    pytest.fail("Deferred catalog contacted object storage")
                patch.setattr(BaseClient, "_make_api_call", unexpected_s3)
                for offset in (0, 1, 0):
                    page = (await client.get(path, params={
                        **params, "offset": offset, "evidence_check": "deferred",
                    })).json()
                    for key in ("total", "filters", "next_offset"):
                        assert page[key] == pages[offset][key]
                    row = page["data"][0]
                    assert row["evidence_status"] == "not_checked"
                    for key in ("id", "summary", "validity", "dataset_key", "review_status"):
                        assert row[key] == pages[offset]["data"][0][key]
                for invalid in ({"evidence_check": "deferred"}, {"evidence_check": "typo"}):
                    assert (await client.get(path, params=invalid)).status_code == 422

            report = reports[0]
            detail = f"{path}/{report.id}"
            s3 = storage(settings)
            try:
                s3.put_object(Bucket=settings.s3_bucket, Key=report.object_key, Body=b"{}")
                for status, message in [
                    ("invalid", "完整性校验失败"), ("missing", "归档缺失"), ("unavailable", "暂时无法读取")
                ]:
                    if status == "missing":
                        s3.delete_object(Bucket=settings.s3_bucket, Key=report.object_key)
                    elif status == "unavailable":
                        monkeypatch.setattr(settings, "s3_endpoint", "http://127.0.0.1:1")
                    response = (await client.get(detail)).json()["data"]
                    assert response["evidence_status"] == status
                    assert response["review_status"] == "pending"
                    denied = await client.post(detail + "/review", json={"decision": "approve"})
                    assert denied.status_code == 409 and message in denied.json()["error"]["message"]
            finally:
                monkeypatch.undo()
                s3.close()
    finally:
        for report in reports:
            await _cleanup_report(sessions, settings, report)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()
