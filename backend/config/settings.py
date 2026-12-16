"""读取并校验后端配置，不初始化数据库、爬虫或模型。"""

import logging
import os
import re
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    ValidationInfo,
    model_validator,
)

from backend.logger import configure_logging, get_logger, log_operation

_DEFAULT_FILE = Path(__file__).with_name("settings.json")
_logger = get_logger("config")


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


def validate_collection_name(name: str) -> str:
    """配置文件和直接构造的数据库实例共用集合名规则。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("集合名只允许英文字母、数字、下划线和连字符")
    return name


type LocalPath = Annotated[Path, BeforeValidator(_resolve_local_path)]
type WebUrl = Annotated[HttpUrl, AfterValidator(_validate_url_without_credentials)]
type Count = Annotated[int, Field(strict=True, gt=0)]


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
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None
    directory: LocalPath | None = None
    retention_days: Count = 30

    @property
    def effective_level(self) -> str:
        return self.level or ("DEBUG" if self.environment == "development" else "INFO")


class QdrantSettings(_Section):
    path: LocalPath | None = None
    url: WebUrl | None = None
    collection: Annotated[str, AfterValidator(validate_collection_name)] | None = None

    @model_validator(mode="after")
    def check_location(self) -> Self:
        if self.path is not None and self.url is not None:
            raise ValueError("qdrant.path 和 qdrant.url 只能填写一项")
        return self


class CrawlerSettings(_Section):
    sites: tuple[WebUrl, ...] = ()


class RetrievalSettings(_Section):
    top_k: Count | None = None


class ModelSettings(_Section):
    model: str | None = None
    path: LocalPath | None = None
    base_url: WebUrl | None = None


class EmbeddingSettings(ModelSettings):
    dimension: Count | None = None


class Settings(_Section):
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    qdrant: QdrantSettings = Field(default_factory=QdrantSettings)
    crawler: CrawlerSettings = Field(default_factory=CrawlerSettings)
    retrieval: RetrievalSettings = Field(default_factory=RetrievalSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    llm: ModelSettings = Field(default_factory=ModelSettings)


def load_settings(path: str | Path = _DEFAULT_FILE, *, configure_logs: bool = False) -> Settings:
    """读取 UTF-8 JSON。后端启动时可显式启用日志，单独读取配置不会创建文件。"""
    with log_operation(
        _logger, "配置加载", error_level=logging.CRITICAL if configure_logs else logging.ERROR
    ):
        source = Path(path).expanduser().absolute()
        settings = Settings.model_validate_json(
            source.read_text(encoding="utf-8-sig"), context=source.parent
        )
        if configure_logs:
            configure_logging(settings.logging)
        return settings
