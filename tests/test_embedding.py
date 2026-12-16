from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import DEFAULT, Mock, patch

import pytest
import torch
from qdrant_client import QdrantClient
from tokenizers import Tokenizer, models, normalizers, pre_tokenizers, processors

from backend.config import LoggingSettings, Settings, load_settings
from backend.database import PointAlreadyExistsError, QdrantStore
from backend.embedding import BgeEmbeddings, open_embeddings
from backend.job_parser import parse_jobs
from backend.logger import configure_logging, request_context, shutdown_logging
from backend.parser import parse_html
from backend.retrieval import JobDocument, JobRetriever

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


def test_parsed_snapshot_reads_custom_window_from_file(tmp_path: Path, factory: Mock) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        '{"embedding":{"model":"BAAI/bge-small-zh-v1.5","dimension":512,'
        '"chunk_size":4,"chunk_overlap":2}}',
        encoding="utf-8",
    )
    parsed = parse_jobs(parse_html("<h1>交付</h1><p>职责：甲乙甲乙甲乙甲</p><p>要求：丙丁</p>"))
    inference = factory.return_value.embed_documents
    inference.return_value = [_VECTOR] * 4
    with closing(QdrantClient(":memory:")) as client, open_embeddings(load_settings(path)) as model:
        store = QdrantStore(client, "configured", 512, is_multivector=True)
        jobs = JobRetriever(store, model, model=_MODEL)
        assert jobs.add_parsed(parsed, snapshot_id=12) == 4
        record = store.get(12)
        assert record and record.payload
        assert record.payload["page_content"] == "交付\n岗位职责\n甲乙甲乙甲乙甲\n任职要求\n丙丁"
        chunks = record.payload["metadata"]["chunks"]
        assert [(c["start"], c["end"]) for c in chunks] == [(0, 4), (2, 6), (4, 7), (0, 2)]
        inference.assert_called_once_with(
            [
                "交付\n岗位职责\n甲乙甲乙",
                "交付\n岗位职责\n甲乙甲乙",
                "交付\n岗位职责\n甲乙甲",
                "交付\n任职要求\n丙丁",
            ]
        )


def test_parsed_snapshot_uses_one_point_and_best_chunk_per_job(
    settings: Settings, factory: Mock
) -> None:
    body = "测" * 1020 + "末段部署"
    source = "https://example.org/jobs/7"
    parsed = parse_jobs(
        parse_html(
            "<main><h1>交付</h1><p>职位编号：A07</p><p>城市：深圳</p><p>公司：甲公司</p>"
            "<p>薪资：面议</p><p>学历：本科</p><p>工作经验：5 年</p>"
            f"<h2>岗位职责</h2><p>{body}</p><h2>任职要求</h2><p>现场经验</p>"
            "<h2>福利待遇</h2><p>不参与检索</p></main>",
            source_url=source,
        )
    )

    def embed(texts: list[str]) -> list[list[float]]:
        return [
            _VECTOR if "末段部署" in text or "现场经验" in text else [0.0, 1.0] + [0.0] * 510
            for text in texts
        ]

    inference = factory.return_value.embed_documents
    inference.side_effect = embed
    with closing(QdrantClient(":memory:")) as client, open_embeddings(settings) as model:
        store = QdrantStore(client, "parsed", 512, is_multivector=True, default_limit=2)
        jobs = JobRetriever(store, model, model=_MODEL)
        assert jobs.search("查询") == []
        with patch.object(client, "upsert", wraps=client.upsert) as insert:
            assert jobs.add_parsed(parsed, snapshot_id=7) == 4
            insert.assert_called_once()
        inference.assert_called_once()
        texts = inference.call_args.args[0]
        prefix = "交付\n岗位职责\n"
        assert all(text.startswith(prefix) and len(text) <= 510 for text in texts[:-1])
        assert texts[:-1] == [prefix + body[start : start + 384] for start in (0, 336, 672)]
        assert texts[-1] == "交付\n任职要求\n现场经验"
        point = store.get(7)
        assert point and point.payload and point.vector == embed(texts)
        metadata = point.payload["metadata"]
        assert metadata["revision"] == model.REVISION and metadata["source_url"] == source
        assert metadata["job_id"] == "A07" and metadata["company"] == "甲公司"
        assert metadata["salary"] == "面议" and metadata["education"] == "本科"
        assert metadata["experience"] == "5 年" and "不参与检索" not in str(point.payload)
        assert metadata["chunks"][:-1] == [
            {
                "field": "responsibilities",
                "source": parsed.jobs[0].responsibilities.evidence[0].source,
                "start": start,
                "end": min(start + 384, len(body)),
            }
            for start in (0, 336, 672)
        ]
        assert metadata["chunks"][3]["field"] == "requirements"
        assert metadata["chunks"][3]["start"] == 0
        with pytest.raises(PointAlreadyExistsError):
            jobs.add_parsed(parsed, snapshot_id=7)
        assert store.get(7) == point
        jobs.add(JobDocument(id=8, title="另一个", city="深圳", description="其他岗位"))
        jobs.add(JobDocument(id=9, title="异地", city="上海", description="末段部署"))
        store.add(10, _VECTOR, {"metadata": {**metadata, "revision": "older"}})
        hits = jobs.search("末段部署", city="深圳")
        assert [job.id for job in hits] == [7, 8]
        assert hits[0].description == f"岗位职责\n{body}\n任职要求\n现场经验"
        assert str(hits[0].source_url) == source
        assert store.get(7) == point
        assert jobs.search("末段部署", city="深圳", score_threshold=0.9) == hits[:1]
        assert jobs.search("部署", city="杭州") == []


def test_parsed_list_requires_selection_and_excludes_conflicting_city(
    settings: Settings, factory: Mock
) -> None:
    result = parse_jobs(
        parse_html(
            '<script type="application/ld+json">['
            '{"@type":"JobPosting","title":"甲","responsibilities":"保密项目"},'
            '{"@type":"JobPosting","title":"乙","qualifications":"开发经验"}]</script>'
        )
    )
    conflict = parse_jobs(
        parse_html(
            '<script type="application/ld+json">{"@type":"JobPosting","title":"项目经理",'
            '"jobLocation":{"address":{"addressLocality":"深圳"}}}</script>'
            "<p>城市：上海</p><p>职责：项目验收</p>"
        )
    )
    with closing(QdrantClient(":memory:")) as client, open_embeddings(settings) as model:
        legacy = JobRetriever(QdrantStore(client, "legacy", 512), model, model=_MODEL)
        with pytest.raises(ValueError, match="多向量"):
            legacy.add_parsed(result, snapshot_id=1, job_index=1)
        store = QdrantStore(client, "parsed", 512, is_multivector=True)
        jobs = JobRetriever(store, model, model=_MODEL)
        for index in (None, True, -1, 2):
            with pytest.raises(ValueError, match="job_index"):
                jobs.add_parsed(result, snapshot_id=1, job_index=index)
        with pytest.raises(ValueError):
            jobs.add_parsed(result, snapshot_id=False, job_index=0)
        factory.return_value.embed_documents.assert_not_called()
        assert jobs.add_parsed(result, snapshot_id=1, job_index=1) == 1
        factory.return_value.embed_documents.assert_called_once_with(["乙\n任职要求\n开发经验"])
        point = store.get(1)
        assert point and point.payload and point.payload["metadata"]["job_index"] == 1
        assert "保密项目" not in str(point.payload)
        jobs.add_parsed(conflict, snapshot_id=2)
        point = store.get(2)
        assert point and point.payload and point.payload["metadata"]["conflicts"] == ["city"]
        assert jobs.search("查询", city="深圳") == []
        assert jobs.search("查询", city="上海") == []


@pytest.mark.parametrize(
    "html",
    [
        "<article>普通文章</article>",
        "<h1>工程师</h1><p>薪资：面议</p><p>电话：不得回退到全文</p>",
        "<p>职责：交付</p><p>要求：开发</p>",
        '<script type="application/ld+json">{"@type":"JobPosting","title":"甲",'
        '"responsibilities":"开发"}</script><p>岗位职责：驻场</p>',
    ],
)
def test_invalid_snapshot_never_embeds_or_writes(
    settings: Settings, factory: Mock, html: str
) -> None:
    with closing(QdrantClient(":memory:")) as client, open_embeddings(settings) as model:
        store = QdrantStore(client, "parsed", 512, is_multivector=True)
        jobs = JobRetriever(store, model, model=_MODEL)
        with pytest.raises(ValueError):
            jobs.add_parsed(parse_jobs(parse_html(html)), snapshot_id=5)
        factory.return_value.embed_documents.assert_not_called()
        assert store.get(5) is None


def test_parsed_failure_never_retries_or_logs_content(
    settings: Settings, factory: Mock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parsed = parse_jobs(parse_html("<h1>private</h1><p>职责：private-A</p><p>要求：private-B</p>"))
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with (
            request_context("test-chunks"),
            closing(QdrantClient(":memory:")) as client,
            open_embeddings(settings) as model,
        ):
            store = QdrantStore(client, "parsed", 512, is_multivector=True)
            jobs = JobRetriever(store, model, model=_MODEL)
            with pytest.raises(RuntimeError, match="输出无效"):
                jobs.add_parsed(parsed, snapshot_id=1)
            assert store.get(1) is None
            factory.return_value.embed_documents.return_value = [_VECTOR, _VECTOR]
            with (
                patch.object(client, "upsert", wraps=client.upsert) as write,
                patch.object(
                    client,
                    "retrieve",
                    wraps=client.retrieve,
                    side_effect=[DEFAULT, TimeoutError("private-db")],
                ),
                pytest.raises(TimeoutError),
            ):
                jobs.add_parsed(parsed, snapshot_id=1)
            write.assert_called_once()
            assert store.get(1) is not None
            assert len(jobs.search("private-query")) == 1
            factory.return_value.embed_query.side_effect = OSError("private-failure")
            with pytest.raises(RuntimeError):
                jobs.search("private-query")
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "private" not in output and "分段数=2" in output
        assert output.count("ERROR") == 3 and output.count("文档检索失败") == 1
        assert all("request_id=test-chunks" in s for s in output.splitlines() if " | " in s)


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
