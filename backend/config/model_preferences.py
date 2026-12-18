"""系统设置只编辑两个模型字段，保留其他配置的原始值与相对路径。"""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, ConfigDict

from . import settings
from .settings import AgentProvider, LocalModel, Settings


class ModelPreferencesConflictError(ValueError):
    """配置在页面读取后已变化。"""


class ModelPreferences(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    agent_provider: AgentProvider
    assistant_model: LocalModel | None
    gemma_model: LocalModel | None
    revision: str


def _parse_preferences(raw: bytes) -> tuple[ModelPreferences, str | None]:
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
        revision=sha256(raw).hexdigest(),
    )
    return preferences, config.assistance.default_model


def read_model_preferences() -> ModelPreferences:
    return _parse_preferences(settings._DEFAULT_FILE.read_bytes())[0]


def write_model_preferences(
    *, agent_provider: AgentProvider, assistant_model: str | None, revision: str
) -> tuple[ModelPreferences, str | None]:
    """锁内原子替换，同时返回页面有效值和文件原始默认值，保留继承语义。"""
    path = settings._DEFAULT_FILE
    raw = path.read_bytes()
    current, default_model = _parse_preferences(raw)
    if current.revision != revision:
        raise ModelPreferencesConflictError
    if agent_provider == current.agent_provider and assistant_model == current.assistant_model:
        return current, default_model
    doc = json.loads(raw)
    doc.setdefault("development", {})["agent_provider"] = agent_provider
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
