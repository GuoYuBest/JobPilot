"""开发监控的 HTTP 入口，所有数据来源均由宿主在启动时指定。"""

import asyncio
import logging
import re
import sqlite3
import tomllib
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from time import perf_counter

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import RequestResponseEndpoint

from backend.config import get_development_settings
from workbench.agents import ROLE_REGISTRY
from workbench.agents.pilot_tester import pilot_tester_description
from workbench.evaluation.evaluation_store import EvaluationReport, evaluate_history
from workbench.evaluation.question_bank import QuestionBank, read_question_bank
from workbench.logger.llm_log import get_llm_log_directory
from workbench.workflow.task_store import TASK_ID_PATTERN

from .agent_settings_api import AGENT_SETTINGS_PATH, create_agent_settings_router
from .assist_api import ASSIST_PATH, create_assist_router
from .candidate_api import CANDIDATE_ROUTES, create_candidate_router
from .case_api import CASE_ROUTES, create_case_router
from .daily_api import (
    DAILY_ACTIVITY_TYPE,
    DAILY_PATH,
    DailyActivityReport,
    DailyReport,
    project_daily_activity,
    read_daily,
)
from .daily_detail import DailyDetail, read_daily_detail
from .dataset_api import DATASET_ROUTES, create_dataset_router
from .event_feed import EventFeed
from .gemma_api import GEMMA_PATH, GemmaDashboard, read_gemma_dashboard
from .knowledge_api import KNOWLEDGE_ROUTES, create_knowledge_router
from .model_settings_api import MODEL_SETTINGS_PATH, create_model_settings_router
from .monitor_events import EventBatch
from .pilot_status import PilotStatus, read_pilot_status
from .quiz_api import QUIZ_ROUTES, create_quiz_router
from .rag_comparison import COMPARISON_PATH, RagComparison, read_rag_comparison
from .rag_effects import Effects, read_effects
from .swe_api import (
    SWE_HISTORY_PATH,
    SWE_PATH,
    SweHistory,
    SweSnapshot,
    attach_assistance,
    read_swe,
    read_swe_history,
)
from .task_api import TASK_PATH, create_task_router

_HOST = re.compile(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", re.IGNORECASE)
_STATIC_PATH = re.compile(r"/(?:index\.html|mark\.svg|assets/[\w.-]+\.(?:js|css|svg|woff2?))?")
_POLL_SECONDS = 1.0
_logger = logging.getLogger("uvicorn.monitor")
_DAILY_DETAIL_ROUTE = DAILY_PATH + "/{request_id}"
_DAILY_DETAIL_PATH = re.compile(rf"{DAILY_PATH}/{TASK_ID_PATTERN}")
_ROLES_PATH = "/api/roles"
_PILOT_STATUS_PATH = "/api/pilot/status"
_CODEX_CONFIG = Path(__file__).resolve().parents[3] / ".codex" / "config.toml"
_JSON_ROUTES = (
    COMPARISON_PATH,
    DAILY_PATH,
    _ROLES_PATH,
    _PILOT_STATUS_PATH,
    AGENT_SETTINGS_PATH,
    "/api/rag/effects",
    *KNOWLEDGE_ROUTES,
    *CANDIDATE_ROUTES,
    *CASE_ROUTES,
    *DATASET_ROUTES,
    *QUIZ_ROUTES,
    ASSIST_PATH,
    GEMMA_PATH,
    MODEL_SETTINGS_PATH,
    SWE_PATH,
    SWE_HISTORY_PATH,
)


class _PublicRole(BaseModel):
    id: str
    name: str
    description: str
    can_execute: bool


def _read_native_roles() -> list[_PublicRole]:
    """角色目录只投影原生注册的公开描述。"""
    try:
        with _CODEX_CONFIG.open("rb") as handle:
            registrations = tomllib.load(handle)["agents"]
        roles = []
        for role_id, name, can_execute in (
            ("pilot_manager", "项目经理", False),
            ("pilot_developer", "开发 Agent", True),
            ("pilot_tester", "测试 Agent", True),
            ("pilot_reviewer", "只读审查 Agent", False),
        ):
            description = (
                pilot_tester_description()
                if role_id == "pilot_tester"
                else registrations[role_id]["description"]
            )
            if not isinstance(description, str) or not description.strip():
                raise ValueError("原生角色缺少描述")
            roles.append(
                _PublicRole(id=role_id, name=name, description=description, can_execute=can_execute)
            )
    except (OSError, KeyError, ValueError, TypeError):
        raise HTTPException(503, "无法读取原生角色注册") from None
    return roles


async def _check_access(request: Request, call_next: RequestResponseEndpoint) -> Response:
    started = perf_counter()
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site", "none")
    path = request.scope["path"]
    route = path.rstrip("/")
    is_daily_detail = _DAILY_DETAIL_PATH.fullmatch(path) is not None
    is_json_api = path in _JSON_ROUTES or is_daily_detail
    if not is_json_api and route not in (
        "/api/events",
        "/api/stream",
        "/api/evaluation",
        "/api/question-bank",
    ):
        route = "static"
    is_task = TASK_PATH.fullmatch(path) is not None
    accepts_json = is_task or is_json_api
    if is_task:
        route = "/api/tasks/decisions" if path.endswith("/decisions") else "/api/tasks"
    elif is_daily_detail:
        route = _DAILY_DETAIL_ROUTE
    # 允许从聊天链接打开首页，跨站请求不能直接读取日志或静态资源。
    is_navigation = (
        path in ("/", "/index.html")
        and request.method == "GET"
        and request.headers.get("sec-fetch-mode") == "navigate"
        and request.headers.get("sec-fetch-dest") == "document"
    )
    if (
        not _HOST.fullmatch(host)
        or len(request.headers.getlist("host")) != 1
        or len(request.headers.getlist("origin")) > 1
        or (origin is not None and origin.lower() != f"{request.scope['scheme']}://{host.lower()}")
        or (fetch_site not in ("none", "same-origin") and not is_navigation)
        or (
            (accepts_json or route in ("/api/evaluation", "/api/question-bank"))
            and request.headers.getlist("sec-fetch-site") != ["same-origin"]
        )
        or (accepts_json and request.method == "POST" and origin is None)
    ):
        response: Response = (
            JSONResponse({"detail": "仅支持本机同源访问"}, status_code=403)
            if accepts_json
            else PlainTextResponse("仅支持本机同源访问", status_code=403)
        )
    elif route != "static" and request.scope["query_string"]:
        response = (
            JSONResponse({"detail": "接口不接收查询参数"}, status_code=400)
            if accepts_json
            else PlainTextResponse("接口不接收查询参数", status_code=400)
        )
    elif (
        accepts_json
        and request.method == "POST"
        and (
            len(request.headers.getlist("content-type")) != 1
            or request.headers["content-type"].split(";", 1)[0].strip().lower()
            != "application/json"
        )
    ):
        detail = "仅接收 JSON 决策" if is_task else "仅接收 JSON 请求。"
        response = JSONResponse({"detail": detail}, status_code=415)
    elif route == "static" and not _STATIC_PATH.fullmatch(path):
        # 即使日志误写到前端构建目录，也不经静态文件服务暴露原文。
        response = PlainTextResponse("资源不存在", status_code=404)
    else:
        response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'; object-src 'none'"
    _logger.info(
        "监控接口 | route=%s | status=%d | headers_ms=%.2f",
        route,
        response.status_code,
        (perf_counter() - started) * 1000,
    )
    return response


def create_app(
    log_directory: Path | None = None,
    static_directory: Path | None = None,
    *,
    should_stop: Callable[[], bool] | None = None,
) -> FastAPI:
    """共享只读事件窗口和历史任务。"""
    use_workspace = log_directory is None
    if log_directory is None:
        log_directory = get_llm_log_directory(get_development_settings().logging)
    static = static_directory or Path(__file__).resolve().parents[1] / "frontend" / "dist"
    directory = log_directory.absolute()
    feed = EventFeed(directory)
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.middleware("http")(_check_access)
    app.include_router(create_task_router(feed if use_workspace else None))
    app.include_router(create_agent_settings_router(enabled=use_workspace))
    app.include_router(create_knowledge_router(enabled=use_workspace))
    app.include_router(create_candidate_router(enabled=use_workspace))
    app.include_router(create_assist_router())
    app.include_router(create_model_settings_router())
    app.include_router(create_quiz_router(directory))

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, error: RequestValidationError) -> Response:
        # FastAPI 默认的校验错误含 input，不能回显补充说明或未授权参数。
        return JSONResponse({"detail": "请核对操作、版本和必填字段"}, status_code=422)

    @app.get(_ROLES_PATH)
    def get_roles() -> list[_PublicRole]:
        roles = [
            _PublicRole(
                id=role.value,
                name=definition.name,
                description=definition.description,
                can_execute=definition.can_execute,
            )
            for role, definition in ROLE_REGISTRY.items()
        ]
        roles.extend(_read_native_roles())
        return roles

    @app.get(_PILOT_STATUS_PATH)
    def get_pilot_status() -> list[PilotStatus]:
        if not use_workspace:
            raise HTTPException(503, "独立日志服务不访问 Pilot 任务。")
        try:
            return read_pilot_status()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            _logger.error("Pilot 状态不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法读取 Pilot 状态，请检查本机任务库。") from None

    @app.get("/api/events", response_model_exclude_none=True)
    def get_events() -> EventBatch:
        update = feed.read()
        assert update is not None
        return update[2]

    @app.get(DAILY_PATH)
    def get_daily(request: Request, response: Response) -> DailyReport | DailyActivityReport:
        if not use_workspace:
            raise HTTPException(503, "独立日志服务不访问日常开发任务。")
        try:
            report = read_daily(directory)
            response.headers["Vary"] = "Accept"
            return (
                project_daily_activity(report)
                if request.headers.get("accept") == DAILY_ACTIVITY_TYPE
                else report
            )
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            _logger.error("日常开发统计不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法读取日常开发记录，请检查本机任务库。") from None

    @app.get(_DAILY_DETAIL_ROUTE)
    def get_daily_detail(request_id: str) -> DailyDetail:
        if not use_workspace:
            raise HTTPException(503, "独立日志服务不访问日常开发任务。")
        try:
            detail = read_daily_detail(directory, request_id)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            _logger.error("日常开发详情不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法读取日常开发详情，请检查本机任务库。") from None
        if detail is None:
            raise HTTPException(404, "没有该日常开发任务。")
        return detail

    @app.get("/api/rag/effects")
    def get_rag_effects() -> Effects:
        if not use_workspace:
            raise HTTPException(503, "独立日志服务不访问开发知识回执。")
        try:
            return read_effects(directory)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            _logger.error("开发检索统计不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法读取开发检索统计，请检查本机回执。") from None

    @app.get("/api/evaluation")
    def get_evaluation() -> EvaluationReport:
        try:
            return evaluate_history(directory, include_tasks=use_workspace)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            _logger.error("本地评测不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法核实评测数据，请检查本地日志与评测库。") from None

    # 注入独立日志的测试服务不能读到真实工作区的评测结果。
    reports = (
        (Path(__file__).resolve().parents[3] if use_workspace else directory) / "output" / "tests"
    )
    app.include_router(
        create_case_router(directory=directory if use_workspace else None, reports=reports)
    )
    app.include_router(
        create_dataset_router(directory=directory if use_workspace else None, reports=reports)
    )

    @app.get(COMPARISON_PATH)
    def get_rag_comparison() -> RagComparison:
        if not use_workspace:
            raise HTTPException(503, "独立日志服务不访问定位回放。")
        try:
            return read_rag_comparison(reports)
        except (OSError, RuntimeError, ValueError) as error:
            _logger.error("定位回放不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法读取定位回放，请检查本机报告目录。") from None

    @app.get(SWE_PATH)
    def get_swe() -> SweSnapshot:
        snapshot = read_swe(directory)
        if snapshot.report:
            attach_assistance([snapshot.report], reports)
        return snapshot

    @app.get(SWE_HISTORY_PATH)
    def get_swe_history() -> SweHistory:
        history = read_swe_history(directory)
        attach_assistance(history.reports, reports)
        return history

    @app.get(GEMMA_PATH)
    def get_gemma() -> GemmaDashboard:
        try:
            return read_gemma_dashboard(directory, reports)
        except (OSError, ValueError, RuntimeError) as error:
            _logger.error("Gemma 评测不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法读取 Gemma 评测，请检查本机配置与日志。") from None

    @app.get("/api/question-bank")
    def get_question_bank() -> QuestionBank:
        try:
            return read_question_bank(directory)
        except FileNotFoundError:
            raise HTTPException(404, "尚未导入本地题库。") from None
        except (OSError, ValueError, RuntimeError) as error:
            _logger.error("本地题库不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法核实本地题库，请重新导入。") from None

    @app.get("/api/stream", response_class=EventSourceResponse)
    async def stream_events() -> AsyncIterator[ServerSentEvent]:
        revision: int | None = None
        while should_stop is None or not should_stop():
            update = await run_in_threadpool(feed.read, revision)
            if update is not None:
                revision, kind, batch = update
                yield ServerSentEvent(event=kind, raw_data=batch.model_dump_json(exclude_none=True))
            await asyncio.sleep(_POLL_SECONDS)

    if (static / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static, html=True))
    else:

        @app.get("/", response_class=PlainTextResponse)
        def show_build_hint() -> str:
            return (
                "尚未构建监控页面，请在 workbench/monitor/frontend 运行 npm ci 和 npm run build。"
            )

    return app
