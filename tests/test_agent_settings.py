"""使用隔离任务库区分配置保存、首次提交快照和历史任务回读。"""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from backend.config import DevelopmentSettings, DevelopmentSnapshot, use_development_snapshot
from backend.config.settings import ReasoningSettings
from workbench.models import codex_catalog, codex_workspace
from workbench.models.codex_catalog import effective_agent_model
from workbench.monitor.backend import monitor_api
from workbench.workflow import pilot_submissions, task_store
from workbench.workflow.agent_settings import (
    ROLE_IDS,
    RoleId,
    RoleSettings,
    get_task_agent_settings,
    read_agent_settings,
    save_agent_settings,
)
from workbench.workflow.pilot_submissions import read_pilot_submission, reserve_pilot_submission

_BASE = "http://127.0.0.1:8765"
_PATH = "/api/agent-settings"
_HEADERS = {"Origin": _BASE, "Sec-Fetch-Site": "same-origin"}
_OWNER = "a" * 32
_FIRST = "b" * 32
_SECOND = "c" * 32
_SUBMISSION = "d" * 32
_OTHER_SUBMISSION = "e" * 32
_MODEL = "fixture-codex"
_REQUEST = {"role": "pilot_manager", "revision": 0, "effort": "high", "expected_model": _MODEL}


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "tasks.sqlite3"
    monkeypatch.setattr(task_store, "_get_task_path", lambda: path)
    monkeypatch.setattr(
        "workbench.models.codex_catalog.effective_agent_model", lambda _role: _MODEL
    )
    monkeypatch.setattr("workbench.models.codex_catalog.resolve_codex_cli", lambda _: __file__)
    monkeypatch.setattr(
        "workbench.models.codex_catalog._catalog_options", lambda *_: ("low", "high")
    )
    monkeypatch.setattr(pilot_submissions, "require_pilot_host", lambda: None)
    monkeypatch.setenv("CODEX_THREAD_ID", _OWNER)
    return path


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, database: Path) -> Iterator[TestClient]:
    monkeypatch.setattr(monitor_api, "get_llm_log_directory", lambda _settings: tmp_path)
    with TestClient(monitor_api.create_app(), base_url=_BASE) as browser:
        yield browser


def test_snapshots_pin_revision_and_keep_historical_defaults(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = read_agent_settings()
    assert not database.exists()
    assert empty.revision == 0
    assert tuple(empty.roles) == ROLE_IDS
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _FIRST) is None
    changed = RoleSettings(effort="high", model=_MODEL)
    latest = save_agent_settings("pilot_manager", changed, revision=0)
    repeated = reserve_pilot_submission(_OWNER, _SUBMISSION, _SECOND)
    assert repeated is not None and repeated.task_id == _FIRST
    assert get_task_agent_settings(_FIRST) == empty
    assert get_task_agent_settings(_SECOND) is None
    assert reserve_pilot_submission(_OWNER, _OTHER_SUBMISSION, _SECOND) is None
    assert get_task_agent_settings(_SECOND) == latest
    assert latest.for_role("pilot_manager") == changed
    assert all(
        latest.for_role(role) == empty.for_role(role)
        for role in ROLE_IDS
        if role != "pilot_manager"
    )

    restored = save_agent_settings("pilot_manager", RoleSettings(), revision=1)
    assert restored.revision == 2 and restored.roles == empty.roles
    assert get_task_agent_settings(_SECOND) == latest
    # 模拟部署前已登记、但还没有角色设置快照的任务。
    with task_store.lock_task_store() as db:
        db.execute("DELETE FROM pilot_agent_settings WHERE task_id=?", (_FIRST,))
    previous = reserve_pilot_submission(_OWNER, _SUBMISSION, _FIRST)
    assert previous is not None and previous.task_id == _FIRST
    assert get_task_agent_settings(_FIRST) is None

    monkeypatch.setenv("CODEX_THREAD_ID", "f" * 32)
    with pytest.raises(PermissionError, match="原 Pilot 任务归属"):
        get_task_agent_settings(_SECOND)


@pytest.mark.parametrize("submit_while_waiting", [False, True])
def test_concurrent_save_cannot_freeze_an_unverified_revision(
    database: Path, monkeypatch: pytest.MonkeyPatch, submit_while_waiting: bool
) -> None:
    save_agent_settings("pilot", RoleSettings(effort="high", model=_MODEL), revision=0)
    checking = Event()
    release = Event()

    def options(role: str) -> tuple[str | None, tuple[str, ...]]:
        assert role == "pilot"
        checking.set()
        assert release.wait(timeout=10)
        return (_MODEL, ()) if submit_while_waiting else (_MODEL, ("high",))

    monkeypatch.setattr(codex_catalog, "agent_effort_options", options)
    with ThreadPoolExecutor(max_workers=2) as pool:
        submitted = pool.submit(reserve_pilot_submission, _OWNER, _SUBMISSION, _FIRST)
        try:
            assert checking.wait(timeout=8)
            # A separate writer must finish while the external catalog check is paused.
            saving = pool.submit(save_agent_settings, "pilot", RoleSettings(), revision=1)
            changed = saving.result(timeout=5)
            assert changed.revision == 2
            if submit_while_waiting:
                winner = pool.submit(reserve_pilot_submission, _OWNER, _SUBMISSION, _SECOND)
                assert winner.result(timeout=5) is None
        finally:
            release.set()
        if submit_while_waiting:
            duplicate = submitted.result(timeout=8)
            assert duplicate is not None and duplicate.task_id == _SECOND
            assert get_task_agent_settings(_SECOND) == changed
        else:
            with pytest.raises(task_store.TaskConflictError, match="提交期间已变化"):
                submitted.result(timeout=8)
            assert read_pilot_submission(_OWNER, _SUBMISSION) is None
            assert reserve_pilot_submission(_OWNER, _SUBMISSION, _SECOND) is None
            assert get_task_agent_settings(_SECOND) == changed
    assert get_task_agent_settings(_FIRST) is None


def test_legacy_snapshot_uses_default_reviewer_without_rewriting_record(database: Path) -> None:
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _FIRST) is None
    with task_store.lock_task_store() as db:
        row = db.execute(
            "SELECT snapshot FROM pilot_agent_settings WHERE task_id=?", (_FIRST,)
        ).fetchone()
        previous = json.loads(row[0])
        del previous["roles"]["pilot_reviewer"]
        previous_json = json.dumps(previous)
        db.execute(
            "UPDATE pilot_agent_settings SET snapshot=? WHERE task_id=?", (previous_json, _FIRST)
        )
    snapshot = get_task_agent_settings(_FIRST)
    assert snapshot is not None and snapshot.for_role("pilot_reviewer") == RoleSettings()
    with task_store.read_task_store() as db:
        assert db is not None
        assert db.execute(
            "SELECT snapshot FROM pilot_agent_settings WHERE task_id=?", (_FIRST,)
        ).fetchone() == (previous_json,)


def test_same_origin_role_settings_save_only_selected_role(
    client: TestClient, database: Path
) -> None:
    initial = client.get(_PATH, headers=_HEADERS)
    assert initial.status_code == 200 and initial.headers["Cache-Control"] == "no-store"
    assert initial.json()["capabilities"] == {
        role: {"model": _MODEL, "efforts": ["low", "high"]} for role in ROLE_IDS
    }
    assert set(initial.json()["roles"]) == set(ROLE_IDS)
    assert not database.exists()

    saved = client.post(_PATH, headers=_HEADERS, json=_REQUEST)
    expected = {"effort": "high", "model": _MODEL}
    assert saved.status_code == 200 and saved.json()["revision"] == 1
    assert saved.json()["roles"]["pilot_manager"] == expected
    assert saved.json()["roles"] == initial.json()["roles"] | {"pilot_manager": expected}
    assert client.get(_PATH, headers=_HEADERS).json() == saved.json()

    stale = client.post(_PATH, headers=_HEADERS, json=_REQUEST | {"effort": "low"})
    assert stale.status_code == 409
    assert client.get(_PATH, headers=_HEADERS).json() == saved.json()
    second = client.post(
        _PATH, headers=_HEADERS, json=_REQUEST | {"role": "pilot", "revision": 1, "effort": "low"}
    )
    assert second.status_code == 200 and second.json()["revision"] == 2
    assert second.json()["roles"]["pilot"] == {"effort": "low", "model": _MODEL}
    assert second.json()["roles"]["pilot_manager"] == expected
    reset = client.post(_PATH, headers=_HEADERS, json=_REQUEST | {"revision": 2, "effort": None})
    assert reset.status_code == 200 and reset.json()["revision"] == 3
    assert reset.json()["roles"]["pilot_manager"] == initial.json()["roles"]["pilot_manager"]
    reviewer = client.post(
        _PATH, headers=_HEADERS, json=_REQUEST | {"role": "pilot_reviewer", "revision": 3}
    )
    assert reviewer.status_code == 200
    assert reviewer.json()["roles"]["pilot_reviewer"] == expected
    assert client.get(_PATH, headers=_HEADERS).json() == reviewer.json()


def test_effective_model_and_supported_efforts_follow_each_role(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workbench.models import codex_catalog

    native_model = "fixture-native"
    pilot_model = "fixture-pilot"
    monkeypatch.setattr(codex_catalog, "effective_agent_model", effective_agent_model)
    monkeypatch.setattr(codex_catalog, "project_codex_model", lambda _: native_model)
    monkeypatch.setattr(codex_catalog, "resolve_codex_cli", lambda _: __file__)
    monkeypatch.setattr(
        codex_catalog,
        "_catalog_options",
        lambda _exe, model, _modified: ("high",) if model == pilot_model else ("low",),
    )
    settings = DevelopmentSettings(role_model=pilot_model)
    monkeypatch.setattr(codex_catalog, "get_development_settings", lambda: settings)

    before = client.get(_PATH, headers=_HEADERS).json()
    assert before["capabilities"]["pilot"] == {"model": pilot_model, "efforts": ["high"]}
    assert before["capabilities"]["pilot_manager"] == {"model": native_model, "efforts": ["low"]}
    assert (
        client.post(
            _PATH, headers=_HEADERS, json=_REQUEST | {"expected_model": native_model}
        ).status_code
        == 422
    )
    saved = client.post(
        _PATH,
        headers=_HEADERS,
        json=_REQUEST | {"role": "pilot", "expected_model": pilot_model},
    )
    assert saved.status_code == 200
    assert saved.json()["roles"]["pilot"] == {"effort": "high", "model": pilot_model}
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _FIRST) is None

    settings = DevelopmentSettings()
    assert client.get(_PATH, headers=_HEADERS).json()["capabilities"]["pilot"] == {
        "model": native_model,
        "efforts": ["low"],
    }
    with pytest.raises(ValueError, match="当前模型"):
        codex_catalog.require_agent_effort("pilot", pilot_model, "high")
    assert (
        client.post(
            _PATH,
            headers=_HEADERS,
            json=_REQUEST | {"role": "pilot", "revision": 1, "expected_model": pilot_model},
        ).status_code
        == 409
    )
    with pytest.raises(ValueError, match="pilot 推理设置不可用.*当前模型"):
        reserve_pilot_submission(_OWNER, _OTHER_SUBMISSION, _SECOND)
    original = get_task_agent_settings(_FIRST)
    assert original is not None
    assert read_pilot_submission(_OWNER, _OTHER_SUBMISSION) is None
    assert get_task_agent_settings(_SECOND) is None
    assert original.for_role("pilot") == RoleSettings(effort="high", model=pilot_model)
    reset = client.post(
        _PATH,
        headers=_HEADERS,
        json={"role": "pilot", "revision": 1, "effort": None},
    )
    assert reset.status_code == 200
    assert reserve_pilot_submission(_OWNER, "1" * 32, "2" * 32) is None
    updated = get_task_agent_settings("2" * 32)
    assert updated is not None and updated.for_role("pilot") == RoleSettings()


def test_native_role_definition_controls_available_efforts_and_frozen_model(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from workbench.models import codex_catalog

    role: RoleId = "pilot_manager"
    registration = tmp_path / ".codex" / "config.toml"
    registration.parent.mkdir()
    registration.write_text(
        '[agents.pilot_manager]\nconfig_file = "../custom-manager.toml"\n'
        '[agents.pilot_developer]\nconfig_file = "../default-developer.toml"\n',
        encoding="utf-8",
    )
    source = tmp_path / "custom-manager.toml"
    source.write_text('model = "fixture-manager"\n', encoding="utf-8")
    (tmp_path / "default-developer.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(codex_workspace, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(codex_catalog, "effective_agent_model", effective_agent_model)
    monkeypatch.setattr(codex_catalog, "project_codex_model", lambda _: _MODEL)
    monkeypatch.setattr(codex_catalog, "resolve_codex_cli", lambda _: __file__)
    monkeypatch.setattr(
        codex_catalog,
        "_catalog_options",
        lambda _exe, model, _modified: ("high",) if model == "fixture-manager" else ("low",),
    )

    capabilities = client.get(_PATH, headers=_HEADERS).json()["capabilities"]
    assert capabilities[role] == {"model": "fixture-manager", "efforts": ["high"]}
    assert capabilities["pilot_developer"] == {"model": _MODEL, "efforts": ["low"]}
    assert client.post(_PATH, headers=_HEADERS, json=_REQUEST).status_code == 409
    selection = _REQUEST | {"expected_model": "fixture-manager"}
    assert (
        client.post(_PATH, headers=_HEADERS, json=selection | {"effort": "low"}).status_code == 422
    )
    saved = client.post(_PATH, headers=_HEADERS, json=selection)
    assert saved.status_code == 200
    assert saved.json()["roles"][role] == {"model": "fixture-manager", "effort": "high"}
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _FIRST) is None
    frozen = get_task_agent_settings(_FIRST)
    assert frozen is not None
    assert frozen.for_role(role) == RoleSettings(model="fixture-manager", effort="high")

    replacement = tmp_path / "next-manager.toml"
    replacement.write_text('model = "fixture-manager-next"\n', encoding="utf-8")
    registration.write_text(
        '[agents.pilot_manager]\nconfig_file = "../next-manager.toml"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="当前模型"):
        codex_catalog.require_agent_effort(role, "fixture-manager", "high")
    with pytest.raises(ValueError, match="pilot_manager 推理设置不可用.*当前模型"):
        reserve_pilot_submission(_OWNER, _OTHER_SUBMISSION, _SECOND)
    assert read_pilot_submission(_OWNER, _OTHER_SUBMISSION) is None
    assert get_task_agent_settings(_FIRST) == frozen
    assert get_task_agent_settings(_SECOND) is None

    replacement.write_text("model = false\n", encoding="utf-8")
    updated = client.get(_PATH, headers=_HEADERS).json()["capabilities"]
    assert updated[role] == {"model": None, "efforts": []}

    registration.write_text("[agents.pilot_manager]\n", encoding="utf-8")
    updated = client.get(_PATH, headers=_HEADERS).json()["capabilities"]
    assert updated[role] == {"model": None, "efforts": []}


def test_native_inherited_project_model_is_saved_and_frozen(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from workbench.models import codex_catalog

    role: RoleId = "pilot_developer"
    inherited_model = "fixture-project"
    monkeypatch.setattr(codex_catalog, "effective_agent_model", effective_agent_model)
    monkeypatch.setattr(codex_catalog, "resolve_codex_cli", lambda _: __file__)
    monkeypatch.setattr(
        codex_catalog,
        "_catalog_options",
        lambda _exe, model, _modified: ("high",) if model == inherited_model else ("low",),
    )
    monkeypatch.setattr(
        codex_catalog,
        "project_codex_model",
        lambda _exe: inherited_model,
    )

    capabilities = client.get(_PATH, headers=_HEADERS).json()["capabilities"]
    assert capabilities[role] == {"model": inherited_model, "efforts": ["high"]}
    assert client.post(_PATH, headers=_HEADERS, json=_REQUEST | {"role": role}).status_code == 409
    selected = _REQUEST | {"role": role, "expected_model": inherited_model}
    assert client.post(_PATH, headers=_HEADERS, json=selected).status_code == 200
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _FIRST) is None
    frozen = get_task_agent_settings(_FIRST)
    assert frozen is not None
    assert frozen.for_role(role) == RoleSettings(model=inherited_model, effort="high")

    inherited_model = "fixture-next"
    with pytest.raises(ValueError, match="当前模型"):
        codex_catalog.require_agent_effort(role, "fixture-project", "high")
    with pytest.raises(ValueError, match="pilot_developer 推理设置不可用.*当前模型"):
        reserve_pilot_submission(_OWNER, _OTHER_SUBMISSION, _SECOND)
    assert read_pilot_submission(_OWNER, _OTHER_SUBMISSION) is None
    assert get_task_agent_settings(_FIRST) == frozen
    assert get_task_agent_settings(_SECOND) is None


def test_lowered_maximum_rejects_new_submission_without_changing_existing_snapshot(
    database: Path,
) -> None:
    snapshot = save_agent_settings("pilot", RoleSettings(effort="high", model=_MODEL), revision=0)
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _FIRST) is None
    settings = DevelopmentSettings(reasoning=ReasoningSettings(maximum="low"))
    with use_development_snapshot(DevelopmentSnapshot(development=settings, local_models=None)):
        with pytest.raises(task_store.TaskConflictError, match="超过当前上限"):
            reserve_pilot_submission(_OWNER, _OTHER_SUBMISSION, _SECOND)
        assert read_pilot_submission(_OWNER, _OTHER_SUBMISSION) is None
        assert get_task_agent_settings(_FIRST) == snapshot


def test_catalog_effort_removed_keeps_frozen_values_and_allows_recovery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert client.post(_PATH, headers=_HEADERS, json=_REQUEST).status_code == 200
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _FIRST) is None
    frozen = get_task_agent_settings(_FIRST)
    assert frozen is not None

    monkeypatch.setattr("workbench.models.codex_catalog._catalog_options", lambda *_: ("low",))
    current = client.get(_PATH, headers=_HEADERS).json()
    assert current["capabilities"]["pilot_manager"] == {"model": _MODEL, "efforts": ["low"]}
    assert current["roles"]["pilot_manager"] == {"model": _MODEL, "effort": "high"}
    with pytest.raises(ValueError, match="pilot_manager 推理设置不可用.*模型和策略支持"):
        reserve_pilot_submission(_OWNER, _OTHER_SUBMISSION, _SECOND)
    assert read_pilot_submission(_OWNER, _OTHER_SUBMISSION) is None
    assert get_task_agent_settings(_SECOND) is None
    repeated = reserve_pilot_submission(_OWNER, _SUBMISSION, _SECOND)
    assert repeated is not None and repeated.task_id == _FIRST
    assert get_task_agent_settings(_FIRST) == frozen

    selection = _REQUEST | {"revision": 1, "effort": "low"}
    assert client.post(_PATH, headers=_HEADERS, json=selection).status_code == 200
    assert reserve_pilot_submission(_OWNER, "1" * 32, "2" * 32) is None
    updated = get_task_agent_settings("2" * 32)
    assert updated is not None
    assert updated.for_role("pilot_manager") == RoleSettings(model=_MODEL, effort="low")


@pytest.mark.parametrize(
    ("override", "status"),
    [
        ({"role": "reviewer"}, 422),
        ({"effort": "medium"}, 422),
        ({"effort": "ultra"}, 422),
        ({"model": _MODEL}, 422),
        ({"can_execute": True}, 422),
        ({"revision": False}, 422),
        ({"supplement": "不支持的补充字段"}, 422),
    ],
)
def test_invalid_setting_keeps_persistent_contents_and_revision(
    client: TestClient, override: dict[str, object], status: int
) -> None:
    before = client.get(_PATH, headers=_HEADERS).json()
    response = client.post(_PATH, headers=_HEADERS, json=_REQUEST | override)
    assert response.status_code == status
    assert client.get(_PATH, headers=_HEADERS).json() == before


def test_json_body_size_limit(client: TestClient) -> None:
    encoded = json.dumps(_REQUEST).encode("utf-8")
    headers = _HEADERS | {"Content-Type": "application/json"}
    body = b" " * (32 * 1024 - len(encoded)) + encoded
    accepted = client.post(_PATH, headers=headers, content=body)
    assert accepted.status_code == 200
    assert accepted.json()["roles"]["pilot_manager"]["effort"] == "high"
    assert client.post(_PATH, headers=headers, content=body + b" ").status_code == 413
    assert client.get(_PATH, headers=_HEADERS).json() == accepted.json()


def test_reject_browser_origin_non_json_duplicate_fields_and_isolated_app(
    client: TestClient, tmp_path: Path, database: Path
) -> None:
    assert client.get(_PATH).status_code == 403
    assert client.get(_PATH + "?extra=1", headers=_HEADERS).status_code == 400
    assert (
        client.post(_PATH, headers={"Sec-Fetch-Site": "same-origin"}, json=_REQUEST).status_code
        == 403
    )
    foreign_headers = _HEADERS | {"Origin": "https://fixture.invalid"}
    assert client.post(_PATH, headers=foreign_headers, json=_REQUEST).status_code == 403
    assert client.post(_PATH, headers=_HEADERS, data={"role": "pilot"}).status_code == 415
    headers = _HEADERS | {"Content-Type": "application/json"}
    duplicate = json.dumps(_REQUEST)[:-1] + ', "effort": "low"}'
    assert client.post(_PATH, headers=headers, content=duplicate).status_code == 422

    with TestClient(monitor_api.create_app(log_directory=tmp_path), base_url=_BASE) as isolated:
        assert isolated.get(_PATH, headers=_HEADERS).status_code == 503
        assert isolated.post(_PATH, headers=_HEADERS, json=_REQUEST).status_code == 503
    assert not database.exists()


def test_unverified_catalog_still_permits_reset_to_default(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workbench.models import codex_catalog

    assert client.post(_PATH, headers=_HEADERS, json=_REQUEST).status_code == 200
    monkeypatch.setattr(codex_catalog, "agent_effort_options", lambda _role: (None, ()))
    current = _REQUEST | {"revision": 1}
    assert client.post(_PATH, headers=_HEADERS, json=current).status_code == 503
    saved = client.post(_PATH, headers=_HEADERS, json=current | {"effort": None})
    assert saved.status_code == 200 and saved.json()["revision"] == 2
    assert saved.json()["roles"]["pilot_manager"] == {
        "effort": None,
        "model": None,
    }
