"""离线验证 LangChain 调用链、配置边界、错误语义及本地客户端的生命周期。"""

import asyncio
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from operator import itemgetter
from pathlib import Path
from threading import Barrier, Event
from typing import Any, override
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.messages.ai import UsageMetadata
from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.runnables import RunnableParallel, RunnablePassthrough
from pydantic import BaseModel, ConfigDict, PrivateAttr

from backend.config import LoggingSettings, Settings, load_settings
from backend.llm import LlmOutputError, LlmUnavailableError, list_chat_models, open_llm
from backend.logger import configure_logging, request_context, shutdown_logging

_URL = "http://127.0.0.1:11434"
_DONE = {
    "done": True,
    "done_reason": "stop",
    "load_duration": 2_500_000,
    "eval_duration": 3_000_000,
}
_USAGE: UsageMetadata = {"input_tokens": 15, "output_tokens": 8, "total_tokens": 23}


def test_list_only_local_chat_models_without_inference() -> None:
    llm = Settings.model_validate({"llm": {"base_url": _URL}}).llm
    tags = [
        {"name": "demo:3b", "size": 100},
        {"name": "demo:3b", "size": 100},
        {"name": "demo:cloud", "size": 101},
        {"name": "remote", "size": 101, "remote_host": "https://example.invalid"},
        {"name": "vector", "size": 102},
        {"name": "alias", "size": 103},
    ]
    with (
        patch("backend.llm.ollama_client.get_local_llm", return_value=llm),
        patch("httpx.Client") as factory,
    ):
        client = factory.return_value.__enter__.return_value
        client.get.return_value.raise_for_status.return_value.content = json.dumps({"models": tags})
        client.post.side_effect = [
            httpx.Response(200, request=httpx.Request("POST", _URL), json=data)
            for data in [
                {"capabilities": ["completion", "tools"]},
                {"capabilities": ["embedding"]},
                {"capabilities": ["completion"], "remote_model": "remote"},
            ]
        ]
        assert list_chat_models() == ["demo:3b"]
        assert factory.call_args.kwargs["trust_env"] is False
        assert factory.call_args.kwargs["follow_redirects"] is False
        client.get.assert_called_once_with("/api/tags")
        assert [call.args for call in client.post.call_args_list] == [("/api/show",)] * 3
        assert [call.kwargs["json"]["model"] for call in client.post.call_args_list] == [
            "demo:3b",
            "vector",
            "alias",
        ]


def test_ollama_catalog_distinguishes_empty_from_unavailable() -> None:
    llm = Settings.model_validate({"llm": {"base_url": _URL}}).llm
    with (
        patch("backend.llm.ollama_client.get_local_llm", return_value=llm) as get_local,
        patch("httpx.Client") as factory,
    ):
        client = factory.return_value.__enter__.return_value
        client.get.return_value.raise_for_status.return_value.content = b'{"models":[]}'
        assert list_chat_models() == []
        with (
            patch("backend.llm.ollama_client.monotonic", side_effect=[0, 7]),
            pytest.raises(LlmUnavailableError, match="超时"),
        ):
            list_chat_models()
        client.get.return_value.raise_for_status.return_value.content = b"{}"
        with pytest.raises(LlmUnavailableError):
            list_chat_models()
        client.get.side_effect = httpx.ConnectError("private")
        with pytest.raises(LlmUnavailableError, match="Ollama"):
            list_chat_models()
        get_local.return_value = Settings.model_validate(
            {"llm": {"base_url": "https://example.invalid"}}
        ).llm
        with pytest.raises(LlmUnavailableError):
            list_chat_models()
        assert factory.call_count == 4


class _Answer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    answer: int


class _ChatModel(FakeMessagesListChatModel):
    _client: Mock = PrivateAttr(default_factory=Mock)
    _async_client: Mock = PrivateAttr(default_factory=Mock)
    _received: list[str] = PrivateAttr(default_factory=list)
    _chunks: list[str | Exception] = PrivateAttr(default_factory=list)
    _read_count: int = PrivateAttr(default=0)

    @override
    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        self._received.extend(message.text for message in messages)
        for chunk in self._chunks:
            self._read_count += 1
            if isinstance(chunk, Exception):
                raise chunk
            yield ChatGenerationChunk(message=AIMessageChunk(content=chunk))
        yield ChatGenerationChunk(
            message=AIMessageChunk(content="", response_metadata=_DONE, usage_metadata=_USAGE)
        )


@pytest.fixture
def settings() -> Settings:
    return Settings.model_validate({"llm": {"model": "qwen3.5:4b", "base_url": _URL}})


@pytest.fixture
def model() -> _ChatModel:
    chat = _ChatModel(
        responses=[AIMessage(content="模拟输出", response_metadata=_DONE, usage_metadata=_USAGE)]
    )
    chat._async_client._client.aclose = AsyncMock()
    return chat


@pytest.fixture
def factory(model: _ChatModel) -> Iterator[Mock]:
    with patch("backend.llm.ollama_client.init_chat_model", return_value=model) as create:
        yield create


def test_default_config_and_client_options(factory: Mock, model: _ChatModel) -> None:
    settings = load_settings()
    factory.assert_not_called()
    with open_llm(settings) as llm:
        factory.assert_called_once_with(
            "gemma4:12b",
            model_provider="ollama",
            base_url=_URL,
            temperature=0.2,
            num_ctx=8192,
            reasoning=False,
            cache=False,
            validate_model_on_init=False,
            client_kwargs={"timeout": 120, "trust_env": False},
        )
        assert not model._client._client.follow_redirects
        assert not model._async_client._client.follow_redirects
        assert llm.invoke("测试") == "模拟输出"
    model._client._client.close.assert_called_once()
    model._async_client._client.aclose.assert_awaited_once()
    with pytest.raises(LlmUnavailableError, match="已释放"):
        llm.invoke("旧句柄")


@pytest.mark.parametrize(
    "options",
    [
        {"temperature": True},
        {"temperature": -0.01},
        {"temperature": 2.01},
        {"temperature": float("nan")},
        {"temperature": "1"},
        {"num_ctx": False},
        {"num_ctx": 0},
        {"num_ctx": 1.5},
        {"timeout_seconds": 0},
        {"timeout_seconds": 86_401},
        {"timeout_seconds": True},
        {"base_url": "http://user@localhost:11434"},
    ],
)
def test_invalid_settings(options: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Settings.model_validate({"llm": options})


@pytest.mark.parametrize(
    "options",
    [
        {"model": None},
        {"base_url": None},
        {"base_url": "http://127.0.0.1:11434/v1"},
        {"base_url": "http://localhost:11434?test=data"},
        {"base_url": "http://127.0.0.1.invalid:11434"},
        {"base_url": "https://example.invalid"},
        {"base_url": "http://0.0.0.0:11434"},
        {"path": "model"},
        {"model": "test:cloud"},
        {"model": "test:8b-CLOUD"},
        {"model": "https://example.invalid/model"},
    ],
)
def test_reject_nonlocal_or_incomplete_setup(options: dict[str, object], factory: Mock) -> None:
    settings = Settings.model_validate({"llm": {"model": "test", "base_url": _URL, **options}})
    with pytest.raises(ValueError), open_llm(settings):
        pytest.fail("配置不符时不能创建客户端")
    factory.assert_not_called()


def test_inputs_and_stream_chunks(settings: Settings, factory: Mock, model: _ChatModel) -> None:
    model._chunks = ["第一", "", " ", "段"]
    with open_llm(settings) as llm:
        with pytest.raises(ValueError):
            llm.invoke("  ")
        with pytest.raises(ValueError):
            llm.invoke("正常", system="")
        with pytest.raises(ValueError):
            llm.invoke_structured("正常", BaseModel)
        assert list(llm.stream("原样 {x}", system="规则 {y}")) == ["第一", " ", "段"]
        assert model._received == ["规则 {y}", "原样 {x}"]
        model._chunks = ["局部结果", TimeoutError("private-error")]
        chunks = llm.stream("新请求")
        assert next(chunks) == "局部结果"
        with pytest.raises(LlmUnavailableError) as error:
            next(chunks)
        assert "private" not in str(error.value)
        assert model._received[-1:] == ["新请求"] and len(model._received) == 3
        before = model._read_count
        with closing(llm.stream("取消")) as partial:
            assert next(partial) == "局部结果"
        assert model._read_count == before + 1
        assert llm.invoke("其他请求") == "模拟输出"
    factory.assert_called_once()


@pytest.mark.parametrize(
    ("text", "metadata", "exception"),
    [
        (" ", _DONE, LlmOutputError),
        ("已截断", {"done": True, "done_reason": "length"}, LlmOutputError),
        ("未完成", {"done": False, "done_reason": "stop"}, LlmUnavailableError),
        ("无结束标记", {}, LlmUnavailableError),
    ],
)
def test_missing_or_partial_output(
    settings: Settings,
    factory: Mock,
    model: _ChatModel,
    text: str,
    metadata: dict[str, object],
    exception: type[Exception],
) -> None:
    model.responses = [AIMessage(content=text, response_metadata=metadata)]
    with open_llm(settings) as llm, pytest.raises(exception):
        llm.invoke("测试")
    factory.assert_called_once()


def test_pydantic_output_and_rejection_of_repaired_json(
    settings: Settings, factory: Mock, model: _ChatModel
) -> None:
    model.responses = [
        AIMessage(content=text, response_metadata=_DONE)
        for text in ('{"answer": 2}', '{"answer": "2"}', '{"answer": 2', '{"other": 2}')
    ]
    output = RunnableParallel(raw=model) | RunnablePassthrough.assign(
        parsed=itemgetter("raw") | PydanticOutputParser(pydantic_object=_Answer)
    )
    with (
        patch.object(_ChatModel, "with_structured_output", return_value=output) as bind,
        open_llm(settings) as llm,
    ):
        assert llm.invoke_structured("测试", _Answer) == _Answer(answer=2)
        bind.assert_called_once_with(_Answer, method="json_schema", include_raw=True)
        for _ in range(3):
            with pytest.raises(LlmOutputError):
                llm.invoke_structured("测试", _Answer)
        assert model.i == 0
    factory.assert_called_once()


def test_concurrent_clients_and_conflict(
    settings: Settings, model: _ChatModel, factory: Mock
) -> None:
    barrier = Barrier(4, timeout=5)
    conflict = Settings.model_validate({"llm": {"model": "other", "base_url": _URL}})

    def borrow(_: int) -> int:
        with open_llm(settings) as llm:
            barrier.wait()
            with pytest.raises(RuntimeError, match="配置不同"), open_llm(conflict):
                pytest.fail("冲突时不能复用")
            model._client._client.close.assert_not_called()
            return id(llm)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(borrow, range(4)))) == 1
    factory.assert_called_once()
    model._client._client.close.assert_called_once()
    model._async_client._client.aclose.assert_awaited_once()


def test_release_waits_for_inference(settings: Settings, model: _ChatModel, factory: Mock) -> None:
    entered, resume = Event(), Event()
    generate = _ChatModel._generate

    def generate_once(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert resume.wait(5)
        return generate(*args, **kwargs)

    with (
        patch.object(_ChatModel, "_generate", generate_once),
        ThreadPoolExecutor(max_workers=2) as pool,
        ExitStack() as resources,
    ):
        llm = resources.enter_context(open_llm(settings))
        result = pool.submit(llm.invoke, "测试")
        assert entered.wait(5)
        release = pool.submit(resources.close)
        try:
            assert not release.done()
            model._client._client.close.assert_not_called()
        finally:
            resume.set()
        assert result.result(timeout=5) == "模拟输出"
        release.result(timeout=5)
    factory.assert_called_once()
    model._client._client.close.assert_called_once()


def test_startup_failure_cleanup_and_recovery(
    settings: Settings, factory: Mock, model: _ChatModel
) -> None:
    broken = Mock(spec=["_client"])
    factory.side_effect = [ImportError("private-install"), broken, model]
    with pytest.raises(LlmUnavailableError, match="langchain-ollama"), open_llm(settings):
        pytest.fail("缺少依赖时不能请求模型")
    with pytest.raises(LlmUnavailableError), open_llm(settings):
        pytest.fail("初始化失败时不能复用客户端")
    broken._client._client.close.assert_called_once()

    async def use_client() -> None:
        with open_llm(settings) as llm:
            assert llm.invoke("恢复") == "模拟输出"

    asyncio.run(use_client())
    model._async_client._client.aclose.assert_awaited_once()


def test_private_logs_and_single_error(
    tmp_path: Path, settings: Settings, factory: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("local-model"), open_llm(settings) as llm:
            assert llm.invoke("private-input", system="private-system") == "模拟输出"
            with pytest.raises(ValueError):
                llm.invoke("")
            with (
                patch.object(
                    _ChatModel, "_generate", side_effect=TimeoutError("private-service")
                ) as generate,
                pytest.raises(LlmUnavailableError),
            ):
                llm.invoke("private-input")
            generate.assert_called_once()
    finally:
        shutdown_logging()
    factory.assert_called_once()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "request_id=local-model" in output and "耗时" in output
        assert "输入词元=15" in output and "输出词元=8" in output
        assert "加载耗时 2.50 ms" in output and "生成耗时 3.00 ms" in output
        assert "INFO" in output and "WARNING" in output
        assert output.count("ERROR") == 1 and "异常调用栈" in output
        assert "private" not in output and "模拟输出" not in output


def test_interleaved_streams_keep_request_context(
    tmp_path: Path, settings: Settings, factory: Mock, model: _ChatModel
) -> None:
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with open_llm(settings) as llm:
            model._chunks = ["private-output"]
            with request_context("first"):
                first = llm.stream("private-first")
                assert next(first) == "private-output"
            with request_context("second"):
                assert list(llm.stream("private-second")) == ["private-output"]
            with request_context("first"):
                assert list(first) == []
            suspended = llm.stream("private-cancel")
            assert next(suspended) == "private-output"
        with pytest.raises(LlmUnavailableError, match="已释放"):
            next(suspended)
    finally:
        shutdown_logging()
    factory.assert_called_once()
    output = (tmp_path / "jobpilot.log").read_text("utf-8")
    assert "private" not in output
    usage_lines = [line for line in output.splitlines() if "输入词元" in line]
    assert len(usage_lines) == 2
    assert "request_id=second" in usage_lines[0] and "request_id=first" in usage_lines[1]


def test_chat_ollama_offline_http_contract(settings: Settings) -> None:
    """已安装官方集成时，使用 HTTPX 模拟响应覆盖真实请求序列化与三类结果解析。"""
    pytest.importorskip("langchain_ollama")

    def send(client: httpx.Client, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        assert not client.follow_redirects and not client.trust_env
        assert client.timeout.read == 120
        assert str(request.url) == _URL + "/api/chat"
        body = json.loads(request.content)
        assert body["model"] == "qwen3.5:4b"
        assert body["options"]["num_ctx"] == 8192 and body["options"]["temperature"] == 0.2
        text = '{"answer":2}' if body.get("format") else "本机响应"
        data = {
            **_DONE,
            "model": body["model"],
            "created_at": "2026-01-01T00:00:00Z",
            "message": {"role": "assistant", "content": text},
            "prompt_eval_count": 15,
            "eval_count": 8,
        }
        return httpx.Response(200, json=data, request=request)

    with patch.object(httpx.Client, "send", autospec=True, side_effect=send) as http:
        with open_llm(settings) as llm:
            assert llm.invoke("测试") == "本机响应"
            assert "".join(llm.stream("测试")) == "本机响应"
            assert llm.invoke_structured("测试", _Answer) == _Answer(answer=2)
        assert http.call_count == 3
