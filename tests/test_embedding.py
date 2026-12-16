from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock, patch

import pytest
import torch
from qdrant_client import QdrantClient
from tokenizers import Tokenizer, models, pre_tokenizers, processors

from backend.config import LoggingSettings, Settings
from backend.database import QdrantStore
from backend.embedding import BgeEmbeddings, open_embeddings
from backend.logger import configure_logging, request_context, shutdown_logging
from backend.retrieval import JobDocument, JobRetriever

_MODEL = "BAAI/bge-small-zh-v1.5"
_PREFIX = "为这个句子生成表示以用于检索相关文章："
_VECTOR = [1.0] + [0.0] * 511


@pytest.fixture
def settings() -> Settings:
    return Settings.model_validate({"embedding": {"model": _MODEL, "dimension": 512}})


@pytest.fixture
def factory() -> Iterator[Mock]:
    # 一字符一 token，自动加首尾标记。模拟模型已启用截断，预检必须独立关闭它。
    tokenizer = Tokenizer(models.WordLevel({"?": 0, "[CLS]": 1, "[SEP]": 2}, unk_token="?"))
    tokenizer.pre_tokenizer = pre_tokenizers.Split("", "isolated")
    tokenizer.post_processor = processors.BertProcessing(("[SEP]", 2), ("[CLS]", 1))
    tokenizer.enable_truncation(max_length=512)
    with (
        patch("torch.cuda.is_available", return_value=True),
        patch("huggingface_hub.snapshot_download", return_value="local-snapshot"),
        patch("langchain_huggingface.HuggingFaceEmbeddings") as create,
    ):
        model = create.return_value
        model._client.device = torch.device("cuda:0")
        model._client.tokenizer.backend_tokenizer = tokenizer
        model._client.max_seq_length = 512
        model._client.get_embedding_dimension.return_value = 512
        model.embed_documents.return_value = [_VECTOR]
        model.embed_query.return_value = _VECTOR
        yield create


def test_offline_model_and_query_only_prefix(settings: Settings, factory: Mock) -> None:
    with (
        patch("huggingface_hub.snapshot_download", return_value="snapshot") as locate,
        open_embeddings(settings) as model,
    ):
        locate.assert_called_once_with(
            repo_id=_MODEL,
            revision="7999e1d3359715c523056ef9478215996d62a620",
            cache_dir=settings.embedding.path,
            local_files_only=True,
            allow_patterns=["*.json", "model.safetensors", "vocab.txt"],
        )
        options = factory.call_args.kwargs
        assert options["model_name"] == "snapshot"
        assert options["model_kwargs"]["device"] == "cuda"
        assert options["model_kwargs"]["local_files_only"] is True
        assert options["model_kwargs"]["trust_remote_code"] is False
        assert options["model_kwargs"]["model_kwargs"]["use_safetensors"] is True
        assert options["encode_kwargs"] == {"normalize_embeddings": True}
        assert options["query_encode_kwargs"] == {"normalize_embeddings": True, "prompt": _PREFIX}
        assert model.embed_documents([]) == []
        document = "工" * 510
        query = "岗" * (510 - len(_PREFIX))
        assert model.embed_documents([document]) == [_VECTOR]
        assert model.embed_query(query) == _VECTOR
        with pytest.raises(ValueError, match="512"):
            model.embed_documents(["短文", document + "程"])
        with pytest.raises(ValueError, match="512"):
            model.embed_query(query + "位")
        with pytest.raises(ValueError):
            model.embed_documents([" "])
        with pytest.raises(ValueError):
            model.embed_query("\n")
        factory.return_value.embed_documents.assert_called_once_with([document])
        factory.return_value.embed_query.assert_called_once_with(query)
        assert factory.return_value._client.tokenizer.backend_tokenizer.truncation is not None


def test_unavailable_cuda_fails_before_load_and_can_recover(
    settings: Settings, factory: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch("huggingface_hub.snapshot_download") as locate:
        with (
            patch("torch.cuda.is_available", return_value=False),
            pytest.raises(RuntimeError, match="CUDA 不可用"),
            open_embeddings(settings),
        ):
            pytest.fail("CUDA 不可用时不能回退到 CPU")
        with (
            patch("torch.cuda.is_available", side_effect=OSError("private-driver-error")),
            pytest.raises(RuntimeError, match="无法检测 CUDA"),
            open_embeddings(settings),
        ):
            pytest.fail("CUDA 检测失败时不能加载模型")
        locate.assert_not_called()
        factory.assert_not_called()
    output = capsys.readouterr().err
    assert output.count("嵌入模型加载失败") == output.count("ERROR") == 2
    assert "private-driver-error" not in output and "OSError" in output
    with open_embeddings(settings) as model:
        assert model.embed_query("测试") == _VECTOR
    factory.assert_called_once()


def test_reject_device_mismatch_and_allow_explicit_cpu(settings: Settings, factory: Mock) -> None:
    factory.return_value._client.device = torch.device("cpu")
    with pytest.raises(RuntimeError, match="指定的 cuda"), open_embeddings(settings):
        pytest.fail("不能在模型实际位于 CPU 时返回 CUDA 实例")
    factory.assert_called_once()
    cpu_settings = Settings.model_validate(
        {"embedding": {**settings.embedding.model_dump(), "device": "cpu"}}
    )
    with patch("torch.cuda.is_available") as check, open_embeddings(cpu_settings) as model:
        check.assert_not_called()
        assert factory.call_args.kwargs["model_kwargs"]["device"] == "cpu"
        with pytest.raises(RuntimeError, match="活动模型"), open_embeddings(settings):
            pytest.fail("不同设备不能复用同一活动实例")
        assert model.embed_documents(["测试"]) == [_VECTOR]
        assert model.embed_query("测试") == _VECTOR
    assert factory.call_count == 2


def test_job_token_budget_includes_title_and_query_prompt(
    settings: Settings, factory: Mock
) -> None:
    with closing(QdrantClient(":memory:")) as client, open_embeddings(settings) as model:
        store = QdrantStore(client, "jobs", 512)
        jobs = JobRetriever(store, model, model=_MODEL)
        # 分词器按字符计数，标题、换行与两个特殊标记共占 5 个 token。
        job = JobDocument(id=1, title="交付", description="岗" * 507)
        with pytest.raises(ValueError, match="512"):
            jobs.add(job.model_copy(update={"description": job.description + "位"}))
        assert store.get(job.id) is None
        factory.return_value.embed_documents.assert_not_called()
        jobs.add(job)
        query = "查" * (510 - len(_PREFIX))
        with patch.object(client, "query_points", wraps=client.query_points) as search:
            with pytest.raises(ValueError, match="512"):
                jobs.search(query + "询")
            search.assert_not_called()
            assert jobs.search(query) == [job]
            search.assert_called_once()
        factory.return_value.embed_query.assert_called_once_with(query)
        factory.return_value.embed_documents.assert_called_once_with(["交付\n" + job.description])


@pytest.mark.parametrize(
    "change",
    [{"model": None}, {"model": "other"}, {"dimension": 1}, {"base_url": "https://test.invalid"}],
)
def test_reject_incompatible_configuration_before_loading(
    settings: Settings, factory: Mock, change: dict[str, object]
) -> None:
    values = {**settings.embedding.model_dump(), **change}
    with patch("huggingface_hub.snapshot_download") as locate:
        with (
            pytest.raises(ValueError),
            open_embeddings(Settings.model_validate({"embedding": values})),
        ):
            pytest.fail("无效配置不应加载模型")
        locate.assert_not_called()
        factory.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        [1.0],
        [0.0] * 512,
        [float("inf")] * 512,
        [float("nan")] * 512,
        [True] + [0.0] * 511,
        [1.0] * 512,
    ],
)
def test_reject_invalid_model_output(settings: Settings, factory: Mock, bad: list[float]) -> None:
    factory.return_value.embed_query.return_value = bad
    factory.return_value.embed_documents.return_value = [bad]
    with open_embeddings(settings) as model:
        with pytest.raises(RuntimeError, match="输出无效"):
            model.embed_query("查询")
        with pytest.raises(RuntimeError, match="输出无效"):
            model.embed_documents(["文档"])


def test_batch_output_and_failed_load_do_not_leave_stale_state(
    settings: Settings, factory: Mock
) -> None:
    with (
        patch("huggingface_hub.snapshot_download", side_effect=FileNotFoundError),
        pytest.raises(RuntimeError, match="离线缓存"),
        open_embeddings(settings),
    ):
        pytest.fail("本机缓存缺失不能返回实例")
    factory.assert_not_called()
    factory.return_value._client.max_seq_length = 128
    with pytest.raises(RuntimeError), open_embeddings(settings):
        pytest.fail("不允许模型截断")
    factory.return_value._client.max_seq_length = 512
    factory.return_value._client.get_embedding_dimension.return_value = 768
    with pytest.raises(RuntimeError, match="本机 BGE"), open_embeddings(settings):
        pytest.fail("不允许加载维度不符的模型")
    factory.return_value._client.get_embedding_dimension.return_value = 512
    with open_embeddings(settings) as model:
        with pytest.raises(RuntimeError):
            model.embed_documents(["第一条", "第二条"])
        factory.return_value.embed_documents.return_value = [_VECTOR, _VECTOR]
        assert model.embed_documents(["第一条", "第二条"]) == [_VECTOR, _VECTOR]


def test_concurrent_share_release_and_reopen(settings: Settings, factory: Mock) -> None:
    ready = Barrier(4, timeout=5)

    def borrow(_: int) -> BgeEmbeddings:
        with open_embeddings(settings) as model:
            ready.wait()
            assert model.embed_query("测试") == _VECTOR
            return model

    with ThreadPoolExecutor(max_workers=4) as pool:
        models_used = list(pool.map(borrow, range(4)))
    factory.assert_called_once()
    assert all(instance is models_used[0] for instance in models_used)
    with pytest.raises(RuntimeError, match="已释放"):
        models_used[0].embed_query("测试")
    assert factory.return_value.embed_query.call_count == 4
    with open_embeddings(settings) as reopened:
        assert reopened is not models_used[0] and factory.call_count == 2
        with pytest.raises(RuntimeError, match="活动模型"), open_embeddings(Settings()):
            pytest.fail("不允许复用不同配置")
        other = Settings.model_validate(
            {"embedding": settings.embedding, "retrieval": {"top_k": 1}}
        )
        with pytest.raises(ArithmeticError), open_embeddings(other) as nested:
            assert nested is reopened
            raise ArithmeticError
        assert reopened.embed_query("测试") == _VECTOR


def test_last_exit_waits_for_running_inference(settings: Settings, factory: Mock) -> None:
    started, closing_started, finish = Event(), Event(), Event()

    def encode(_: str) -> list[float]:
        started.set()
        assert finish.wait(timeout=5)
        return _VECTOR

    def release(stack: ExitStack) -> None:
        closing_started.set()
        stack.close()

    factory.return_value.embed_query.side_effect = encode
    with ThreadPoolExecutor(max_workers=2) as pool, ExitStack() as stack:
        model = stack.enter_context(open_embeddings(settings))
        inference = pool.submit(model.embed_query, "部署")
        try:
            assert started.wait(timeout=5)
            released = pool.submit(release, stack)
            assert closing_started.wait(timeout=5)
            with pytest.raises(TimeoutError):
                released.result(timeout=0.1)
        finally:
            finish.set()
        assert inference.result(timeout=5) == _VECTOR
        released.result(timeout=5)
        with pytest.raises(RuntimeError, match="已释放"):
            model.embed_query("部署")
        factory.assert_called_once()
        factory.return_value.embed_query.assert_called_once_with("部署")


def test_model_and_retriever_logs_are_private_and_failures_logged_once(
    settings: Settings, factory: Mock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with (
            request_context("test-embedding"),
            closing(QdrantClient(":memory:")) as client,
            open_embeddings(settings) as model,
        ):
            store = QdrantStore(client, "test", 512)
            with pytest.raises(ValueError):
                JobRetriever(store, model, model="wrong")
            jobs = JobRetriever(store, model, model=_MODEL)
            job = JobDocument(id=1, title="private-title", description="private-body")
            jobs.add(job)
            record = store.get(1)
            assert record and record.payload
            assert record.payload["metadata"]["revision"] == model.REVISION
            record.payload["metadata"]["revision"] = "old"
            store.add(2, _VECTOR, record.payload)
            del record.payload["metadata"]["revision"]
            store.add(3, _VECTOR, record.payload)
            assert jobs.search("private-query") == [job]
            with pytest.raises(ValueError):
                model.embed_documents([" "])
            factory.return_value.embed_query.side_effect = OSError("private-error")
            with pytest.raises(RuntimeError):
                jobs.search("private-failure")
            with pytest.raises(RuntimeError):
                model.embed_query("private-direct")
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "private" not in output and str(_VECTOR[:5])[:-1] not in output
        assert "嵌入模型加载完成" in output and "释放嵌入模型完成" in output
        assert "CUDA=True" in output
        assert "查询嵌入完成" in output and "文档嵌入完成" in output and "耗时" in output
        assert "WARNING" in output and "INFO" in output and "DEBUG" in output
        assert output.count("ERROR") == 2 and output.count("文档检索失败") == 1
        assert output.count("查询嵌入失败") == 1 and "OSError" in output
        assert all("request_id=test-embedding" in s for s in output.splitlines() if " | " in s)
