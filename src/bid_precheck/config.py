"""配置：从环境变量和仓库根目录的 .env 读取。

默认按「正式环境」处理（APP_ENV=prod、开发期切换身份关闭），这样漏配环境变量时是失败关闭，
不会意外打开开发后门。本地开发用 scripts/run_dev.sh 启动，它会显式设成开发环境。
"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from psycopg.conninfo import make_conninfo
from pydantic import BeforeValidator, Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RED_BATCH_SIZE = 5
DEFAULT_YELLOW_BATCH_SIZE = 6
DEFAULT_LOW_RISK_BATCH_SIZE = 16
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high"]
OptionalEffort = Annotated[
    ReasoningEffort | None, BeforeValidator(lambda value: None if value == "" else value),
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env", extra="ignore", hide_input_in_errors=True
    )

    app_env: Literal["dev", "prod"] = "prod"
    # 开发期切换身份：只允许在 app_env=dev 时打开，否则拒绝启动（见 app.check_startup_safety）
    dev_identity_switch: bool = False
    dev_identities_file: Path = REPO_ROOT / "db" / "seeds" / "dev_identities.json"

    session_cookie_secure: bool = False
    session_ttl_seconds: int = Field(default=7 * 24 * 3600, ge=300, le=30 * 24 * 3600)
    auth_max_failed_attempts: int = Field(default=5, ge=3, le=20)
    auth_lockout_minutes: int = Field(default=15, ge=1, le=1440)

    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_name: str = "bid_precheck"
    # Web 后端只用 app_web 账号连库；后台 Worker 用 app_worker 连库。
    # 两者均为非表所有者、无 BYPASSRLS。各进程只在构造自身连接信息时要求对应密码。
    app_web_password: str | None = None
    app_worker_password: str | None = None
    db_pool_min: int = Field(default=1, ge=0)
    db_pool_max: int = Field(default=10, ge=1)

    # 后台 Worker（F3）
    worker_pool_min: int = Field(default=1, ge=0)
    worker_pool_max: int = Field(default=10, ge=1)
    worker_lease_seconds: int = Field(default=300, ge=10, le=3600)
    worker_heartbeat_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    worker_poll_interval_seconds: float = Field(default=0.5, gt=0, allow_inf_nan=False)
    worker_concurrency: int = Field(default=2, ge=1)
    worker_parse_only: bool = False
    worker_retry_base_delay_seconds: float = Field(default=2.0, allow_inf_nan=False)
    worker_retry_max_delay_seconds: float = Field(default=30.0, allow_inf_nan=False)

    # 只有创建真实模型客户端时才需要密钥。
    llm_base_url: str = "https://api.deepseek.com"
    llm_api_key: str | None = Field(default=None, repr=False, exclude=True)
    llm_model: str = "deepseek-flash"
    llm_reasoning_effort: OptionalEffort = None
    stage1_switches_reasoning_effort: OptionalEffort = "none"
    stage3_vlm_reasoning_effort: OptionalEffort = None
    stage3_quote_reasoning_effort: OptionalEffort = None
    stage3_segment_scan_reasoning_effort: OptionalEffort = "none"
    stage3_low_risk_reasoning_effort: OptionalEffort = "none"
    llm_timeout_seconds: float = Field(default=120.0, ge=1.0, le=600.0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_global_max_concurrency: int = Field(default=8, ge=1, le=128)
    llm_tenant_max_concurrency: int = Field(default=3, ge=1)
    llm_input_price_cny_per_1m: Decimal = Field(default=Decimal("0"), ge=0)
    llm_cached_input_price_cny_per_1m: Decimal | None = Field(default=None, ge=0)
    llm_output_price_cny_per_1m: Decimal = Field(default=Decimal("0"), ge=0)

    stage3_full_bid_prefix_enabled: bool = True
    stage3_full_bid_max_pages: int = Field(default=50, ge=1, le=200)
    stage3_full_bid_max_chars: int = Field(default=38000, ge=2000, le=200000)
    stage3_batch_review_enabled: bool = True
    stage3_red_batch_size: int = Field(default=DEFAULT_RED_BATCH_SIZE, ge=1, le=20)
    stage3_yellow_batch_size: int = Field(default=DEFAULT_YELLOW_BATCH_SIZE, ge=1, le=30)
    stage3_low_risk_batch_size: int = Field(default=DEFAULT_LOW_RISK_BATCH_SIZE, ge=1, le=30)
    stage3_long_cluster_max_pages: int = Field(default=14, ge=4, le=40)
    stage3_retrieval_top_k: int = Field(default=10, ge=1, le=20)
    stage3_llm_segment_scan_enabled: bool = True
    stage3_red_pass_recheck_enabled: bool = True
    stage3_vector_rrf_weight: float = Field(default=0.35, ge=0.0, le=2.0)

    vlm_enabled: bool = True
    vlm_base_url: str | None = None
    vlm_api_key: str | None = Field(default=None, repr=False, exclude=True)
    vlm_model: str | None = None
    vlm_render_dpi: int = Field(default=150, ge=72, le=300)

    embedding_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    embedding_api_key: str | None = Field(default=None, repr=False, exclude=True)
    embedding_model: str = "text-embedding-v4"
    embedding_timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)

    def effective_vlm_config(self) -> tuple[str, str, str] | None:
        key = (self.vlm_api_key or "").strip() or (self.llm_api_key or "").strip()
        if not self.vlm_enabled or not key:
            return None
        return (
            (self.vlm_base_url or "").strip() or self.llm_base_url,
            key,
            (self.vlm_model or "").strip() or self.llm_model,
        )

    # 逐页原生文字层解析与本地单飞缓存（F4）
    header_crop_ratio: float = 0.09
    footer_crop_ratio: float = 0.09
    scan_image_min_area_ratio: float = 0.30
    pdf_cache_dir: Path | None = None
    pdf_cache_max_bytes: int = 2 * 1024 * 1024 * 1024
    pdf_cache_ttl_seconds: int = 1200

    # 对象存储（本地 SeaweedFS / 首期阿里云 OSS，统一 S3 接口）
    s3_host: str = "127.0.0.1"
    s3_port: int = 8333   # 和 docker-compose / .env 的 S3_PORT 一致
    s3_endpoint: str | None = None   # 不填时用 http://{s3_host}:{s3_port}；上云填 OSS 地址
    s3_public_endpoint: str | None = None  # 仅浏览器预签名使用，留空复用内部地址
    s3_region: str = "us-east-1"
    s3_access_key: str
    s3_secret_key: str
    s3_bucket: str = "bid-precheck-dev"
    # 临时下载链接有效期（秒）
    presign_expires_seconds: int = 300

    # 单个上传文件上限：500 MB（可通过环境变量覆写）
    upload_max_bytes: int = Field(default=500 * 1024 * 1024, ge=1)

    @model_validator(mode="after")
    def _validate_llm_settings(self) -> "Settings":
        if self.llm_tenant_max_concurrency > self.llm_global_max_concurrency:
            raise ValueError("llm_tenant_max_concurrency 不能超过 llm_global_max_concurrency")
        return self

    @model_validator(mode="after")
    def _validate_runtime_settings(self) -> "Settings":
        if self.db_pool_min > self.db_pool_max:
            raise ValueError("db_pool_min 不能超过 db_pool_max")
        if self.worker_pool_min > max(self.worker_pool_max, self.worker_concurrency + 2):
            raise ValueError("worker_pool_min 不能超过实际连接池容量")
        if self.worker_heartbeat_seconds >= self.worker_lease_seconds / 2:
            raise ValueError("worker_heartbeat_seconds 必须小于租约时长的一半")
        if not (0.0 <= self.header_crop_ratio < 0.5):
            raise ValueError("header_crop_ratio 必须在 [0.0, 0.5) 之间")
        if not (0.0 <= self.footer_crop_ratio < 0.5):
            raise ValueError("footer_crop_ratio 必须在 [0.0, 0.5) 之间")
        if self.header_crop_ratio + self.footer_crop_ratio >= 0.8:
            raise ValueError("header_crop_ratio + footer_crop_ratio 必须小于 0.8")
        if not (0.0 < self.scan_image_min_area_ratio <= 1.0):
            raise ValueError("scan_image_min_area_ratio 必须在 (0.0, 1.0] 之间")
        if self.pdf_cache_max_bytes < 1024 * 1024:
            raise ValueError("pdf_cache_max_bytes 至少为 1 MB")
        if self.pdf_cache_ttl_seconds < 1:
            raise ValueError("pdf_cache_ttl_seconds 至少为 1 秒")
        if self.worker_retry_base_delay_seconds < 0.0:
            raise ValueError("worker_retry_base_delay_seconds 不能为负数")
        if self.worker_retry_max_delay_seconds < self.worker_retry_base_delay_seconds:
            raise ValueError("worker_retry_max_delay_seconds 不能小于 worker_retry_base_delay_seconds")
        if self.worker_retry_max_delay_seconds > 3600.0:
            raise ValueError("worker_retry_max_delay_seconds 不能超过 3600 秒")
        return self

    @field_validator("session_cookie_secure", "session_ttl_seconds", mode="before")
    @classmethod
    def _empty_session_setting(cls, value, info: ValidationInfo):
        return cls.model_fields[info.field_name].default if value == "" else value

    def worker_config_fingerprint(self) -> dict:
        # 正向清单。连接地址也可能含认证参数，不参与输出或摘要计算。
        fields = {
            "app_env", "worker_pool_min", "worker_pool_max", "worker_concurrency", "worker_parse_only",
            "worker_lease_seconds", "worker_heartbeat_seconds", "worker_poll_interval_seconds",
            "worker_retry_base_delay_seconds", "worker_retry_max_delay_seconds",
            "pdf_cache_max_bytes", "pdf_cache_ttl_seconds", "header_crop_ratio", "footer_crop_ratio",
            "scan_image_min_area_ratio", "llm_model", "llm_reasoning_effort", "llm_timeout_seconds",
            "llm_max_retries", "llm_global_max_concurrency", "llm_tenant_max_concurrency",
            "llm_input_price_cny_per_1m", "llm_cached_input_price_cny_per_1m", "llm_output_price_cny_per_1m",
            "vlm_enabled", "vlm_model", "vlm_render_dpi", "embedding_model", "embedding_timeout_seconds",
            "stage1_switches_reasoning_effort", "stage3_vlm_reasoning_effort", "stage3_quote_reasoning_effort",
            "stage3_segment_scan_reasoning_effort", "stage3_low_risk_reasoning_effort",
            "stage3_full_bid_prefix_enabled", "stage3_full_bid_max_pages", "stage3_full_bid_max_chars",
            "stage3_batch_review_enabled", "stage3_red_batch_size", "stage3_yellow_batch_size",
            "stage3_low_risk_batch_size", "stage3_long_cluster_max_pages", "stage3_retrieval_top_k",
            "stage3_llm_segment_scan_enabled", "stage3_red_pass_recheck_enabled", "stage3_vector_rrf_weight",
        }
        config = self.model_dump(mode="json", include=fields)
        config["worker_pool_max"] = max(self.worker_pool_max, self.worker_concurrency + 2)
        config["vlm_model"] = (self.vlm_model or "").strip() or self.llm_model
        for name in fields:
            if name.endswith("_reasoning_effort") and config[name] is None:
                config[name] = self.llm_reasoning_effort
        raw = json.dumps(config, sort_keys=True, separators=(",", ":"))
        return {"config": config, "sha256": hashlib.sha256(raw.encode()).hexdigest()[:16]}

    def web_conninfo(self) -> str:
        if not (self.app_web_password and self.app_web_password.strip()):
            raise RuntimeError("缺少配置 APP_WEB_PASSWORD，Web 无法连库")
        return make_conninfo(
            host=self.db_host,
            port=self.db_port,
            dbname=self.db_name,
            user="app_web",
            password=self.app_web_password,
            application_name="bid-precheck-web",
        )

    def worker_conninfo(self) -> str:
        if not (self.app_worker_password and self.app_worker_password.strip()):
            raise RuntimeError("缺少配置 APP_WORKER_PASSWORD，Worker 无法连库")
        return make_conninfo(
            host=self.db_host,
            port=self.db_port,
            dbname=self.db_name,
            user="app_worker",
            password=self.app_worker_password,
            application_name="bid-precheck-worker",
        )

    def s3_endpoint_url(self) -> str:
        return self.s3_endpoint or f"http://{self.s3_host}:{self.s3_port}"
