"""应用入口。启动：uvicorn --factory bid_precheck.app:create_app（开发期用 scripts/run_dev.sh）。"""

import logging
from contextlib import asynccontextmanager, closing
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings
from .db import Database
from .routes import addendum, auth, dev, documents, project_admin, projects, review_findings, review_runs, stage1
from .storage import ObjectStorage
from .tracing import log_sanitized_error, setup_trace_logging, span

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


class UnsafeConfigError(RuntimeError):
    """配置不安全，拒绝启动。"""


def check_startup_safety(settings: Settings) -> None:
    if settings.app_env == "prod" and not settings.session_cookie_secure:
        logger.warning("生产配置未启用 SESSION_COOKIE_SECURE，会话 Cookie 可经明文 HTTP 发送。"
                       "对外部署请启用 HTTPS 并设置 SESSION_COOKIE_SECURE=true。")
    if settings.dev_identity_switch and settings.app_env != "dev":
        raise UnsafeConfigError(
            "拒绝启动：开发期切换身份（DEV_IDENTITY_SWITCH）只能在 APP_ENV=dev 下打开。"
            "正式环境打开它等于任何人都能冒充任何企业的任何用户。"
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    check_startup_safety(settings)
    setup_trace_logging()

    db = Database(settings.web_conninfo(), settings.db_pool_min, settings.db_pool_max)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        with closing(app.state.storage), closing(db):
            db.open()
            yield

    app = FastAPI(title="招标合规预审工作台", lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.storage = ObjectStorage(settings)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        for error in exc.errors():
            if error["loc"] == ("body", "bid_deadline"):
                return JSONResponse({"detail": "截标时间请带上时区，例如 2027-01-15T09:30:00+08:00"}, status_code=422)
            if error["loc"] == ("body", "addendum_seq"):
                return JSONResponse({"detail": "招标变更序号请填 1 到 2147483647 之间的整数"}, status_code=422)
        module = getattr(request.scope.get("endpoint"), "__module__", None)
        if module in (auth.__name__, stage1.__name__, addendum.__name__, review_findings.__name__, project_admin.__name__):
            messages = {
                "email": "请填写有效的邮箱地址",
                "password": "请填写密码",
                "old_password": "请填写原密码",
                "new_password": "请填写新密码",
                "display_name": "请填写姓名",
                "department": "请核对部门名称",
                "status": "请选择有效的账号状态",
                "is_tenant_admin": "请选择是否为企业管理员",
                "format": "请选择 Markdown 或 Word 格式",
                "expected_version": "请刷新问题后再处理" if module == review_findings.__name__ else "请刷新要点后再修改",
                "disposition": "请选择有效的处理方式",
                "disposition_reason": "请填写处理理由",
                "override_evidence_refs": review_findings.INVALID_PAGE,
                "finding_ids": "请重新选择要沿用处理结果的问题",
                "role": "请选择技术、商务或负责人",
                "user_id": "请选择企业成员",
                "confirm_project_name": "请输入当前项目名称",
                "expected_lock_version": "请刷新要点表后再锁定",
                "source_refs_json": "请核对招标原文出处和页码",
                "summary": "请填写要点摘要",
                "category": "请选择要点分类",
                "severity": "请选择要点级别",
            }
            detail = next((messages[k] for err in exc.errors() for k in err["loc"] if k in messages),
                          "请核对所填内容后再试")
            return JSONResponse({"detail": detail}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def trace_requests(request: Request, call_next):
        # 只记方法和路径，不记查询参数（以后可能带搜索词等用户输入）
        try:
            with span("http.request", method=request.method, path=request.url.path) as s:
                s.set(status_code=500)  # 未拿到响应就抛异常时保留 500
                response = await call_next(request)
                s.set(status_code=response.status_code)
        except Exception as exc:
            # 在 span 外接住异常，保证 span 先记录 error 和原异常类名。
            log_sanitized_error(logger, "请求失败", s.trace_id, exc)
            response = JSONResponse({"detail": "系统出错，请稍后重试"}, status_code=500)
        response.headers["X-Trace-Id"] = s.trace_id
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index_page():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": db.ping(), "env": settings.app_env}

    app.include_router(auth.router)
    app.include_router(projects.router)
    app.include_router(documents.router)
    app.include_router(review_runs.router)
    app.include_router(review_findings.router)
    app.include_router(project_admin.router)
    app.include_router(stage1.router)
    app.include_router(addendum.router)
    if settings.dev_identity_switch:
        app.include_router(dev.router)
    return app
