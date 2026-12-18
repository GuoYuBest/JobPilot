"""通过 LangChain 的 Ollama 集成构建只连接本机的同步聊天客户端。"""

import asyncio
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from time import monotonic
from typing import Any

import httpx
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, TypeAdapter, ValidationError

from backend.config import get_local_llm
from backend.config.settings import LlmSettings, LocalModel


class LlmUnavailableError(RuntimeError):
    """客户端、服务或模型不可用，未得到完整的模型响应。"""


class _ModelInfo(BaseModel):
    remote_host: str | None = None
    remote_model: str | None = None

    @property
    def is_local(self) -> bool:
        return not self.remote_host and not self.remote_model


class _Tag(_ModelInfo):
    name: str
    size: int


class _Tags(BaseModel):
    models: list[_Tag]


class _Details(_ModelInfo):
    capabilities: list[str]


def list_chat_models() -> list[str]:
    """只读取本机清单和能力，不加载模型、不发送提示词。"""
    names: list[str] = []
    validator = TypeAdapter(LocalModel)
    deadline = monotonic() + 6
    try:
        url = get_local_llm().require_ollama_url()
        with httpx.Client(
            base_url=url, trust_env=False, follow_redirects=False, timeout=3
        ) as client:
            tags = client.get("/api/tags").raise_for_status()
            for tag in _Tags.model_validate_json(tags.content, strict=True).models:
                if not tag.is_local or tag.size <= 0 or tag.name in names:
                    continue
                try:
                    name = validator.validate_python(tag.name)
                except ValidationError:
                    continue
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise LlmUnavailableError("读取本机模型清单超时")
                response = client.post(
                    "/api/show", json={"model": name}, timeout=min(3, remaining)
                ).raise_for_status()
                details = _Details.model_validate_json(response.content, strict=True)
                if details.is_local and "completion" in details.capabilities:
                    names.append(name)
    except (ValueError, OSError, httpx.HTTPError):
        raise LlmUnavailableError("无法读取本机 Ollama 对话模型清单") from None
    if monotonic() >= deadline:
        raise LlmUnavailableError("读取本机模型清单超时")
    return names


def _close_async_client(close: Callable[[], Coroutine[Any, Any, None]]) -> None:
    # ChatOllama 同时创建两个连接池。本模块只执行同步推理，异步池从未发起请求。
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(close())
    else:
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(asyncio.run, close()).result()


def create_ollama(settings: LlmSettings, resources: ExitStack) -> BaseChatModel:
    """校验部署边界。由持有资源栈的调用方负责初始化失败及正常退出时的清理。"""
    name = settings.require_ollama()

    try:
        model = init_chat_model(
            name,
            model_provider="ollama",
            base_url=str(settings.base_url).rstrip("/"),
            temperature=settings.temperature,
            num_ctx=settings.num_ctx,
            reasoning=False,
            cache=False,
            validate_model_on_init=False,
            client_kwargs={"timeout": settings.timeout_seconds, "trust_env": False},
        )
        # 当前集成未提供统一的同步关闭入口。显式关闭 SDK 底层 HTTPX 连接池，
        # 并禁止跟随本机服务返回的重定向，避免把提示词转发到其他地址。
        if not hasattr(model, "_client"):
            raise LlmUnavailableError("Ollama 同步客户端不可用")
        sync_client = model._client._client
        resources.callback(sync_client.close)
        if not hasattr(model, "_async_client"):
            raise LlmUnavailableError("Ollama 异步客户端不可用")
        async_client = model._async_client._client
        resources.callback(_close_async_client, async_client.aclose)
        sync_client.follow_redirects = False
        async_client.follow_redirects = False
        return model
    except LlmUnavailableError:
        raise
    except ImportError:
        raise LlmUnavailableError("无法加载 langchain-ollama，请检查锁定环境") from None
    except Exception:
        raise LlmUnavailableError("无法初始化本机 Ollama，请检查依赖与配置") from None
