"""浏览器可见的事件契约，拒绝未经确认的事件类型和自由文本。"""

from typing import Annotated, Literal, override

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    computed_field,
    field_validator,
)

from workbench.agents import Role
from workbench.logger import AgentCallId
from workbench.logger.event_labels import is_model_label
from workbench.logger.llm_log import (
    DESKTOP_FAILURES,
    ITEM_ID_PATTERN,
    PILOT_NATIVE_COUNTERS,
    PILOT_NATIVE_FIELDS,
    PILOT_NATIVE_MESSAGES,
    PILOT_REQUEST_ID,
    PILOT_ROLE_SETTINGS_EVENT,
    PILOT_ROLE_SETTINGS_FIELDS,
    PILOT_ROLE_SETTINGS_MESSAGE,
    PILOT_SETTINGS_EFFORTS,
    PILOT_SETTINGS_ROLES,
    PILOT_STAGE_MESSAGES,
    REQUEST_ID_PATTERN,
    checked_pilot_native_metrics,
    checked_pilot_role_settings,
    is_agent_call_event,
    is_event_label,
)
from workbench.logger.retrieval_metrics import SKIP_EVENTS, SKIP_MESSAGES
from workbench.logger.workflow_progress import WorkflowProgress

_MESSAGES = {
    "knowledge.failed": "开发知识不可用，保留原任务流程",
    "knowledge.unavailable": "向量检索不可用，使用关键词",
    **dict(DESKTOP_FAILURES.values()),
    **PILOT_STAGE_MESSAGES,
    **PILOT_NATIVE_MESSAGES,
    PILOT_ROLE_SETTINGS_EVENT: PILOT_ROLE_SETTINGS_MESSAGE,
    **{event: SKIP_MESSAGES[reason] for event, reason in SKIP_EVENTS.items()},
    "log.unavailable": "开发日志文件不可用",
    "config.failed": "开发配置加载失败",
    "capture.failed": "采集不完整，禁止用作训练依据",
    "request.started": "开发请求开始",
    "request.paused": "等待用户确认",
    "request.resumed": "开发任务继续",
    "request.confirmed": "已确认当前任务",
    "request.supplemented": "已保存补充说明，等待确认",
    "request.cancelled": "已取消后续步骤，保留已有结果",
    "request.workflow": "开发流程进度更新",
    "request.blocked": "开发入口或自动分派未启用，或调用被递归保护拦截",
    "request.repair.blocked": "关联修复的原任务或案例无法再次核实，未启动角色",
    "request.tracking.failed": "请求编号或开发日志无法核对，已停止分派",
    "request.summary.failed": "请求摘要保存失败",
    "request.failed": "开发入口处理失败",
    "request.finished": "开发请求结束",
    "router.created": "意图路由已初始化",
    "router.failed": "意图路由初始化失败",
    "intent.started": "开始识别意图",
    "intent.matched": "已匹配候选角色",
    "intent.clarify": "需求待澄清",
    "intent.unsupported": "未匹配到可用角色",
    "intent.blocked": "请求或角色没有执行权限",
    "intent.unavailable": "角色模型配置不完整",
    "intent.routed": "意图路由完成",
    "agent.created": "Agent 创建成功",
    "agent.failed": "Agent 创建失败",
    "agent.reused": "复用 Agent",
    "agent.started": "已调用 Agent，开始处理",
    "agent.conflict": "角色已绑定其他模型",
    "agent.empty": "角色未返回有效文本",
    "agent.plan.failed": "项目经理建议格式、验证依据或任务依赖无效",
    "agent.plan.blocked": "需求验证受阻，未启动执行角色",
    "agent.review.invalid": "只读审查回执无效，请先核查已有改动",
    "agent.review.manifest": "审查缺少完整变更清单",
    "agent.review.diff": "审查缺少完整差异",
    "agent.review.added": "审查缺少新增文件全文",
    "agent.review.stale": "审查清单或文件已变化",
    "agent.review.unavailable": "审查无法复核变更",
    "agent.review.blocked": "只读审查缺少核对条件",
    "agent.review.failed": "只读审查执行失败，已停止",
    "agent.defects": "确认代码缺陷，已记录对应开发子任务",
    "agent.defects.repeated": "同一开发项再次报告相同问题描述",
    "agent.repair.completed": "本轮修复回执已收齐，待重新验证",
    "agent.repair.limit": "三轮修复后仍有代码缺陷，等待人工介入",
    "model.completed": "模型调用完成",
    "model.failed": "模型调用失败",
    "chain.completed": "链执行完成",
    "chain.failed": "链执行失败",
    "context.summarized": "开发上下文摘要已保存",
    "retrieval.extracted": "检索词提取完成",
    "retrieval.static": "已提供静态定位候选",
    "retrieval.enabled": "本轮已开启 Gemma 代码检索",
    "retrieval.keywords": "Gemma 提取代码检索词",
    "retrieval.locate": "Gemma 选择代码候选",
    "retrieval.filter": "Gemma 筛选长搜索结果",
    "material.read": "Gemma 精简代码补读",
    "material.diff": "Gemma 精简差异上下文",
    "material.test": "Gemma 精简测试目标",
    "material.handoff": "Gemma 精简角色交接",
    "material.reread": "代码精简后同参重读相同原文",
    "material.diff_reread": "差异精简后同参重读相同原文",
    "retrieval.delivered": "CLI 已确认收到精简搜索结果",
    "retrieval.reread": "CLI 已确认同参数完整重查",
    "retrieval.no_match": "预检索未定位，需角色补查",
    "retrieval.code_selected": "本机已选择代码坐标",
    "retrieval.code_empty": "本机未选出坐标，沿用静态检索",
    "retrieval.code_failed": "本机定位不可用，沿用静态检索",
    "retrieval.search_selected": "已筛选长搜索结果",
    "retrieval.search_kept": "未选出足够精简的结果，保留原回执",
    "retrieval.search_failed": "本机筛选不可用，保留原回执",
    "retrieval.search_unavailable": "检索清单不可用，保留原回执",
    "retrieval.batch": "只读工具批次已执行",
    "retrieval.planned": "已执行角色首批变动读取",
    "retrieval.reused": "已核对并复用只读结果",
    "retrieval.static_failed": "静态定位不可用，按原范围核实",
    "retrieval.fallback": "本机提词失败，使用原文检索",
    "retrieval.lexical": "语义检索不可用，保留词项排序",
    "retrieval.hybrid": "精排不可用，保留联合排序",
    "retrieval.rules": "本地索引不可用，保留标题规则",
    "semantic.loaded": "语义模型已加载",
    "semantic.scored": "语义评分完成",
    "rerank.loaded": "精排模型已加载",
    "rerank.scored": "精排评分完成",
    "gemma.requested": "请求调用本机 Gemma",
    "codex.requested": "请求调用 Codex CLI",
    "codex.started": "Codex 会话已启动",
    "codex.warning": "Codex 报告非致命错误",
    "codex.error": "Codex 报告错误",
    "codex.timeout": "Codex CLI 调用超时",
    "codex.failed": "Codex CLI 异常退出",
    "stream.warning": "事件流读取或解析异常",
    "stream.failed": "执行通道中断",
    "turn.started": "模型开始处理",
    "turn.completed": "模型本轮结束",
    "turn.failed": "模型本轮失败",
    "tool.started": "工具调用开始",
    "tool.completed": "工具调用完成",
    "tool.failed": "工具调用失败",
    "tool.unconfirmed": "工具调用结束，结果未确认",
    "execution.report": "角色执行回执",
    "execution.recovery": "开发角色继续处理已核实的问题",
    "execution.silent": "执行暂无新事件，继续观察",
    "execution.invalid": "角色执行回执无效",
}

type Counter = Annotated[int, Field(ge=0, le=2**53 - 1)]


class MonitorEvent(BaseModel):
    """仅列出可展示的字段。丢弃原文、异常、路径和调用栈。"""

    model_config = ConfigDict(
        extra="ignore", strict=True, frozen=True, allow_inf_nan=False, hide_input_in_errors=True
    )
    timestamp: AwareDatetime
    request_id: str = Field(pattern=f"^{REQUEST_ID_PATTERN.pattern}$")
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    event: str
    model: str | None = None
    model_source: Literal["requested", "configured"] | None = None
    progress: WorkflowProgress[Role] | None = Field(default=None, exclude=True)
    entry: str | None = None
    build_id: str | None = None
    request_summary: str | None = None
    role: Role | None = None
    agent_call_id: AgentCallId | None = Field(default=None, exclude_if=lambda value: value is None)
    stage: str | None = None
    intent: str | None = None
    status: str | None = None
    authorized: bool | None = None
    sandbox: str | None = None
    tool: str | None = None
    tool_name: str | None = None
    tool_action: str | None = None
    failure_reason: str | None = None
    plan_issue: str | None = Field(default=None, exclude=True)
    receipt_issue: str | None = Field(default=None, exclude=True)
    item_id: str | None = Field(default=None, pattern=f"^{ITEM_ID_PATTERN.pattern}$")
    elapsed_ms: float | None = Field(default=None, ge=0, le=2**53 - 1)
    exit_code: int | None = Field(default=None, ge=-(2**31), lt=2**31)
    role_count: Counter | None = None
    file_count: Counter | None = None
    input_tokens: Counter | None = None
    cached_input_tokens: Counter | None = None
    cache_write_input_tokens: Counter | None = None
    output_tokens: Counter | None = None
    reasoning_output_tokens: Counter | None = None
    first_input_tokens: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    first_cached_input_tokens: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    responses: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    gemma_tokens: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    before_tokens: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    after_tokens: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    tool_count: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    failed_tool_count: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    native_complete: bool | None = Field(default=None, exclude_if=lambda v: v is None)
    native_round: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    native_revision: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    native_attempt: Counter | None = Field(default=None, exclude_if=lambda v: v is None)
    settings_role: str | None = Field(default=None, exclude_if=lambda v: v is None)
    settings_revision: int | None = Field(default=None, exclude_if=lambda v: v is None)
    settings_effort: str | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator("settings_role", "settings_revision", "settings_effort", mode="before")
    @classmethod
    def limit_settings_evidence(cls, value: object, info: ValidationInfo) -> object:
        return value if info.data.get("event") == PILOT_ROLE_SETTINGS_EVENT else None

    @field_validator(
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "elapsed_ms",
        "tool_count",
        "failed_tool_count",
        "native_complete",
        "native_round",
        "native_revision",
        "native_attempt",
        mode="before",
    )
    @classmethod
    def limit_native_metrics(cls, value: object, info: ValidationInfo) -> object:
        name = info.field_name
        if info.data.get("event") in PILOT_NATIVE_MESSAGES:
            if name == "native_complete":
                return value is True
            if name in ("native_round", "native_revision", "native_attempt"):
                return value
            if name in PILOT_NATIVE_COUNTERS and type(value) is int and 0 <= value < 2**53:
                return value
            return None
        if name in (
            "tool_count",
            "failed_tool_count",
            "native_complete",
            "native_round",
            "native_revision",
            "native_attempt",
        ):
            return None
        return value

    @field_validator("agent_call_id")
    @classmethod
    def validate_agent_call(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and (
            info.data.get("role") is None
            or info.data.get("request_id") == "-"
            or not is_agent_call_event(info.data.get("event", ""))
        ):
            raise ValueError("角色调用编号与请求、角色或事件不符")
        return value

    @field_validator("model", "model_source", mode="before")
    @classmethod
    def filter_model_label(cls, value: object, info: ValidationInfo) -> str | None:
        if type(value) is not str:
            return None
        if info.field_name == "model_source" and value not in ("requested", "configured"):
            return None
        return value

    @override
    def model_post_init(self, context: object) -> None:
        if self.event == PILOT_ROLE_SETTINGS_EVENT:
            fields = {name: getattr(self, name) for name in PILOT_ROLE_SETTINGS_FIELDS}
            checked_pilot_role_settings(fields)
            fixed = {"event", "request_id", "timestamp", "level"} | PILOT_ROLE_SETTINGS_FIELDS
            for name in type(self).model_fields.keys() - fixed:
                object.__setattr__(self, name, None)
            return
        if self.event in PILOT_NATIVE_MESSAGES:
            fields = {
                name: getattr(self, name) for name in PILOT_NATIVE_FIELDS & self.model_fields_set
            }
            # 既有耗时字段在 API 上为浮点数，原生入口只接受整数毫秒。
            if self.elapsed_ms is not None:
                fields["elapsed_ms"] = int(self.elapsed_ms)
            checked = checked_pilot_native_metrics(fields, event=self.event)
            fixed = {"event", "request_id", "timestamp", "level"}
            for name in type(self).model_fields.keys() - fixed:
                object.__setattr__(self, name, checked.get(name))
            return
        # 旧日志可能含同名的自由文本。仅在构造时清除不可信字段对，保留可靠事件和指标。
        if (self.model is not None or self.model_source is not None) and not is_model_label(
            self.event, self.model, self.model_source
        ):
            object.__setattr__(self, "model", None)
            object.__setattr__(self, "model_source", None)
        first, first_cached, responses = (
            self.first_input_tokens,
            self.first_cached_input_tokens,
            self.responses,
        )
        if first is None and first_cached is None and responses is None:
            return
        inputs, cached = self.input_tokens, self.cached_input_tokens
        if (
            self.event != "turn.completed"
            or inputs is None
            or cached is None
            or self.output_tokens is None
            or first is None
            or first_cached is None
            or responses is None
            or not 1 <= responses <= inputs + self.output_tokens
            or not 0 <= first_cached <= first <= inputs
            or not 0 <= cached - first_cached <= inputs - first
            or (responses == 1 and (first != inputs or first_cached != cached))
        ):
            # 明细缺失或矛盾时只清除新增字段，原有轮次计量仍可读。
            object.__setattr__(self, "first_input_tokens", None)
            object.__setattr__(self, "first_cached_input_tokens", None)
            object.__setattr__(self, "responses", None)

    @field_validator("first_input_tokens", "first_cached_input_tokens", "responses", mode="before")
    @classmethod
    def filter_response_usage(cls, value: object) -> int | None:
        return value if type(value) is int and 0 <= value < 2**53 else None

    @field_validator("event")
    @classmethod
    def validate_event(cls, value: str, info: ValidationInfo) -> str:
        if value not in _MESSAGES:
            raise ValueError("事件类型不在白名单中")
        if (
            value in PILOT_STAGE_MESSAGES
            or value in PILOT_NATIVE_MESSAGES
            or value == PILOT_ROLE_SETTINGS_EVENT
        ) and not PILOT_REQUEST_ID.fullmatch(info.data.get("request_id", "")):
            raise ValueError("总控阶段事件需使用本轮规划编号")
        return value

    @field_validator("progress")
    @classmethod
    def validate_progress(
        cls, value: WorkflowProgress[Role] | None, info: ValidationInfo
    ) -> WorkflowProgress[Role] | None:
        if value is not None and (
            info.data.get("event") != "request.workflow" or info.data.get("request_id") == "-"
        ):
            raise ValueError("流程统计必须属于本次请求的进度事件")
        return value

    @field_validator(
        "entry",
        "build_id",
        "request_summary",
        "stage",
        "intent",
        "status",
        "sandbox",
        "tool",
        "tool_name",
        "tool_action",
        "failure_reason",
        "plan_issue",
        "receipt_issue",
    )
    @classmethod
    def validate_label(cls, value: str | None, info: ValidationInfo) -> str | None:
        event = info.data.get("event", "")
        if value is None or is_event_label(
            event,
            info.field_name or "",
            value,
            info.data.get("tool"),
            info.data.get("tool_name"),
            info.data.get("status"),
        ):
            return value
        raise ValueError("开发事件标签不在白名单中")

    @computed_field
    def message(self) -> str:
        if self.event == PILOT_ROLE_SETTINGS_EVENT and self.settings_role is not None:
            role = PILOT_SETTINGS_ROLES[self.settings_role]
            effort = PILOT_SETTINGS_EFFORTS.get(self.settings_effort or "", "未核实")
            return f"{role} · 配置版本 {self.settings_revision} · 推理强度 {effort}"
        message = _MESSAGES[self.event]
        label = self.request_summary or self.tool_action or self.tool_name
        return " · ".join(
            part
            for part in (message, label, self.failure_reason, self.plan_issue, self.receipt_issue)
            if part
        )


class WorkflowView(WorkflowProgress[Role]):
    """编号只取自已校验的外层事件，流程字段不接收模型或浏览器提供的编号。"""

    request_id: str


class EventBatch(BaseModel):
    """快照和增量共用的传输结构。"""

    model_config = ConfigDict(frozen=True)
    events: tuple[MonitorEvent, ...] = ()
    skipped: int = 0
    truncated: bool = False
    source: Literal["ready", "empty", "unavailable"] = "empty"

    @computed_field  # type: ignore[prop-decorator]  # mypy 暂不支持 property 叠加装饰器
    @property
    def workflows(self) -> tuple[WorkflowView, ...] | None:
        latest: dict[str, WorkflowProgress[Role]] = {}
        for event in self.events:
            if (progress := event.progress) is not None:
                latest[event.request_id] = progress
        return (
            tuple(
                WorkflowView(
                    request_id=request_id,
                    stages=progress.stages,
                    document=progress.document,
                    tasks=progress.tasks,
                )
                for request_id, progress in latest.items()
            )
            or None
        )
