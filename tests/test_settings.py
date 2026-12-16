import json
from pathlib import Path

import pytest

from backend.config import load_settings


def _write_settings(directory: Path, data: dict[str, object]) -> Path:
    path = directory / "settings.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_unset_settings_stay_empty(tmp_path: Path) -> None:
    data: dict[str, object] = {
        "qdrant": {"path": None, "url": None},
        "retrieval": {"top_k": None},
        "embedding": {"model": None, "dimension": None},
    }
    settings = load_settings(_write_settings(tmp_path, data))
    assert settings.qdrant.path is None
    assert settings.qdrant.url is None
    assert settings.qdrant.collection is None
    assert settings.crawler.sites == ()
    assert settings.retrieval.top_k is None
    assert settings.embedding.dimension is None
    for model in (settings.embedding, settings.llm):
        assert model.model is None
        assert model.path is None
        assert model.base_url is None


def test_windows_utf8_bom_preserves_relative_path_base(tmp_path: Path) -> None:
    source = tmp_path / "settings.json"
    source.write_text('{"qdrant":{"path":"向量库"}}', encoding="utf-8-sig")
    assert load_settings(source).qdrant.path == tmp_path / "向量库"


def test_load_settings_resolves_local_paths_without_creating_them(tmp_path: Path) -> None:
    sites = ["https://jobs.example.org/openings", "https://careers.example.org/jobs"]
    data: dict[str, object] = {
        "qdrant": {"path": "data/vectors", "collection": "jobs"},
        "crawler": {"sites": sites},
        "retrieval": {"top_k": 7},
        "embedding": {"model": "测试向量模型", "path": "models/embedding", "dimension": 32},
        "llm": {"model": "测试语言模型", "path": "models/llm"},
    }
    path = _write_settings(tmp_path, data)
    settings = load_settings(str(path))
    assert settings.qdrant.path == tmp_path / "data" / "vectors"
    assert settings.qdrant.collection == "jobs"
    assert list(map(str, settings.crawler.sites)) == sites
    assert settings.retrieval.top_k == 7
    assert settings.embedding.model == "测试向量模型"
    assert settings.embedding.path == tmp_path / "models" / "embedding"
    assert settings.embedding.dimension == 32
    assert settings.llm.model == "测试语言模型"
    assert settings.llm.path == tmp_path / "models" / "llm"
    assert list(tmp_path.iterdir()) == [path]


def test_read_service_urls(tmp_path: Path) -> None:
    data: dict[str, object] = {
        "qdrant": {"url": "https://vectors.example.org/"},
        "embedding": {"base_url": "http://127.0.0.1:9000/embed"},
        "llm": {"base_url": "http://127.0.0.1:9001/v1"},
    }
    settings = load_settings(_write_settings(tmp_path, data))
    assert str(settings.qdrant.url) == "https://vectors.example.org/"
    assert str(settings.embedding.base_url) == "http://127.0.0.1:9000/embed"
    assert str(settings.llm.base_url) == "http://127.0.0.1:9001/v1"


@pytest.mark.parametrize(
    "data",
    [
        {"qdrant": {"path": "local", "url": "http://localhost:6333"}},
        {"qdrant": {"path": "  "}},
        {"qdrant": {"collection": "../wrong"}},
        {"qdrant": {"url": "not-a-url"}},
        {"qdrant": {"url": "https://example-user@example.org/"}},
        {"crawler": {"sites": ["ftp://jobs.example.org"]}},
        {"llm": {"base_url": "invalid"}},
        {"retrieval": {"top_k": 0}},
        {"retrieval": {"top_k": True}},
        {"retrieval": {"top_k": 1.5}},
        {"embedding": {"dimension": -1}},
        {"embedding": {"dimension": True}},
        {"embedding": {"dimension": 2.5}},
        {"retrieval": {"topk": 3}},
        {"unknown": {}},
    ],
)
def test_reject_invalid_settings(tmp_path: Path, data: dict[str, object]) -> None:
    path = _write_settings(tmp_path, data)
    with pytest.raises(ValueError):
        load_settings(path)
