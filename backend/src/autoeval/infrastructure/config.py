import urllib.parse
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    evaluation_follow_up_enabled: bool = True
    enforce_task_budget: bool = False
    billing_execution_config: Path | None = None
    langfuse_host: str | None = None
    langfuse_browser_url: str | None = None
    langfuse_project_id: str | None = None
    langfuse_public_key: SecretStr = SecretStr("")
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_content_mode: Literal["structural", "full"] = "full"
    archived_manifest_ids: list[uuid.UUID] = []
    archived_compilation_ids: list[uuid.UUID] = []
    planning_container_config: str | None = None
    model_config = SettingsConfigDict(env_prefix="AE_", env_file=".env", extra="ignore")
    environment: Literal["development", "test", "production"] = "development"
    auth_mode: Literal["local", "oauth", "aiclusterhub"] = "local"
    # AiClusterHub 对接层注入的预共享 token：仅 auth_mode=aiclusterhub 时使用
    aiclusterhub_token: SecretStr = SecretStr("")
    # 逗号分隔的纯文本列表（NoDecode 跳过 pydantic-settings 的 JSON 解码）
    oauth_enabled_providers: Annotated[list[str], NoDecode] = ["github", "gitcode"]
    # 首管理员引导白名单：provider:provider_uid（稳定标识，而非可变登录名）
    admin_accounts: Annotated[list[str], NoDecode] = []
    # 首超级管理员引导白名单：provider:provider_uid；仅账号创建时生效
    superadmin_accounts: Annotated[list[str], NoDecode] = []
    github_client_id: SecretStr = SecretStr("")
    github_client_secret: SecretStr = SecretStr("")
    gitcode_client_id: SecretStr = SecretStr("")
    gitcode_client_secret: SecretStr = SecretStr("")
    oauth_redirect_base: str = "http://127.0.0.1:8000"
    frontend_origin: str = "http://127.0.0.1:5173"
    session_ttl_hours: int = Field(default=168, ge=1, le=8760)
    database_url: SecretStr = SecretStr(
        "postgresql+asyncpg://autoeval:autoeval@127.0.0.1:5432/autoeval"
    )
    temporal_address: str = "127.0.0.1:7233"
    temporal_namespace: str = "default"
    s3_endpoint: str = "http://127.0.0.1:9000"
    s3_bucket: str = "autoeval-evidence"
    s3_access_key: SecretStr = SecretStr("local-development")
    s3_secret_key: SecretStr = SecretStr("local-development-only")
    dependency_timeout_seconds: float = 3.0
    poll_seconds: float = 5.0
    preflight_host_concurrency: int = Field(default=2, ge=1, le=2)
    secret_store_path: Path = Path(".secrets")
    unified_fixture_config: Path | None = None
    aisbench_monitor_config: Path | None = None
    aisbench_lock_path: Path = Path("tool-locks/aisbench.json")
    gpqa_activity_queue: str = "demo.gpqa.v1"
    gpqa_workflow_queue: str = "demo.workflow.v1"
    analysis_target_id: uuid.UUID | None = None
    analysis_resource_id: uuid.UUID | None = None
    analysis_activity_queue: str = "demo.result.v1"
    analysis_workflow_queue: str = "demo.workflow.v1"
    analysis_max_output_tokens: int = Field(default=2048, ge=1, le=4096)
    analysis_runner: Literal["native", "openai_compatible"] = "native"
    analysis_short_citations: bool = False
    evaluation_origin: Literal["real", "simulation"] = "real"
    allowed_model_hosts: list[str] = ["api.deepseek.com"]
    docker_executable: str = "docker"

    @field_validator(
        "oauth_enabled_providers", "admin_accounts", "superadmin_accounts", mode="before"
    )
    @classmethod
    def split_csv_list(cls, value):
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    def _ensure_secure_public_endpoints(self) -> None:
        """生产环境的 state/会话 Cookie 带 Secure 标记，只有 HTTPS 才能携带；
        同时拒绝回环地址（本机调试配置误带进生产会导致登录回调失败）。"""
        loopback_hosts = {"localhost", "127.0.0.1", "::1"}
        for label, value in (
            ("frontend origin", self.frontend_origin),
            ("OAuth redirect base", self.oauth_redirect_base),
        ):
            parsed = urllib.parse.urlsplit(value)
            if parsed.scheme != "https":
                raise ValueError(
                    f"Production requires an HTTPS {label}: "
                    "secure session cookies are not sent over plain HTTP"
                )
            if not parsed.hostname or parsed.hostname in loopback_hosts:
                raise ValueError(f"Production requires a public {label}")

    def _ensure_oauth_same_hostname(self) -> None:
        if (
            urllib.parse.urlsplit(self.frontend_origin).hostname
            != urllib.parse.urlsplit(self.oauth_redirect_base).hostname
        ):
            raise ValueError(
                "AE_FRONTEND_ORIGIN and AE_OAUTH_REDIRECT_BASE must use the same hostname "
                "for OAuth state and session cookies"
            )

    def _oauth_providers_ready(self) -> bool:
        enabled = set(self.oauth_enabled_providers)
        return (
            "github" in enabled
            and self.github_client_id.get_secret_value()
            and self.github_client_secret.get_secret_value()
        ) or (
            "gitcode" in enabled
            and self.gitcode_client_id.get_secret_value()
            and self.gitcode_client_secret.get_secret_value()
        )

    @model_validator(mode="after")
    def production_identity_config(self):
        # AiClusterHub 模式必须持有可见 ASCII 的预共享 token：
        # 非 ASCII 会让 secrets.compare_digest 在请求期抛 TypeError，故在启动时拒绝。
        if self.auth_mode == "aiclusterhub":
            token = self.aiclusterhub_token.get_secret_value()
            if (
                not token
                or not token.isascii()
                or not token.isprintable()
                or any(char.isspace() for char in token)
            ):
                raise ValueError(
                    "AiClusterHub auth mode requires AE_AICLUSTERHUB_TOKEN to be "
                    "non-empty visible ASCII without whitespace"
                )
        if self.environment != "production":
            return self
        if self.auth_mode == "local":
            # 免登录（local）模式仅限开发/测试环境。
            raise ValueError(
                "Production requires OAuth identity; AE_AUTH_MODE=local is development only"
            )
        if self.auth_mode == "aiclusterhub":
            # 由 AiClusterHub 对接层注入 token 与用户头，不依赖 OAuth provider 凭据，
            # 但前端源与回调地址仍需为非本机的 HTTPS 地址。
            self._ensure_secure_public_endpoints()
            # 只要配置了可用的 OAuth 提供方，登录入口仍会开放；此时回调与前端
            # 必须同主机名，否则 state/会话 Cookie 无法在回调时携带。
            if self._oauth_providers_ready():
                self._ensure_oauth_same_hostname()
            return self
        # oauth 模式：至少配置一个平台的完整应用凭据，否则拒绝启动。
        if not self._oauth_providers_ready():
            raise ValueError(
                "Production OAuth requires at least one fully configured enabled provider "
                "(matching credentials for a provider listed in AE_OAUTH_ENABLED_PROVIDERS)"
            )
        self._ensure_secure_public_endpoints()
        self._ensure_oauth_same_hostname()
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
