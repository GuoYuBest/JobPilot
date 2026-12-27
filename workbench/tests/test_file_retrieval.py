"""单个点名文件的混合召回。只模拟本机模型，不读真实仓库。"""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from workbench.agents import Role, role_agents
from workbench.context.project_context import ProjectContext
from workbench.context.source_context import build_source_context
from workbench.models import query_features
from workbench.retrieval import CodeRetriever, RetrievalRequest
from workbench.retrieval.code_search import code_guidance
from workbench.retrieval.project_ranking import retrieval_session
from workbench.retrieval.semantic_rank import SemanticRanker
from workbench.tools import retrieval_scope

_FILE = "workbench/context/ledger.py"
_OTHER = "workbench/context/orders.py"
_SOURCE = (
    'def preview(): "订单归档预览"\n'
    + "".join(f"def draft{i}(): pass\n" for i in range(9))
    + 'def settle():\n    """款项稽核"""\n    return "private-body"\n'
)
_TASK = f"在 {_FILE} 中找出负责核对订单归档的函数。"
_NO_HIT = f"查看 {_FILE} 的退款复核函数。"


def _scores(query: str, descriptions: list[str]) -> list[float]:
    # 词项首位在向量排序中垫底，进入候选须依赖独立的词项召回。
    return [0.9 if "settle" in row else 0.1 if "preview" in row else 0.3 for row in descriptions]


def _choose(prompt: object, text: str, *args: object) -> str:
    rows = json.loads(text)["candidates"]
    return json.dumps([row["id"] for row in rows if ":settle " in row["symbol"]])


@pytest.fixture
def scores(monkeypatch: pytest.MonkeyPatch) -> Mock:
    rank = Mock(side_effect=_scores)
    monkeypatch.setattr(SemanticRanker, "scores", rank)
    return rank


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Mock:
    invoke = Mock(side_effect=_choose)
    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    return invoke


def _request(task: str, *paths: str, enabled: bool = True) -> RetrievalRequest:
    return RetrievalRequest(role="backend_developer", scope=paths, task=task, use_gemma=enabled)


@pytest.mark.parametrize("task", [_TASK, _NO_HIT])
def test_recover_definition_outside_first_eight(task: str, scores: Mock, model: Mock) -> None:
    engine = CodeRetriever({_FILE: _SOURCE, _OTHER: "def foreign(): pass"})
    static = engine.retrieve(_request(task, _FILE, _OTHER, enabled=False))
    scores.assert_not_called()
    model.assert_not_called()
    if task == _TASK:
        assert [m.name for m in static.matches] == [f"{_FILE}:preview"]
    else:
        assert static.status == "ambiguous" and "truncated" in static.missing

    result = engine.retrieve(_request(task, _FILE, _OTHER))
    scores.assert_called_once()
    model.assert_called_once()
    assert result.model_calls == 1 and not result.model_failures
    assert [m.name for m in result.matches] == [f"{_FILE}:settle"]
    assert result.matches[0].line == 11
    query, texts = scores.call_args.args
    assert _FILE not in query and len(texts) == 11
    assert "foreign" not in str(texts) and "private-body" not in str(texts)
    prompt, data = model.call_args.args[:2]
    assert prompt is query_features._DEFINITION_PROMPT
    rows = json.loads(data)["candidates"]
    assert 2 <= len(rows) <= 8 and len({r["symbol"] for r in rows}) == len(rows)
    assert "foreign" not in data and "private-body" not in data and "款项稽核" not in data
    if task == _TASK:
        assert ":preview " in data


@pytest.mark.parametrize("rank", [1, 3])
def test_unique_strong_lexical_hit_supported_by_semantics_needs_no_gemma(
    rank: int, scores: Mock, model: Mock
) -> None:
    def supported(query: str, texts: list[str]) -> list[float]:
        higher = {f"draft{i}" for i in range(rank - 1)}
        return [
            0.8 if "preview" in t else 0.9 if any(n in t for n in higher) else 0.3 for t in texts
        ]

    scores.side_effect = supported
    engine = CodeRetriever({_FILE: _SOURCE})
    expected = engine.retrieve(_request(_TASK, _FILE, enabled=False))
    result = engine.retrieve(_request(_TASK, _FILE))
    assert [m.name for m in expected.matches] == [f"{_FILE}:preview"]
    assert (result.status, result.matches, result.missing) == (
        expected.status,
        expected.matches,
        expected.missing,
    )
    scores.assert_called_once()
    model.assert_not_called()
    assert result.model_calls == 0


@pytest.mark.parametrize(
    "target",
    [
        "查找 Foo 类",
        "查找 Foo 方法",
        "查找 Foo 函数",
        "查找 Foo 的定义",
        "查找类 Foo",
        "查找名为 Foo 的函数",
        "查找 `Foo` 函数",
        "核对 Foo 的方法",
        "定位 Foo",
    ],
)
def test_mention_in_body_cannot_replace_missing_name(
    target: str, scores: Mock, model: Mock
) -> None:
    engine = CodeRetriever({_FILE: _SOURCE + "def demo(): return Foo()\n"})
    task = f"在 {_FILE} 中{target}"
    engine.retrieve(_request(task, _FILE))
    scores.assert_not_called()
    model.assert_not_called()


def test_domain_name_in_description_allows_hybrid_search(scores: Mock, model: Mock) -> None:
    source = _SOURCE.replace("订单归档预览", "Git 状态预览").replace("款项稽核", "项目路径校验")
    engine = CodeRetriever({_FILE: source})
    task = f"在 {_FILE} 中查找核对受信 Git 仓库根目录的函数"
    result = engine.retrieve(_request(task, _FILE))
    scores.assert_called_once()
    model.assert_called_once()
    assert [m.name for m in result.matches] == [f"{_FILE}:settle"]


@pytest.mark.parametrize(
    "task",
    [
        f"定位 {_FILE} 的 settle 函数",
        f"定位 {_FILE} 的 missing_total 函数",
        f"核对 {_FILE} 的 Missing.settle 方法",
        f"定位 {_FILE} 的 missing 函数",
        f"查看 {_FILE} 和 {_OTHER} 的退款复核函数",
        f"查看 {_FILE} 的 GET /api/payments 接口",
        f"查看 {_FILE} 的所有函数",
        f"查看 {_FILE} 的退款函数，排除归档逻辑",
        f"查看 {_FILE} 的退款函数，禁止读取源码",
        f"查看 {_FILE} 的退款函数，password=example",
    ],
)
def test_explicit_or_restricted_tasks_do_not_expand(task: str, scores: Mock, model: Mock) -> None:
    engine = CodeRetriever({_FILE: _SOURCE})
    engine.retrieve(_request(task, _FILE))
    scores.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize(
    "extra",
    [
        "def preview(): pass\n",
        'def extra(): "api_key=example"\n',
        "def " + "f" * 151 + "(): pass\n",
        "".join(f"def extra{i}(): pass\n" for i in range(54)),
    ],
)
def test_unsafe_or_oversized_pool_is_skipped(extra: str, scores: Mock, model: Mock) -> None:
    engine = CodeRetriever({_FILE: _SOURCE + extra})
    engine.retrieve(_request(_NO_HIT, _FILE))
    scores.assert_not_called()
    model.assert_not_called()


def test_true_ambiguity_cannot_be_resolved_by_semantic_search(scores: Mock, model: Mock) -> None:
    pair = "class A:\n    def resolve(self): pass\nclass B:\n    def resolve(self): pass\n"
    engine = CodeRetriever({_FILE: _SOURCE + pair})
    task = f"定位 {_FILE} 中负责退款的 resolve 方法"
    result = engine.retrieve(_request(task, _FILE))
    assert result.status == "ambiguous" and len(result.matches) == 2
    scores.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize("task", [_TASK, _NO_HIT])
@pytest.mark.parametrize("failure", ["encoder", "scores", "invalid", "unavailable", "empty"])
def test_preserve_static_on_failure_but_respect_empty_choice(
    task: str, failure: str, scores: Mock, model: Mock
) -> None:
    engine = CodeRetriever({_FILE: _SOURCE})
    static = engine.retrieve(_request(task, _FILE, enabled=False))
    if failure == "encoder":
        scores.side_effect = RuntimeError("private-error")
    elif failure == "scores":
        scores.side_effect = lambda query, texts: [0.5]
    elif failure == "unavailable":
        model.side_effect = RuntimeError("private-error")
    else:
        model.side_effect = None
        model.return_value = "[]" if failure == "empty" else "[1,99]"
    result = engine.retrieve(_request(task, _FILE))
    scores.assert_called_once()
    assert model.call_count == result.model_calls == int(failure not in ("encoder", "scores"))
    assert result.model_failures == int(failure in ("invalid", "unavailable"))
    if failure == "empty":
        assert result.status == "not_found" and result.needs_codex and not result.matches
    else:
        assert (result.status, result.matches, result.missing) == (
            static.status,
            static.matches,
            static.missing,
        )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    file = tmp_path / _FILE
    file.parent.mkdir(parents=True)
    file.write_text(_SOURCE, encoding="utf8")
    (tmp_path / "AGENTS.md").write_text("虚构规则", encoding="utf8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--", _FILE], cwd=tmp_path, check=True)
    return tmp_path


def _hint(root: Path, phase: str) -> str:
    return code_guidance(root, phase, expand=retrieval_scope.expand_file_candidates) or ""


@pytest.mark.parametrize("entry", ["repository", "hint"])
@pytest.mark.parametrize(
    ("question", "body"),
    [
        ("Foo 这个类的定义", "return Foo()"),
        ("Foo 是否有定义", "return Foo()"),
        ("Foo 是否有定义", '"""调用 Foo 创建实例。"""\n    return Foo()'),
    ],
)
def test_definition_query_skips_semantic_search_for_references(
    entry: str, question: str, body: str, repo: Path, scores: Mock, model: Mock
) -> None:
    task = f"在 {_FILE} 中核对 {question}"
    source = _SOURCE + f"def demo():\n    {body}\n"
    if entry == "repository":
        CodeRetriever({_FILE: source}).retrieve(_request(task, _FILE))
    else:
        (repo / _FILE).write_text(source, encoding="utf8")
        with retrieval_session(task, "gemma_code"):
            _hint(repo, "document")
    scores.assert_not_called()


def test_readonly_pilot_does_not_use_the_named_file_callback(
    repo: Path, scores: Mock, model: Mock
) -> None:
    observer = BaseCallbackHandler()
    fake = FakeListChatModel(responses=["完成"], callbacks=[observer])
    pilot = role_agents._create_role_agent(Role.PILOT, fake)
    with (
        patch.object(observer, "on_chat_model_start") as started,
        retrieval_session(_TASK, "gemma_code"),
    ):
        role_agents.invoke_role(
            pilot,
            text=_TASK,
            history=[],
            material=None,
            context=ProjectContext(root=repo, workbench=True),
            request_id="a" * 32,
            phase=None,
            execution_role=None,
        )
        [[system, *_]] = started.call_args.args[1]
        assert (
            f"{_FILE}:settle L11-13" not in system.content and "private-body" not in system.content
        )
    scores.assert_not_called()
    model.assert_not_called()


def test_presearch_recovers_when_no_early_hint(repo: Path, scores: Mock, model: Mock) -> None:
    with retrieval_session(_NO_HIT, "gemma_code"):
        assert not _hint(repo, "document")
        for phase, role in [("document", Role.PROJECT_MANAGER), ("test", Role.TEST_ENGINEER)]:
            result = retrieval_scope.discover_code(repo, phase, role)
            assert any(m.name == f"{_FILE}:settle" for m in result.rows)
    scores.assert_called_once()
    model.assert_called_once()


def test_named_hint_and_presearch_share_one_selection(
    repo: Path, scores: Mock, model: Mock
) -> None:
    with retrieval_session(_TASK, "gemma_code"):
        for phase, role in [("document", Role.PROJECT_MANAGER), ("test", Role.TEST_ENGINEER)]:
            hint = _hint(repo, phase)
            assert "本机定位建议" in hint and f"{_FILE}:settle L11-13" in hint
            assert build_source_context(repo, phase, role=role)
        (repo / _FILE).write_text(_SOURCE.replace("settle", "credit"), encoding="utf8")
        updated = _hint(repo, "repair")
        assert "静态定位" in updated and "settle" not in updated
    scores.assert_called_once()
    model.assert_called_once()
    assert model.call_args.args[0] is query_features._DEFINITION_PROMPT


def test_named_hint_skips_public_tasks_and_untracked_paths(
    repo: Path, scores: Mock, model: Mock
) -> None:
    with retrieval_session(_TASK, "static"):
        assert "静态定位" in _hint(repo, "document")
    with (
        retrieval_scope.public_task_scope(repo, _TASK, "核对订单归档", (_FILE,)),
        retrieval_session(_TASK, "gemma_code"),
    ):
        assert "静态定位" in _hint(repo, "document")
    (repo / _OTHER).write_text(_SOURCE, encoding="utf8")
    with retrieval_session(_TASK.replace(_FILE, _OTHER), "gemma_code"):
        assert not _hint(repo, "task")
    with retrieval_session(f"{_TASK} 另核对 {_OTHER}", "gemma_code"):
        _hint(repo, "task")
    scores.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize("filename", ["test_settlement.py", "settlement_test.py"])
def test_named_hint_skips_semantic_search_for_test_files(
    repo: Path, filename: str, scores: Mock, model: Mock
) -> None:
    path = f"workbench/context/{filename}"
    subprocess.run(["git", "mv", "--", _FILE, path], cwd=repo, check=True)
    with retrieval_session(_TASK.replace(_FILE, path), "gemma_code"):
        assert path in _hint(repo, "document")
    scores.assert_not_called()


@pytest.mark.parametrize("failure", ["encoder", "invalid", "empty"])
def test_named_hint_preserves_static_on_failure_or_empty(
    repo: Path, failure: str, scores: Mock, model: Mock
) -> None:
    if failure == "encoder":
        scores.side_effect = RuntimeError("private-error")
    else:
        model.side_effect = None
        model.return_value = "[]" if failure == "empty" else "[1,99]"
    with retrieval_session(_TASK, "static"):
        expected = _hint(repo, "document")
        assert "静态定位" in expected
    with retrieval_session(_TASK, "gemma_code"):
        for phase in ("document", "task"):
            assert _hint(repo, phase) == expected
    scores.assert_called_once()
    assert model.call_count == int(failure != "encoder")
