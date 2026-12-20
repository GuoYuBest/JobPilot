import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

import backend.config as config
from backend.config import (
    DevelopmentContextSettings,
    DevelopmentLogSettings,
    DevelopmentSettings,
    GemmaStages,
    Settings,
    get_development_settings,
    load_settings,
)
from backend.config.settings import load_development_settings, load_local_models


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
    assert settings.embedding.device == "cuda"
    assert settings.embedding.dimension is None
    assert (settings.embedding.chunk_size, settings.embedding.chunk_overlap) == (384, 48)
    for model in (settings.embedding, settings.llm):
        assert model.model is None
        assert model.path is None
        assert model.base_url is None


@pytest.mark.parametrize(("size", "overlap"), [(1, 0), (32, 31), (384, 0)])
def test_read_embedding_window(tmp_path: Path, size: int, overlap: int) -> None:
    path = _write_settings(tmp_path, {"embedding": {"chunk_size": size, "chunk_overlap": overlap}})
    settings = load_settings(path)
    assert (settings.embedding.chunk_size, settings.embedding.chunk_overlap) == (size, overlap)


def test_windows_utf8_bom_preserves_relative_path_base(tmp_path: Path) -> None:
    source = tmp_path / "settings.json"
    source.write_text('{"qdrant":{"path":"向量库"}}', encoding="utf-8-sig")
    assert load_settings(source).qdrant.path == tmp_path / "向量库"


def test_development_defaults_are_disabled_for_old_configs(tmp_path: Path) -> None:
    source = _write_settings(
        tmp_path,
        {"llm": {"model": "business-model"}, "logging": {"level": "ERROR", "directory": "app"}},
    )
    settings = load_settings(source)
    assert settings.development == Settings().development == DevelopmentSettings()
    assert settings.development.logging == DevelopmentLogSettings(
        directory=None, level="INFO", backup_count=14
    )
    assert not settings.development.enabled
    assert not settings.development.auto_route
    assert settings.development.agent_provider == "codex"
    assert settings.development.project_retrieval == "rules"
    assert not settings.development.allow_writes
    assert settings.development.intent_model is None
    assert settings.development.role_model is None


@pytest.mark.parametrize("mode", ["static", "gemma_code"])
def test_static_project_retrieval(tmp_path: Path, mode: str) -> None:
    path = _write_settings(tmp_path, {"development": {"project_retrieval": mode}})
    assert load_settings(path).development.project_retrieval == mode


def test_development_uses_local_codex_defaults(tmp_path: Path) -> None:
    source = _write_settings(tmp_path, {"development": {"enabled": True, "allow_writes": True}})
    development = load_settings(source).development
    assert development.enabled and development.allow_writes
    assert not development.auto_route
    assert development.codex_executable == "codex"
    assert development.intent_model is None
    assert development.role_model is None
    assert development.timeout_seconds == 300
    assert development.execution_silence_warning_seconds == 300
    assert not development.context.enabled
    assert not development.context.should_summarize(32_001)


def test_repository_keeps_workbench_auto_route_off_during_development() -> None:
    assert not load_development_settings().auto_route


def test_assistance_uses_an_isolated_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = _write_settings(
        tmp_path,
        {
            "llm": {"model": "base:1b", "base_url": "http://127.0.0.1:11434"},
            "assistance": {"intent": None, "summary": "other:4b"},
            "logging": {"level": "invalid"},
        },
    )
    monkeypatch.setattr(config, "_active", None)
    monkeypatch.setattr(config, "_local_models", None)
    monkeypatch.setattr("backend.config.settings._DEFAULT_FILE", source)
    with patch.object(config, "load_local_models", wraps=load_local_models) as read:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: config.get_assist_llm("intent"), range(8)))
        assert read.call_count == 1
    assert all(result is results[0] and result.model == "base:1b" for result in results)
    assert config.get_assist_llm("summary").model == "other:4b"
    assert config.get_assist_llm("logs") is results[0]
    assert config._active is None


@pytest.mark.parametrize(
    "override",
    [
        {"role": "worker"},
        {"logs": "demo:cloud"},
        {"intent": "http://remote"},
        {"summary": "  "},
        {"examples": 1},
        {"retrieval": "a" * 161},
    ],
)
def test_invalid_assistant_model_is_rejected(override: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="assistance"):
        Settings.model_validate({"assistance": override})


def test_assistance_cannot_retarget_development_or_select_a_remote_host() -> None:
    settings = Settings.model_validate(
        {
            "llm": {"model": "base", "base_url": "http://example.invalid"},
            "assistance": {"intent": "gemma4:12b"},
        }
    )
    with pytest.raises(ValueError, match="llm.base_url"):
        settings.for_task("intent")
    with pytest.raises(ValueError):
        DevelopmentContextSettings.model_validate({"summary_provider": "unknown"})
    assert not settings.development.auto_route and settings.development.intent_model is None


def test_repository_development_context_budget() -> None:
    context = load_development_settings().context
    assert context == DevelopmentContextSettings(
        enabled=True,
        summary_provider="codex",
        budget_tokens=100_000,
        target_tokens=20_000,
        summary_max_tokens=3_000,
    )
    assert not context.should_summarize(99_999)
    assert not context.should_summarize(100_000)
    assert context.should_summarize(100_001)


def test_model_preferences_persist_and_update_new_calls_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_settings(
        tmp_path,
        {
            "development": {"enabled": True},
            "llm": {"model": "gemma4:12b", "base_url": "http://127.0.0.1:11434"},
            "assistance": {"summary": "custom:1b"},
            "jobs": {"path": "相对路径"},
        },
    )
    monkeypatch.setattr("backend.config.settings._DEFAULT_FILE", source)
    monkeypatch.setattr(config, "_active", None)
    monkeypatch.setattr(config, "_development", None)
    monkeypatch.setattr(config, "_local_models", None)
    before = config.read_model_preferences()
    original = config.get_development_settings()
    local = config.get_assist_llm("intent")
    monkeypatch.setattr(config, "_active", load_settings(source))
    assert before.agent_provider == "codex" and before.assistant_model == before.gemma_model
    switched = config.save_model_preferences(
        agent_provider="gemma",
        assistant_model=before.assistant_model,
        gemma_stages=GemmaStages.all_disabled(),
        revision=before.revision,
    )
    assert config.get_settings() == load_settings(source)
    assert config.get_settings().assistance.default_model is None
    assert config.get_assist_llm("intent") is local
    saved = config.save_model_preferences(
        agent_provider="gemma",
        assistant_model="demo:3b",
        gemma_stages=GemmaStages.all_disabled(),
        revision=switched.revision,
    )
    assert saved == config.read_model_preferences()
    assert saved.revision != before.revision
    assert original.agent_provider == "codex" and local.model == "gemma4:12b"
    assert get_development_settings().agent_provider == "gemma"
    assert get_development_settings() == load_development_settings()
    assert config.get_local_llm().model == "gemma4:12b"
    assert config.get_assist_llm("intent").model == "demo:3b"
    assert config.get_assist_llm("summary").model == "custom:1b"
    assert config.get_settings() == load_settings(source)
    assert json.loads(source.read_bytes())["jobs"]["path"] == "相对路径"
    with pytest.raises(config.ModelPreferencesConflictError):
        config.save_model_preferences(
            agent_provider="codex",
            assistant_model="demo:3b",
            gemma_stages=GemmaStages.all_disabled(),
            revision=before.revision,
        )
    with patch.object(Path, "replace", side_effect=PermissionError), pytest.raises(PermissionError):
        config.save_model_preferences(
            agent_provider="codex",
            assistant_model="demo:3b",
            gemma_stages=GemmaStages.all_disabled(),
            revision=saved.revision,
        )
    assert list(tmp_path.iterdir()) == [source]
    assert config.read_model_preferences() == saved
    assert get_development_settings().agent_provider == "gemma"


@pytest.mark.parametrize("mode", ["static", "rules", "hybrid"])
def test_retrieval_choice_updates_only_new_development_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    source = _write_settings(
        tmp_path,
        {
            "development": {"project_retrieval": mode, "reasoning": {"planning": "low"}},
            "llm": {"model": "base", "base_url": "http://127.0.0.1:11434"},
            "assistance": {"retrieval": "gemma4:12b"},
        },
    )
    monkeypatch.setattr("backend.config.settings._DEFAULT_FILE", source)
    monkeypatch.setattr(config, "_active", None)
    monkeypatch.setattr(config, "_development", None)
    monkeypatch.setattr(config, "_local_models", None)
    before = config.read_model_preferences()
    assert before.gemma_stages == GemmaStages.all_disabled()
    assert before.retrieval_override == "gemma4:12b"
    original = get_development_settings()
    monkeypatch.setattr(config, "_active", load_settings(source))

    def save_choice(revision: str, *, enabled: bool) -> config.ModelPreferences:
        return config.save_model_preferences(
            agent_provider="codex",
            assistant_model="demo:3b",
            gemma_stages=GemmaStages.all_enabled() if enabled else GemmaStages.all_disabled(),
            revision=revision,
        )

    changed = save_choice(before.revision, enabled=False)
    assert get_development_settings().project_retrieval == mode
    assert config.get_settings() == load_settings(source)
    unchanged = json.loads(source.read_bytes())
    enabled = save_choice(changed.revision, enabled=True)
    active = get_development_settings()
    assert active == original.model_copy(update={"project_retrieval": "gemma_code"})
    assert enabled.gemma_stages == GemmaStages.all_enabled()
    assert enabled == config.read_model_preferences()
    assert config.get_settings() == load_settings(source)
    assert active == config.get_settings().development
    assert config.get_assist_llm("retrieval").require_gemma() == "gemma4:12b"
    assert original.project_retrieval == mode
    assert not active.auto_route and active.agent_provider == "codex"
    with pytest.raises(config.ModelPreferencesConflictError):
        save_choice(changed.revision, enabled=False)
    with patch.object(Path, "replace", side_effect=PermissionError), pytest.raises(PermissionError):
        save_choice(enabled.revision, enabled=False)
    assert config.read_model_preferences() == enabled
    assert get_development_settings() is active
    disabled = save_choice(enabled.revision, enabled=False)
    assert disabled.gemma_stages == GemmaStages.all_disabled()
    assert disabled == config.read_model_preferences()
    assert active.project_retrieval == "gemma_code"
    assert get_development_settings().project_retrieval == "static"
    assert config.get_settings() == load_settings(source)
    unchanged["development"]["project_retrieval"] = "static"
    unchanged["development"]["gemma_stages"] = GemmaStages.all_disabled().model_dump()
    assert json.loads(source.read_bytes()) == unchanged


def test_stage_snapshots_round_trip_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_settings(
        tmp_path,
        {
            "development": {"project_retrieval": "gemma_code", "standard_tools": True},
            "assistance": {"default_model": "gemma4:12b", "summary": "gemma4:1b"},
        },
    )
    monkeypatch.setattr("backend.config.settings._DEFAULT_FILE", path)
    monkeypatch.setattr(config, "_development", None)
    monkeypatch.setattr(config, "_active", load_settings(path))
    monkeypatch.setattr(config, "_local_models", None)
    first = config.read_model_preferences()
    assert first.summary_override == "gemma4:1b" and first.gemma_stages == GemmaStages.all_enabled()
    current = first
    for selected in ("ahi", "c", "i", "", "abcdefghi"):
        flags = {key: key in selected for key in "abcdefghi"}
        stages = GemmaStages.model_validate(flags)
        old = config.get_development_settings()
        current = config.save_model_preferences(
            agent_provider="codex",
            assistant_model=first.assistant_model,
            gemma_stages=stages,
            revision=current.revision,
        )
        assert current.gemma_stages == stages and old.gemma_stages != stages
        assert current == config.read_model_preferences()
        active = config.get_development_settings()
        assert active == load_development_settings() == config.get_settings().development
        assert active.gemma_stages == stages and active.standard_tools
        assert active.project_retrieval == ("gemma_code" if selected else "static")
        assert json.loads(path.read_bytes())["development"]["gemma_stages"] == flags


def test_model_preferences_reject_unknown_provider_and_cloud() -> None:
    with pytest.raises(ValueError):
        DevelopmentSettings.model_validate({"agent_provider": "unknown"})
    with pytest.raises(ValueError):
        Settings.model_validate({"assistance": {"default_model": "demo:cloud"}})


def test_development_context_budget_threshold(tmp_path: Path) -> None:
    source = _write_settings(tmp_path, {"development": {"context": {"enabled": True}}})
    development = load_settings(source).development
    context = development.context
    assert context == DevelopmentContextSettings(
        enabled=True, budget_tokens=32_000, target_tokens=20_000, summary_max_tokens=3_000
    )
    assert not context.should_summarize(31_999)
    assert not context.should_summarize(32_000)
    assert context.should_summarize(32_001)
    assert not development.enabled and not development.allow_writes


@pytest.mark.parametrize("enabled", [False, True])
def test_development_context_custom_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    limits = {"enabled": enabled, "budget_tokens": 3, "target_tokens": 2, "summary_max_tokens": 1}
    source = _write_settings(tmp_path, {"development": {"context": limits}})
    monkeypatch.setattr("backend.config.settings._DEFAULT_FILE", source)
    context = load_development_settings().context
    assert context == load_settings(source).development.context
    assert context.model_dump() == {**limits, "summary_provider": "codex"}
    assert not context.should_summarize(3)
    assert context.should_summarize(4) is enabled


@pytest.mark.parametrize("field", ["budget_tokens", "target_tokens", "summary_max_tokens"])
@pytest.mark.parametrize("value", [0, -1, True, 1.0, "1", None])
def test_development_context_requires_positive_integers(field: str, value: object) -> None:
    with pytest.raises(ValueError, match=rf"development\.context\.{field}"):
        Settings.model_validate({"development": {"context": {field: value}}})


@pytest.mark.parametrize(
    "limits",
    [
        {"summary_max_tokens": 20_000},
        {"summary_max_tokens": 20_001},
        {"budget_tokens": 20_000},
        {"budget_tokens": 19_999},
    ],
)
def test_development_context_rejects_unordered_limits(limits: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="summary_max_tokens < target_tokens < budget_tokens"):
        DevelopmentContextSettings.model_validate(limits)


@pytest.mark.parametrize("current", [{}, {"execution_silence_warning_seconds": 20}])
def test_execution_timeout_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: dict[str, int]
) -> None:
    source = _write_settings(
        tmp_path, {"development": {**current, "execution_timeout_seconds": 900}}
    )
    monkeypatch.setattr("backend.config.settings._DEFAULT_FILE", source)
    with pytest.raises(ValueError, match=r"development\.execution_timeout_seconds"):
        load_development_settings()
    with pytest.raises(ValueError, match=r"development\.execution_timeout_seconds"):
        load_settings(source)


def test_development_startup_does_not_import_business_logging() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, backend.config; backend.config.get_development_settings(); "
            "print('backend.logger' in sys.modules)",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        check=True,
    )
    assert result.stdout.strip() == b"False" and not result.stderr


def test_development_settings_only_validate_own_section_and_share_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_settings(tmp_path, {"development": {"logging": {"unknown": "private"}}})
    monkeypatch.setattr(config, "_active", None)
    monkeypatch.setattr(config, "_development", None)
    monkeypatch.setattr("backend.config.settings._DEFAULT_FILE", source)
    with pytest.raises(ValueError) as error:
        get_development_settings()
    assert "private" not in str(error.value)
    _write_settings(
        tmp_path,
        {
            "logging": {"level": "invalid"},
            "development": {"logging": {"level": "DEBUG", "directory": "dev", "backup_count": 3}},
        },
    )
    with (
        patch.object(config, "load_development_settings", wraps=load_development_settings) as read,
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        results = list(pool.map(lambda _: get_development_settings(), range(12)))
    read.assert_called_once()
    assert all(result is results[0] for result in results)
    assert results[0].logging == DevelopmentLogSettings(
        directory=tmp_path / "dev", level="DEBUG", backup_count=3
    )
    assert config._active is None and list(tmp_path.iterdir()) == [source]


def test_development_reuses_existing_business_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(development=DevelopmentSettings(enabled=True))
    monkeypatch.setattr(config, "_active", settings)
    monkeypatch.setattr(config, "_development", None)
    assert get_development_settings() is settings.development


@pytest.mark.parametrize(
    "executable",
    ["codex.exe", r"C:\Program Files\Codex\codex.exe", "D:/工具/My Codex.exe", "/opt/bin/codex"],
)
def test_development_models_are_independent(tmp_path: Path, executable: str) -> None:
    data: dict[str, object] = {
        "llm": {"model": "business-model"},
        "development": {
            "enabled": True,
            "codex_executable": executable,
            "intent_model": "intent-1.0",
            "role_model": "role-2",
            "timeout_seconds": 45,
            "execution_silence_warning_seconds": 86_400,
        },
    }
    settings = load_settings(_write_settings(tmp_path, data))
    assert settings.llm.model == "business-model"
    assert settings.development.codex_executable == executable
    assert settings.development.intent_model == "intent-1.0"
    assert settings.development.role_model == "role-2"
    assert settings.development.timeout_seconds == 45
    assert settings.development.execution_silence_warning_seconds == 86_400
    assert not settings.development.allow_writes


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
        {"embedding": {"device": "auto"}},
        {"embedding": {"device": None}},
        {"embedding": {"device": True}},
        {"embedding": {"chunk_size": 0, "chunk_overlap": 0}},
        {"embedding": {"chunk_size": -1}},
        {"embedding": {"chunk_size": True, "chunk_overlap": 0}},
        {"embedding": {"chunk_size": 384.0}},
        {"embedding": {"chunk_size": "384"}},
        {"embedding": {"chunk_size": None}},
        {"embedding": {"chunk_overlap": -1}},
        {"embedding": {"chunk_overlap": False}},
        {"embedding": {"chunk_overlap": 1.5}},
        {"embedding": {"chunk_overlap": "48"}},
        {"embedding": {"chunk_overlap": None}},
        {"embedding": {"chunk_size": 48}},
        {"embedding": {"chunk_size": 4, "chunk_overlap": 5}},
        {"development": {"enabled": 1}},
        {"development": {"allow_writes": "false"}},
        {"development": {"auto_route": "true"}},
        {"development": {"project_retrieval": "remote"}},
        {"development": {"context": None}},
        {"development": {"context": {"enabled": 1}}},
        {"development": {"context": {"enabled": "false"}}},
        {"development": {"context": {"unknown": 1}}},
        {"development": {"codex_executable": "--help"}},
        {"development": {"codex_executable": "codex exec"}},
        {"development": {"codex_executable": "codex;echo"}},
        {"development": {"codex_executable": "codex.cmd"}},
        {"development": {"codex_executable": "D:/tools/codex.BAT"}},
        {"development": {"codex_executable": "C:/Program Files/codex.exe --help"}},
        {"development": {"codex_executable": "codex\x00.exe"}},
        {"development": {"intent_model": " --help"}},
        {"development": {"role_model": "codex --model other"}},
        {"development": {"timeout_seconds": 0}},
        {"development": {"timeout_seconds": 86_401}},
        {"development": {"timeout_seconds": True}},
        {"development": {"timeout_seconds": 1.5}},
        {"development": {"execution_silence_warning_seconds": 0}},
        {"development": {"execution_silence_warning_seconds": 86_401}},
        {"development": {"execution_silence_warning_seconds": True}},
        {"development": {"execution_silence_warning_seconds": 1.5}},
        {"development": {"logging": {"directory": "  "}}},
        {"development": {"logging": {"level": "TRACE"}}},
        {"development": {"logging": {"level": None}}},
        {"development": {"logging": {"backup_count": 0}}},
        {"development": {"logging": {"backup_count": True}}},
        {"development": {"logging": {"retention_days": 30}}},
        {"development": {"api_key": "unsupported"}},
        {"retrieval": {"topk": 3}},
        {"unknown": {}},
    ],
)
def test_reject_invalid_settings(tmp_path: Path, data: dict[str, object]) -> None:
    path = _write_settings(tmp_path, data)
    with pytest.raises(ValueError):
        load_settings(path)
