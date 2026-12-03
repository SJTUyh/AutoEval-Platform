import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from time import perf_counter
from uuid import uuid4

import boto3
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException
from temporalio.client import Client

from autoeval.analysis import analysis_is_configured
from autoeval.analysis import router as analysis_router
from autoeval.catalog.configuration import router as configuration_router
from autoeval.catalog.datasets import router as datasets_router
from autoeval.catalog.profiles import router as profiles_router
from autoeval.catalog.registry import router as registry_router
from autoeval.catalog.standard_inputs import router as standard_inputs_router
from autoeval.evaluation.evaluation_tasks import router as evaluation_tasks_router
from autoeval.evaluation.evaluations import router as evaluations_router
from autoeval.evaluation.executor_files import router as executor_files_router
from autoeval.evaluation.fixture_pipeline import router as fixture_pipeline_router
from autoeval.evaluation.monitored_execution import router as monitored_router
from autoeval.evaluation.runs import router as runs_router
from autoeval.evaluation.task_monitor import router as task_monitor_router
from autoeval.identity import cleanup_expired_identity_rows, ensure_superadmin_bootstrap
from autoeval.identity import router as identity_router
from autoeval.identity.admin import router as admin_router
from autoeval.identity.guards import require_admin, require_user
from autoeval.infrastructure.audit import router as audit_router
from autoeval.infrastructure.config import Settings, get_settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.platform_config import load_config_overlay
from autoeval.planning.routes import router as planning_router
from autoeval.reporting.badcase_export import router as badcase_export_router
from autoeval.reporting.badcases import router as badcase_router
from autoeval.reporting.case_history import router as case_history_router
from autoeval.reporting.data_workbench import router as data_workbench_router
from autoeval.reporting.langfuse_integration import router as langfuse_router
from autoeval.reporting.leaderboards import router as leaderboard_router
from autoeval.reporting.reports import router as reports_router
from autoeval.reporting.unified_outputs import router as unified_outputs_router
from autoeval.resources.docker_bindings import router as resources_router
from autoeval.resources.ssh_resources import router as ssh_resources_router
from autoeval.resources.targets import router as targets_router

request_log = logging.getLogger("autoeval.request")

IDENTITY_CLEANUP_INTERVAL_SECONDS = 3600
CONFIG_OVERLAY_RETRY_SECONDS = 5


async def _identity_cleanup_loop(app: FastAPI) -> None:
    """每小时清理一次过期的 OAuth state 与用户会话行。"""
    while True:
        await asyncio.sleep(IDENTITY_CLEANUP_INTERVAL_SECONDS)
        await cleanup_expired_identity_rows(app.state.sessions)


async def _config_overlay_retry(app: FastAPI) -> None:
    """数据库暂不可达时周期重试加载管理员保存的平台配置；成功后结束。"""
    while True:
        await asyncio.sleep(CONFIG_OVERLAY_RETRY_SECONDS)
        if await load_config_overlay(app.state.sessions, app.state.settings):
            app.state.platform_config_ready = True
            return


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app):
        app.state.settings = settings
        app.state.engine, app.state.sessions = create_database(settings)
        # 生产首次部署：库内无有效超管且未配置超管白名单时拒绝启动。
        # 仅配置 AE_ADMIN_ACCOUNTS 无法产生首位超管（管理员无权授予角色）。
        await ensure_superadmin_bootstrap(app.state.sessions, settings)
        # 管理员保存的平台配置在启动时叠加到运行时设置（预算开关、归档清单、Langfuse 链接）。
        # 加载失败时预算相关入口保持失败关闭，由后台任务周期重试，成功后自动恢复。
        app.state.platform_config_ready = await load_config_overlay(app.state.sessions, settings)
        config_task = None
        if not app.state.platform_config_ready:
            config_task = asyncio.create_task(_config_overlay_retry(app))
        # 过期登录 state 与会话行：启动即清理一次，此后每小时一轮
        await cleanup_expired_identity_rows(app.state.sessions)
        cleanup_task = asyncio.create_task(_identity_cleanup_loop(app))
        try:
            yield
        finally:
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup_task
            if config_task is not None:
                config_task.cancel()
                with suppress(asyncio.CancelledError):
                    await config_task
        await app.state.engine.dispose()

    app = FastAPI(title="AutoEval Backend", version="0.1.0", lifespan=lifespan)
    # 业务入口统一鉴权：user_auth = 需有效会话（本地模式自动放行），
    # admin_auth = 额外要求管理员角色（审计查询、平台级 Langfuse 配置）。
    user_guard = [Depends(require_user)]
    admin_guard = [Depends(require_user), Depends(require_admin)]
    app.include_router(identity_router)
    # 管理接口在路由内自带 require_admin 依赖（需要 Principal 记录审计 actor）
    app.include_router(admin_router)
    app.include_router(data_workbench_router, dependencies=user_guard)
    app.include_router(standard_inputs_router, dependencies=user_guard)
    app.include_router(unified_outputs_router, dependencies=user_guard)
    app.include_router(fixture_pipeline_router, dependencies=user_guard)
    app.include_router(task_monitor_router, dependencies=user_guard)
    app.include_router(monitored_router, dependencies=user_guard)
    app.include_router(planning_router, dependencies=user_guard)
    app.include_router(evaluation_tasks_router, dependencies=user_guard)
    app.include_router(executor_files_router, dependencies=user_guard)
    app.include_router(configuration_router, dependencies=user_guard)
    app.include_router(case_history_router, dependencies=user_guard)
    app.include_router(langfuse_router, dependencies=admin_guard)
    app.include_router(datasets_router, dependencies=user_guard)
    app.include_router(profiles_router, dependencies=user_guard)
    app.include_router(registry_router, dependencies=user_guard)
    app.include_router(targets_router, dependencies=user_guard)
    app.include_router(ssh_resources_router, dependencies=user_guard)
    app.include_router(resources_router, dependencies=user_guard)
    if settings.environment in {"development", "test"}:
        app.include_router(runs_router, dependencies=user_guard)
    app.include_router(evaluations_router, dependencies=user_guard)
    app.include_router(leaderboard_router, dependencies=user_guard)
    app.include_router(analysis_router, dependencies=user_guard)
    app.include_router(audit_router, dependencies=admin_guard)
    app.include_router(reports_router, dependencies=user_guard)
    app.include_router(badcase_router, dependencies=user_guard)
    app.include_router(badcase_export_router, dependencies=user_guard)

    @app.middleware("http")
    async def budget_entrypoints(request: Request, call_next):
        path = request.url.path.rstrip("/")
        # 统一测评提交与直接执行/探测都依赖预算判断：配置未就绪时全部失败关闭。
        budget_paths = {
            "/api/autoeval/v1/runs",
            "/api/autoeval/v1/aisbench-monitored/runs",
            "/api/autoeval/v1/planning/probes",
            "/api/autoeval/v1/evaluation-tasks",
        }
        if request.method == "POST" and path in budget_paths:
            if not getattr(request.app.state, "platform_config_ready", True):
                # 平台配置尚未加载完成：预算开关的真实值未知，
                # 依赖预算判断的执行入口一律失败关闭，直到后台重试加载成功
                return JSONResponse(
                    {
                        "detail": "Platform configuration is not loaded yet; "
                        "budget-dependent entrypoints are temporarily disabled"
                    },
                    status_code=503,
                )
            # 统一测评提交是预算生效后的正式路径，只做就绪校验，不做 409 拦截
            if path != "/api/autoeval/v1/evaluation-tasks" and (
                settings.enforce_task_budget and settings.billing_execution_config
            ):
                return JSONResponse(
                    {
                        "detail": "Active budget requires the unified evaluation-tasks flow; direct execution and paid probes are disabled"
                    },
                    status_code=409,
                )
        return await call_next(request)

    @app.middleware("http")
    async def correlation(request: Request, call_next):
        started = perf_counter()
        request.state.request_id = str(uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Server-Timing"] = f"app;dur={(perf_counter() - started) * 1000:.1f}"
        validation_ms = getattr(request.state, "report_validation_ms", None)
        if validation_ms is not None:
            response.headers["Server-Timing"] += f", report_validation;dur={validation_ms:.1f}"
        # One line per request; credentials, prompts and model payloads never appear here.
        request_log.info(
            "request_id=%s method=%s path=%s status=%s",
            request.state.request_id,
            request.method,
            request.url.path,
            response.status_code,
        )
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {"code": "HTTP_ERROR", "message": str(exc.detail)},
                "request_id": request.state.request_id,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        message = "Invalid request"
        if request.url.path == "/api/autoeval/v1/standard-inputs/preview":
            error = exc.errors()[0]
            field = ".".join(str(part) for part in error["loc"][1:])
            message = f"请检查输入包 {field}：{error['msg']}"
        return JSONResponse(
            status_code=422,
            content={
                "error": {"code": "VALIDATION_ERROR", "message": message},
                "request_id": request.state.request_id,
            },
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        return JSONResponse(
            status_code=500,
            content={
                "error": {"code": "INTERNAL_ERROR", "message": "Internal server error"},
                "request_id": getattr(request.state, "request_id", "unknown"),
            },
        )

    @app.get("/health/live")
    async def live():
        return {"status": "alive"}

    @app.get("/health/ready")
    async def ready(request: Request):
        async def database():
            async with request.app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))

        async def temporal():
            client = await Client.connect(
                settings.temporal_address, namespace=settings.temporal_namespace
            )
            await client.service_client.check_health()

        def storage():
            from botocore.config import Config

            client = boto3.client(
                "s3",
                endpoint_url=settings.s3_endpoint,
                aws_access_key_id=settings.s3_access_key.get_secret_value(),
                aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
                config=Config(connect_timeout=2, read_timeout=2, retries={"max_attempts": 0}),
            )
            try:
                client.head_bucket(Bucket=settings.s3_bucket)
            finally:
                client.close()

        async def check(coro):
            try:
                await asyncio.wait_for(coro, settings.dependency_timeout_seconds)
                return "ready"
            except Exception:  # noqa: BLE001 -- readiness isolates third-party dependency failures
                return "unavailable"

        results = await asyncio.gather(
            check(database()), check(temporal()), check(asyncio.to_thread(storage))
        )
        checks = dict(zip(("database", "temporal", "storage"), results))
        return JSONResponse(
            status_code=200 if all(x == "ready" for x in results) else 503,
            content={"checks": checks},
        )

    @app.get("/api/autoeval/v1/system/capabilities")
    async def capabilities(request: Request):
        return {
            "data": {
                "workspace_mode": "single",
                "subject": "local-operator",
                "foundation": True,
                "evaluation_enabled": False,
                "gpqa_exploration_enabled": True,
                "planning_enabled": True,
                "planning_datasets": ["GPQA", "MMMU-Pro", "DeepSWE"],
                "planned_execution_requires_resource_preflight": True,
                "analysis_enabled": analysis_is_configured(settings),
                "executor_files_enabled": settings.environment in {"development", "test"},
                "data_workbench_enabled": settings.environment in {"development", "test"},
                "aurora_enabled": False,
                "customer_ssh_enabled": True,
                "customer_ssh_scope": "gpqa_lite_exploration",
            },
            "request_id": request.state.request_id,
        }

    return app


app = create_app()
