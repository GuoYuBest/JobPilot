"""用虚构文段和模型检查开发角色的本机两阶段评分，不联网。"""

import math
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from workbench.retrieval import semantic_rank as ranking

_QUERY = "private-query"
_DOC = "src/private-doc.py"
_UNIT = [1.0, *([0.0] * 511)]


def _make_encoder() -> Mock:
    encoder = Mock()
    encoder.count_tokens.side_effect = len
    encoder.model.embed_query.return_value = _UNIT
    encoder.model.embed_documents.side_effect = lambda texts: [_UNIT for _ in texts]
    return encoder


def test_no_input_skips_both_models_and_blank_text_is_rejected() -> None:
    with (
        patch.object(ranking, "_load_encoder") as load,
        patch.object(ranking, "_LocalCrossEncoder") as cross,
        ranking.open_ranker() as ranker,
    ):
        for operation in (ranker.scores, ranker.rerank):
            assert operation("", []) == []
            for query, docs in (("", [_DOC]), (_QUERY, ["  "])):
                with pytest.raises(ValueError):
                    operation(query, docs)
        load.assert_not_called()
        cross.assert_not_called()


def test_cache_only_keeps_digests_and_vectors_and_preserves_order() -> None:
    encoder = _make_encoder()
    encoder.model.embed_documents.side_effect = [
        [_UNIT, [0.0, 1.0, *([0.0] * 510)]],
        [[-1.0, *([0.0] * 511)]],
        [_UNIT],
    ]
    with (
        patch.object(ranking, "_CACHE_SIZE", 2),
        patch.object(ranking, "_load_encoder", return_value=encoder) as load,
        patch.object(ranking, "_LocalCrossEncoder") as cross,
        patch.object(ranking, "log_event") as log,
        patch("backend.embedding.bge_embeddings.log_operation") as business,
        ranking.open_ranker() as ranker,
    ):
        assert ranker.scores(_QUERY, [_DOC, "b", _DOC]) == [1, 0, 1]
        assert ranker.scores(_QUERY, [_DOC, "c"]) == [1, -1]
        assert list(ranker._vectors) == [sha256(t.encode()).digest() for t in (_DOC, "c")]
        assert ranker.scores("another-query", ["b"]) == [1]
        assert encoder.model.embed_documents.call_args_list == [
            call([_DOC, "b"]),
            call(["c"]),
            call(["b"]),
        ]
        assert encoder.model.embed_query.call_count == 3
        load.assert_called_once()
        assert load.call_args.args[0].device == "cpu"
        cross.assert_not_called()
        business.assert_not_called()
        assert _QUERY not in str(log.call_args_list) and _DOC not in str(log.call_args_list)
        assert [entry.args[0] for entry in log.call_args_list] == [
            "semantic.loaded",
            "semantic.scored",
            "semantic.scored",
            "semantic.scored",
        ]
    assert not ranker._vectors and ranker._encoder is None
    with pytest.raises(RuntimeError, match="释放"):
        ranker.scores(_QUERY, [_DOC])


def test_concurrent_borrowers_share_lazy_models_until_last_exit() -> None:
    cross = Mock()
    cross.score.return_value = [0.7]
    with (
        patch.object(ranking, "_load_encoder", return_value=_make_encoder()) as load,
        patch.object(ranking, "_LocalCrossEncoder", return_value=cross) as reranker,
        ranking.open_ranker() as owner,
    ):

        def use_ranker(_: int) -> None:
            with ranking.open_ranker() as ranker:
                assert ranker is owner
                assert ranker.scores(_QUERY, [_DOC]) == [1.0]
                assert ranker.rerank(_QUERY, [_DOC]) == [0.7]

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(use_ranker, range(8)))
        load.assert_called_once()
        load.return_value.model.embed_documents.assert_called_once_with([_DOC])
        reranker.assert_called_once()
        assert owner._cross is cross
    assert owner._cross is None
    with ranking.open_ranker() as fresh:
        assert fresh is not owner
    with pytest.raises(RuntimeError, match="释放"):
        owner.rerank(_QUERY, [_DOC])


@pytest.mark.parametrize("bad", [[], [[1.0]], [[0.0] * 512], [[math.nan] * 512], [[2.0] * 512]])
def test_invalid_embeddings_are_not_cached(bad: list[list[float]]) -> None:
    encoder = _make_encoder()
    encoder.model.embed_documents.side_effect = [bad, [_UNIT]]
    with (
        patch.object(ranking, "_load_encoder", return_value=encoder),
        ranking.open_ranker() as ranker,
    ):
        with pytest.raises(RuntimeError, match="语义"):
            ranker.scores(_QUERY, [_DOC])
        assert not ranker._vectors
        assert ranker.scores(_QUERY, [_DOC]) == [1.0]


def test_bge_does_not_silently_truncate_query_or_document() -> None:
    encoder = _make_encoder()
    with (
        patch.object(ranking, "_load_encoder", return_value=encoder),
        ranking.open_ranker() as ranker,
    ):
        with pytest.raises(RuntimeError):
            ranker.scores("甲" * 512, [_DOC])
        with pytest.raises(RuntimeError):
            ranker.scores(_QUERY, [_DOC, "乙" * 513])
        encoder.model.embed_query.assert_not_called()
        encoder.model.embed_documents.assert_not_called()


def test_cross_encoder_is_local_cpu_only_and_validates_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    download = Mock(return_value="fake-snapshot")
    factory = Mock()
    model = factory.return_value
    model.device.type = "cpu"
    model.tokenizer.return_value = {"input_ids": [[1, 2], [3]]}
    model.predict.return_value.tolist.return_value = [0.9, 0.1]
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(snapshot_download=download))
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(CrossEncoder=factory))
    with (
        patch.object(ranking, "_load_encoder") as load,
        patch.object(ranking, "log_event") as log,
        ranking.open_ranker() as ranker,
    ):
        assert ranker.rerank(_QUERY, [_DOC, "b"]) == [0.9, 0.1]
        assert model.predict.call_args.args[0] == [(_QUERY, _DOC), (_QUERY, "b")]
        assert download.call_args.kwargs["revision"] == "2cfc18c9415c912f9d8155881c133215df768a70"
        assert download.call_args.kwargs["local_files_only"] is True
        assert factory.call_args.args == ("fake-snapshot",)
        options = factory.call_args.kwargs
        assert options["device"] == "cpu" and options["local_files_only"] is True
        assert options["trust_remote_code"] is False and options["model_kwargs"]["use_safetensors"]
        model.tokenizer.return_value = {"input_ids": [[1] * 513]}
        with pytest.raises(RuntimeError):
            ranker.rerank(_QUERY, [_DOC])
        model.predict.assert_called_once()
        load.assert_not_called()
        assert _QUERY not in str(log.call_args_list) and _DOC not in str(log.call_args_list)


@pytest.mark.parametrize("bad", [[], [math.nan], [math.inf], [True], [1.0, 2.0]])
def test_invalid_pair_scores_stop_rerank(bad: list[float]) -> None:
    with patch.object(ranking, "_LocalCrossEncoder") as cross, ranking.open_ranker() as ranker:
        cross.return_value.score.return_value = bad
        with pytest.raises(RuntimeError, match="精排"):
            ranker.rerank(_QUERY, [_DOC])


def test_model_failures_keep_raw_details_out_of_errors_and_logs() -> None:
    with (
        patch.object(ranking, "_load_encoder", side_effect=OSError(_DOC)),
        patch.object(ranking, "_LocalCrossEncoder", side_effect=OSError(_QUERY)),
        patch.object(ranking, "log_event") as log,
        ranking.open_ranker() as ranker,
    ):
        for operation in (ranker.scores, ranker.rerank):
            with pytest.raises(RuntimeError) as caught:
                operation(_QUERY, [_DOC])
            assert caught.value.__suppress_context__
            assert _QUERY not in str(caught.value) and _DOC not in str(caught.value)
        log.assert_not_called()
