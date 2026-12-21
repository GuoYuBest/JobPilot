from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock, patch

import pytest
import torch
from tokenizers import Tokenizer, models, normalizers, pre_tokenizers, processors

from backend.config import LoggingSettings, Settings
from backend.embedding import BgeEmbeddings, open_embeddings
from backend.logger import configure_logging, request_context, shutdown_logging

_MODEL = "BAAI/bge-small-zh-v1.5"
_PREFIX = "为这个句子生成表示以用于检索相关文章："
_VECTOR = [1.0] + [0.0] * 511


@pytest.fixture
def settings() -> Settings:
    return Settings.model_validate({"embedding": {"model": _MODEL, "dimension": 512}})


def _configure_window(settings: Settings, size: int, overlap: int) -> Settings:
    options = {**settings.embedding.model_dump(), "chunk_size": size, "chunk_overlap": overlap}
    return Settings.model_validate({"embedding": options})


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


def test_token_budget_includes_special_tokens_and_query_prompt(
    settings: Settings, factory: Mock
) -> None:
    with open_embeddings(settings) as model:
        document = "文" * 510
        query = "查" * (510 - len(_PREFIX))
        with pytest.raises(ValueError, match="512"):
            model.embed_documents([document + "字"])
        with pytest.raises(ValueError, match="512"):
            model.embed_query(query + "询")
        factory.return_value.embed_documents.assert_not_called()
        factory.return_value.embed_query.assert_not_called()
        assert model.embed_documents([document]) == [_VECTOR]
        assert model.embed_query(query) == _VECTOR
        factory.return_value.embed_documents.assert_called_once_with([document])
        factory.return_value.embed_query.assert_called_once_with(query)


def test_split_uses_model_offsets_and_preserves_original_text(
    settings: Settings, factory: Mock
) -> None:
    prefix = "交付\n岗位职责\n"
    body = "工" * (510 - len(prefix))
    with open_embeddings(_configure_window(settings, 512, 0)) as model:
        assert model.split_document(body, prefix=prefix) == [body]
        assert model.split_document(body + "程", prefix=prefix) == [body, "程"]
        parts = ["部署\n", "验收。", body, "尾"]
        assert model.split_document("".join(parts), prefix=prefix) == parts
        with pytest.raises(ValueError, match="前缀"):
            model.split_document("正文", prefix="题" * 509 + "\n")
        with pytest.raises(ValueError):
            model.split_document("  ", prefix=prefix)
        with pytest.raises(ValueError, match="前缀"):
            model.split_document("正文", prefix="标题")
        factory.return_value.embed_documents.assert_not_called()
    with pytest.raises(RuntimeError, match="已释放"):
        model.split_document("正文", prefix=prefix)


@pytest.mark.parametrize(
    ("size", "overlap", "expected"),
    [
        (4, 0, [(0, "甲乙丙丁"), (4, "戊己庚辛")]),
        (4, 2, [(0, "甲乙丙丁"), (2, "丙丁戊己"), (4, "戊己庚辛")]),
        (6, 5, [(0, "甲乙丙丁戊己"), (1, "乙丙丁戊己庚"), (2, "丙丁戊己庚辛")]),
        (8, 3, [(0, "甲乙丙丁戊己庚辛")]),
    ],
)
def test_configured_windows_keep_exact_offsets(
    settings: Settings, factory: Mock, size: int, overlap: int, expected: list[tuple[int, str]]
) -> None:
    body = "甲乙丙丁戊己庚辛"
    with open_embeddings(_configure_window(settings, size, overlap)) as model:
        assert model.split_document_with_offsets(body, prefix="标题\n") == expected
        factory.return_value.embed_documents.assert_not_called()


def test_long_prefix_limits_size_and_overlap(settings: Settings, factory: Mock) -> None:
    prefix = "题" * 506 + "\n"
    with open_embeddings(settings) as model:
        parts = model.split_document("甲乙丙丁戊", prefix=prefix)
        assert parts == ["甲乙丙", "乙丙丁", "丙丁戊"]
        factory.return_value.embed_documents.return_value = [_VECTOR] * 3
        model.embed_documents([prefix + part for part in parts])


def test_sentence_boundaries_shift_following_windows(settings: Settings, factory: Mock) -> None:
    body = "甲乙丙。丁戊己庚辛壬癸"
    with open_embeddings(_configure_window(settings, 6, 2)) as model:
        assert model.split_document_with_offsets(body, prefix="标题\n") == [
            (0, "甲乙丙。"),
            (2, "丙。丁戊己庚"),
            (6, "己庚辛壬癸"),
        ]


def test_split_keeps_wordpiece_continuations_with_their_word(
    settings: Settings, factory: Mock
) -> None:
    # xbcdef 分成 x 和 ##bcdef。若后半个词落在新段开头，会变成 5 个 token。
    tokens = ["[UNK]", "[CLS]", "[SEP]", "a", "x", "##bcdef", "b", "##c", "##d", "##e", "##f"]
    tokenizer = Tokenizer(models.WordPiece({token: i for i, token in enumerate(tokens)}))
    tokenizer.pre_tokenizer = pre_tokenizers.BertPreTokenizer()
    tokenizer.post_processor = processors.BertProcessing(("[SEP]", 2), ("[CLS]", 1))
    factory.return_value._client.tokenizer.backend_tokenizer = tokenizer
    factory.return_value.embed_documents.return_value = [_VECTOR, _VECTOR]
    body = "a " * 508 + "xbcdef" + " a" * 507
    with open_embeddings(_configure_window(settings, 512, 0)) as model:
        parts = model.split_document(body, prefix="a\n")
        assert "".join(parts) == body
        model.embed_documents(["a\n" + part for part in parts])
        assert len(parts) == 2 and "xbcdef" in parts[1]
        with pytest.raises(ValueError, match="完整单词"):
            model.split_document("xbcdef", prefix="a " * 509 + "\n")


def test_wordpiece_overlap_preserves_case_spaces_and_unknown_words(
    settings: Settings, factory: Mock
) -> None:
    tokenizer = Tokenizer(models.WordPiece({"[UNK]": 0, "a": 1, "x": 2, "##yz": 3}))
    tokenizer.normalizer = normalizers.BertNormalizer(lowercase=True)
    tokenizer.pre_tokenizer = pre_tokenizers.BertPreTokenizer()
    factory.return_value._client.tokenizer.backend_tokenizer = tokenizer
    body = "  A  XyZ a\nOther  xYZ  A  "
    with open_embeddings(_configure_window(settings, 4, 2)) as model:
        chunks = model.split_document_with_offsets(body, prefix="a\n")
        assert chunks == [(0, "  A  XyZ a"), (8, " a\nOther  xYZ"), (16, "  xYZ  A  ")]
        assert all(body[start : start + len(part)] == part for start, part in chunks)
        with pytest.raises(ValueError, match="缺少"):
            model.split_document("\x00", prefix="a\n")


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
            {"embedding": settings.embedding, "logging": {"level": "ERROR"}}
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


def test_model_logs_are_private_and_failures_logged_once(
    settings: Settings, factory: Mock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("test-embedding"), open_embeddings(settings) as model:
            model.embed_documents(["private-body"])
            model.embed_query("private-query")
            with pytest.raises(ValueError):
                model.embed_documents([" "])
            factory.return_value.embed_query.side_effect = OSError("private-error")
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
        assert output.count("ERROR") == 1
        assert output.count("查询嵌入失败") == 1 and "OSError" in output
        assert all("request_id=test-embedding" in s for s in output.splitlines() if " | " in s)
