"""通过 LangChain 的 Ollama 集成构建只连接本机的同步聊天客户端。"""

import asyncio
import re
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from typing import Any

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel

from backend.config.settings import LlmSettings


class LlmUnavailableError(RuntimeError):
    """客户端、服务或模型不可用，未得到完整的模型响应。"""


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
    url = settings.base_url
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
    if settings.path is not None:
        raise ValueError("Ollama 不使用 llm.path，请留空")
    name = settings.model
    if (
        not name
        or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*(?::[\w.-]+)?", name, re.ASCII)
        or "cloud" in re.split(r"[./:_-]", name.lower())
    ):
        raise ValueError("请配置本机已安装的 Ollama 模型标识")

    try:
        model = init_chat_model(
            name,
            model_provider="ollama",
            base_url=str(url).rstrip("/"),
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
