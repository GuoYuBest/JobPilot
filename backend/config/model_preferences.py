"""系统设置只编辑模型选择和工作台辅助偏好，保留其余配置与相对路径。"""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, ConfigDict

from . import settings
from .settings import AgentProvider, GemmaStages, LocalModel, Settings


class ModelPreferencesConflictError(ValueError):
    """配置在页面读取后已变化。"""


class ModelPreferences(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    agent_provider: AgentProvider
    assistant_model: LocalModel | None
    gemma_model: LocalModel | None
    gemma_stages: GemmaStages
    retrieval_override: LocalModel | None
    summary_override: LocalModel | None
    revision: str


def _parse_preferences(raw: bytes) -> tuple[ModelPreferences, Settings]:
    config = Settings.model_validate_json(
        raw.decode("utf-8-sig"), context=settings._DEFAULT_FILE.parent
    )
    try:
        gemma = config.llm.require_gemma()
    except ValueError:
        gemma = None
    preferences = ModelPreferences(
        agent_provider=config.development.agent_provider,
        assistant_model=config.assistance.default_model or config.llm.model,
        gemma_model=gemma,
        gemma_stages=(
            config.development.gemma_stages
            if config.development.project_retrieval == "gemma_code"
            else GemmaStages.all_disabled()
        ),
        retrieval_override=config.assistance.retrieval,
        summary_override=config.assistance.summary,
        revision=sha256(raw).hexdigest(),
    )
    return preferences, config


def read_model_preferences() -> ModelPreferences:
    return _parse_preferences(settings._DEFAULT_FILE.read_bytes())[0]


def write_model_preferences(
    *,
    agent_provider: AgentProvider,
    assistant_model: str | None,
    gemma_stages: GemmaStages,
    revision: str,
) -> tuple[ModelPreferences, Settings]:
    """锁内原子替换，返回页面有效值和校验过的配置，保留继承语义。"""
    if not isinstance(gemma_stages, GemmaStages):
        raise ValueError("请提供完整的 Gemma 辅助环节选择")
    path = settings._DEFAULT_FILE
    raw = path.read_bytes()
    current, config = _parse_preferences(raw)
    if current.revision != revision:
        raise ModelPreferencesConflictError
    if (
        agent_provider == current.agent_provider
        and assistant_model == current.assistant_model
        and gemma_stages == current.gemma_stages
    ):
        return current, config
    doc = json.loads(raw)
    if agent_provider != current.agent_provider:
        doc.setdefault("development", {})["agent_provider"] = agent_provider
    if gemma_stages != current.gemma_stages:
        development = doc.setdefault("development", {})
        flags = gemma_stages.model_dump()
        development["gemma_stages"] = flags
        development["project_retrieval"] = "gemma_code" if any(flags.values()) else "static"
    if assistant_model != current.assistant_model:
        if assistant_model is None:
            raise ValueError("请选择辅助模型")
        doc.setdefault("assistance", {})["default_model"] = assistant_model
    content = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if b"\r\n" in raw:
        content = content.replace("\n", "\r\n")
    updated = content.encode("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8")
    result = _parse_preferences(updated)
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as file:
        file.write(updated)
        file.close()
        if path.read_bytes() != raw:
            raise ModelPreferencesConflictError
        Path(file.name).replace(path)
    return result
