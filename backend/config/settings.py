"""读取并校验后端配置，不初始化数据库、爬虫或模型。"""

import logging
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, Self, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    StrictBool,
    ValidationInfo,
    field_validator,
    model_validator,
)

_DEFAULT_FILE = Path(__file__).with_name("settings.json")


def _resolve_local_path(value: object, info: ValidationInfo) -> str:
    if not isinstance(value, str | Path) or not str(value).strip() or "\x00" in str(value):
        raise ValueError("请填写有效路径，未配置时使用 null")
    path = Path(str(value).strip()).expanduser()
    base = info.context if isinstance(info.context, Path) else _DEFAULT_FILE.parent
    return os.path.abspath(base / path)


def _validate_url_without_credentials(url: HttpUrl) -> HttpUrl:
    if url.username is not None or url.password is not None:
        raise ValueError("URL 中不能包含账号或密码")
    return url


def _validate_source_url(url: HttpUrl) -> HttpUrl:
    if url.query is not None or url.fragment is not None:
        raise ValueError("请使用不含查询参数和片段的公开来源链接")
    return url


def validate_collection_name(name: str) -> str:
    """配置文件和直接构造的数据库实例共用集合名规则。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("集合名只允许英文字母、数字、下划线和连字符")
    return name


type LocalPath = Annotated[Path, BeforeValidator(_resolve_local_path)]
type WebUrl = Annotated[HttpUrl, AfterValidator(_validate_url_without_credentials)]
type SourceUrl = Annotated[WebUrl, AfterValidator(_validate_source_url)]
type Count = Annotated[int, Field(strict=True, gt=0)]
type TimeoutSeconds = Annotated[Count, Field(le=86_400)]
type CodexModel = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")]
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]
REASONING_EFFORTS: tuple[str, ...] = get_args(ReasoningEffort)
AssistTask = Literal["intent", "requirements", "summary", "logs", "retrieval", "examples"]
AgentProvider = Literal["codex", "gemma"]
type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class _Section(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
        str_min_length=1,
        hide_input_in_errors=True,
    )


class LoggingSettings(_Section):
    environment: Literal["development", "production"] = "development"
    level: LogLevel | None = None
    directory: LocalPath | None = None
    retention_days: Count = 30

    @property
    def effective_level(self) -> str:
        return self.level or ("DEBUG" if self.environment == "development" else "INFO")


class QdrantSettings(_Section):
    path: LocalPath | None = None
    url: WebUrl | None = None
    collection: Annotated[str, AfterValidator(validate_collection_name)] | None = None
    is_multivector: StrictBool = False

    @model_validator(mode="after")
    def check_location(self) -> Self:
        if self.path is not None and self.url is not None:
            raise ValueError("qdrant.path 和 qdrant.url 只能填写一项")
        return self


class JobsSettings(_Section):
    path: LocalPath | None = None


class CrawlerSettings(_Section):
    sites: tuple[WebUrl, ...] = ()


class RetrievalSettings(_Section):
    top_k: Count | None = None


class ModelSettings(_Section):
    model: str | None = None
    path: LocalPath | None = None
    base_url: WebUrl | None = None


class EmbeddingSettings(ModelSettings):
    device: Literal["cuda", "cpu"] = "cuda"
    dimension: Count | None = None
    chunk_size: Count = 384
    chunk_overlap: Annotated[int, Field(strict=True, ge=0)] = 48

    @model_validator(mode="after")
    def check_chunk_overlap(self) -> Self:
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("embedding.chunk_overlap 必须小于 embedding.chunk_size")
        return self


def _local_model(name: str) -> str:
    if (
        len(name) > 160
        or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*(?::[\w.-]+)?", name, re.ASCII)
        or "cloud" in re.split(r"[./:_-]", name.lower())
    ):
        raise ValueError("请配置本机已安装的 Ollama 模型标识")
    return name


class LlmSettings(ModelSettings):
    temperature: Annotated[float, Field(strict=True, ge=0, le=2, allow_inf_nan=False)] = 0.2
    num_ctx: Count = 8192
    timeout_seconds: TimeoutSeconds = 120

    def require_ollama_url(self) -> str:
        """清单查询与推理共用本机部署边界。"""
        url = self.base_url
        if (
            url is None
            or url.scheme != "http"
            or url.host not in {"127.0.0.1", "localhost", "[::1]"}
            or url.path != "/"
            or url.query is not None
            or url.fragment is not None
            or url.port == 0
        ):
            raise ValueError("llm.base_url 需要本机 Ollama 的 HTTP 根地址")
        if self.path is not None:
            raise ValueError("Ollama 不使用 llm.path，请留空")
        return str(url)

    def require_ollama(self) -> str:
        """仅校验本机部署边界，模型是否就绪由实际调用确认。"""
        self.require_ollama_url()
        return _local_model(self.model or "")

    def require_gemma(self) -> str:
        name = self.require_ollama()
        if "cloud" in name.casefold() or not re.fullmatch(
            r"gemma\d*(?:\.\d+)?(?::[\w.-]+)?", name, re.ASCII | re.I
        ):
            raise ValueError("请配置本机 Gemma")
        return name


type LocalModel = Annotated[str, AfterValidator(_local_model)]


class AssistanceSettings(_Section):
    """按任务覆盖辅助模型。未设置辅助默认值时跟随 llm.model。"""

    default_model: LocalModel | None = None
    intent: LocalModel | None = None
    requirements: LocalModel | None = None
    summary: LocalModel | None = None
    logs: LocalModel | None = None
    retrieval: LocalModel | None = None
    examples: LocalModel | None = None


class LocalModels(_Section):
    """仅包括本机模型和辅助任务，独立于业务启动和开发角色。"""

    model_config = ConfigDict(extra="ignore")
    llm: LlmSettings = Field(default_factory=LlmSettings)
    assistance: AssistanceSettings = Field(default_factory=AssistanceSettings)

    def for_task(self, task: AssistTask) -> LlmSettings:
        if task not in get_args(AssistTask):
            raise ValueError("未知辅助任务")
        model = getattr(self.assistance, task) or self.assistance.default_model
        llm = self.llm.model_copy(update={"model": model}) if model else self.llm
        llm.require_ollama()
        return llm


class DevelopmentLogSettings(_Section):
    """开发模型日志独立指定目录、级别和每日轮转的归档份数。"""

    directory: LocalPath | None = None
    level: LogLevel = "INFO"
    backup_count: Count = 14


class DevelopmentContextSettings(_Section):
    """开发模型单次调用的完整输入预算及摘要上限。"""

    enabled: StrictBool = False
    summary_provider: Literal["codex", "local"] = "codex"
    budget_tokens: Count = 32_000
    target_tokens: Count = 20_000
    summary_max_tokens: Count = 3_000

    @model_validator(mode="after")
    def check_token_limits(self) -> Self:
        if not self.summary_max_tokens < self.target_tokens < self.budget_tokens:
            raise ValueError("必须满足 summary_max_tokens < target_tokens < budget_tokens")
        return self

    def should_summarize(self, estimated_input_tokens: int) -> bool:
        """仅在开启压缩且完整输入估算值严格超过预算时触发。"""
        return self.enabled and estimated_input_tokens > self.budget_tokens


class ReasoningSettings(_Section):
    """可信宿主指定的规划档位、上限和可选模型。"""

    planning: ReasoningEffort | None = "medium"
    maximum: ReasoningEffort = "high"
    low: CodexModel | None = None
    medium: CodexModel | None = None
    high: CodexModel | None = None
    xhigh: CodexModel | None = None


class GemmaStages(_Section):
    """工作台 A–I 的独立选择。显式配置必须提供全部九项。"""

    a: StrictBool
    b: StrictBool
    c: StrictBool
    d: StrictBool
    e: StrictBool
    f: StrictBool
    g: StrictBool
    h: StrictBool
    i: StrictBool

    @classmethod
    def all_enabled(cls) -> Self:
        return cls.model_validate(dict.fromkeys(cls.model_fields, True))

    @classmethod
    def all_disabled(cls) -> Self:
        return cls.model_validate(dict.fromkeys(cls.model_fields, False))

    @property
    def has_retrieval(self) -> bool:
        return any((self.a, self.b, self.c, self.d, self.e, self.f))


class CaptureSettings(_Section):
    """仅控制开发样本的本地采集与保留，不改变辅助任务开关。"""

    enabled: StrictBool = False
    stages: GemmaStages = Field(default_factory=GemmaStages.all_disabled)
    retention_days: Annotated[Count, Field(le=365)] = 30


class DevelopmentSettings(_Section):
    """开发工具专用配置。空模型标识由本机 Codex 决定。"""

    enabled: StrictBool = False
    auto_route: StrictBool = False
    agent_provider: AgentProvider = "codex"
    gemma_num_ctx: Annotated[Count, Field(ge=4096, le=131072)] = 32768
    project_retrieval: Literal["rules", "static", "gemma_code", "gemma", "hybrid", "rerank"] = (
        "rules"
    )
    gemma_stages: GemmaStages = Field(default_factory=GemmaStages.all_enabled)
    capture: CaptureSettings = Field(default_factory=CaptureSettings)
    standard_tools: StrictBool = False
    codex_executable: str = "codex"
    intent_model: CodexModel | None = None
    role_model: CodexModel | None = None
    reasoning: ReasoningSettings = Field(default_factory=ReasoningSettings)
    judge_model: CodexModel | None = Field(default=None, max_length=160)
    timeout_seconds: TimeoutSeconds = 300
    execution_silence_warning_seconds: TimeoutSeconds = 300
    allow_writes: StrictBool = False
    logging: DevelopmentLogSettings = Field(default_factory=DevelopmentLogSettings)
    context: DevelopmentContextSettings = Field(default_factory=DevelopmentContextSettings)

    def resolve_role(
        self, effort: str | None = None, *, planning: bool = False
    ) -> tuple[str | None, str | None]:
        """按上限约束建议档位并选模，返回模型和选模依据。Codex 实发档位由适配器固定。"""
        requested = self.reasoning.planning if planning else effort
        if requested is None:
            return self.role_model, None
        if not isinstance(requested, str) or requested not in REASONING_EFFORTS:
            raise ValueError("未知的角色推理档位")
        maximum = REASONING_EFFORTS.index(self.reasoning.maximum)
        effective = REASONING_EFFORTS[min(REASONING_EFFORTS.index(requested), maximum)]
        return getattr(self.reasoning, effective) or self.role_model, effective

    @field_validator("codex_executable")
    @classmethod
    def _validate_executable(cls, value: str) -> str:
        if value.lower().endswith((".cmd", ".bat", ".ps1")):
            raise ValueError("请指定可执行文件，不允许使用 Windows 命令脚本")
        if re.fullmatch(r"\w[\w.-]*", value):
            return value
        path = PurePosixPath(value) if value.startswith("/") else PureWindowsPath(value)
        if (
            not path.is_absolute()
            or not value.endswith(path.name)
            or not re.fullmatch(r"\w[\w.-]*|\w[\w. -]*\.exe", path.name, re.IGNORECASE)
            or re.search(r'[\x00-\x1f"<>|;&]|\s[-/]|\.exe\s', value, re.IGNORECASE)
        ):
            raise ValueError("请填写单个可执行文件名或绝对路径，不要附加命令行参数")
        return value


class _DevelopmentFile(_Section):
    """开发入口忽略其他顶层模块，development 内仍严格校验。"""

    model_config = ConfigDict(extra="ignore")
    development: DevelopmentSettings = Field(default_factory=DevelopmentSettings)


class Settings(_DevelopmentFile, LocalModels):
    model_config = ConfigDict(extra="forbid")
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    qdrant: QdrantSettings = Field(default_factory=QdrantSettings)
    jobs: JobsSettings = Field(default_factory=JobsSettings)
    crawler: CrawlerSettings = Field(default_factory=CrawlerSettings)
    retrieval: RetrievalSettings = Field(default_factory=RetrievalSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)


def load_local_models() -> LocalModels:
    """按需读取辅助模型配置，开发摘要不启动业务日志。"""
    return LocalModels.model_validate_json(
        _DEFAULT_FILE.read_text(encoding="utf-8-sig"), context=_DEFAULT_FILE.parent
    )


def load_development_settings() -> DevelopmentSettings:
    """只校验开发入口所需的配置，不导入业务日志模块。"""
    return _DevelopmentFile.model_validate_json(
        _DEFAULT_FILE.read_text(encoding="utf-8-sig"), context=_DEFAULT_FILE.parent
    ).development


def load_settings(path: str | Path = _DEFAULT_FILE, *, configure_logs: bool = False) -> Settings:
    """读取 UTF-8 JSON。后端启动时可显式启用日志，单独读取配置不会创建文件。"""
    from backend.logger import configure_logging, get_logger, log_operation

    with log_operation(
        get_logger("config"),
        "配置加载",
        error_level=logging.CRITICAL if configure_logs else logging.ERROR,
    ):
        source = Path(path).expanduser().absolute()
        settings = Settings.model_validate_json(
            source.read_text(encoding="utf-8-sig"), context=source.parent
        )
        if configure_logs:
            configure_logging(settings.logging)
        return settings
