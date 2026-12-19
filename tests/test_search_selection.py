"""从沙箱检索文本筛选文件，独立的点名段和坐标必须可回查。"""

from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from workbench.agents import Role
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools import agent_tools, search_delivery
from workbench.tools.retrieval_scope import public_task_scope
from workbench.tools.search_selection import parse_search
from workbench.tools.source_tools import _compact_matches, format_sections
from workbench.tools.tool_reply import ReadGap, decode_reply
from workbench.tools.tool_scope import ToolError

_A = "workbench/agents/first.py"
_B = "workbench/monitor/frontend/src/unit.tsx"
_C = "workbench/tools/other.py"
_FIRST = _compact_matches(
    "\n".join(
        (
            f"{_A}:4- # neighbor",
            f"{_A}:5:     def search(value: str):",
            f"{_A}:6-         return '[2 ok]'",
            f"{_A}:14: # another: match",
        )
    )
)
_SECOND = f"{_B}:38:     const privateText = '" + "x" * 2400 + "'"
_THIRD = f"{_C}:7:     print('third')"
_SEARCH = "\n".join((_FIRST, _SECOND, _THIRD))


@pytest.mark.parametrize("inspect", [False, True])
def test_select_search_files_without_sending_source_to_model(inspect: bool) -> None:
    tail = ["1: singled out\n2: [2 ok]", "second requested file\n"]
    text = format_sections([_SEARCH, *tail], has_search=True) if inspect else _SEARCH
    selection = parse_search("inspect_code" if inspect else "search_code", text)
    assert selection and selection.paths == (_A, _B, _C)
    assert selection.cards == [f"{_A} 命中 L5,L14", f"{_B} 命中 L38", f"{_C} 命中 L7"]
    assert "privateText" not in repr(selection)
    result = selection.render((3, 1))
    assert result
    filtered, gap = result
    prefix = "[1 truncated]\n" if inspect else ""
    assert filtered.startswith(prefix + _FIRST + "\n" + selection.cards[1] + "\n" + _THIRD)
    assert "privateText" not in filtered
    assert "… [truncated]" in filtered and "相同参数重调" in filtered
    if inspect:
        assert filtered.endswith(f"\n[2 ok]\n{tail[0]}\n[3 ok]\n{tail[1]}")
    assert gap == ReadGap(
        section=1,
        reason="search",
        total_chars=len(_SEARCH),
        returned_chars=len(_FIRST + "\n" + _THIRD),
    )
    other = selection.render((2, 3))
    assert other and _SECOND in other[0] and "neighbor" not in other[0]
    assert selection.cards[0] in other[0] and _THIRD in other[0]
    assert other[1].returned_chars == len(_SECOND + "\n" + _THIRD)
    for invalid in ((), (0,), (4,), (-1,), (True,), (1, 1), (1, 2, 3)):
        assert selection.render(invalid) is None


def test_search_length_and_file_count_boundaries() -> None:
    files = [f"workbench/tools/item_{i}.py:1: q" for i in range(9)]
    for count in (2, 8):
        text = "\n".join(files[:count]).ljust(2400)
        assert parse_search("search_code", text)
        assert not parse_search("search_code", text[:-1])
        assert not parse_search("inspect_code", f"[1 ok]\n{text[:-1]}\n[2 ok]\n{_SECOND}")
    assert not parse_search("search_code", "\n".join(files).ljust(2400))
    assert not parse_search("search_code", _SECOND)
    assert not parse_search("read_batch", _SEARCH)
    assert not parse_search("search_code", _SEARCH.ljust(6001))


def test_render_only_shortens_valid_picks() -> None:
    files = [f"workbench/tools/item_{i}.py:1: q" for i in range(6)]
    selection = parse_search("search_code", "\n".join(files).ljust(6000))
    assert selection
    assert selection.render((6,)) is None
    assert selection.render((1, 2, 3, 4)) is None
    assert selection.render((1, 2, 3))


@pytest.mark.parametrize(
    "prefix",
    [
        "tests/test_other.py:1: test",
        "workbench/agents/tests/a.py:1: test",
        "workbench/agents/hidden.py:1: hidden",
        "workbench/agents/secret.py:1: private",
        "workbench/agents/secrets.py:1: private",
        "workbench/agents/swe_eval.py:1: hidden",
        "workbench/monitor/frontend/src/client.test.ts:1: test",
        "workbench/agents/README.md:1: doc",
        "backend/config/settings.json:1: data",
        "workbench/agents/../x.py:1: traversal",
        f"{_A}:1: [redacted]",
        f"{_A}:1: api_key=sample",
        f"{_A}:1: … [truncated]",
        f"{_A}:1- neighbor",
        f"{_A}:1: first\n{_A}:2: repeated path",
        f"{_A}:1: first\n2: broken grouping",
        f"{_A}:\n1: not compact",
        f"{_A}:\n3- neighbor\n4- neighbor",
        f"{_A}:\n3: match\n2: unordered",
        f"{_A}:\n3: match\n3: repeated",
        f"{_A}:0: no line",
        f"{_A}:0001: no padding",
        f"{_A}:1: bad\r",
        f"{_A}:1: bad\0",
        f"{_A}:1:bad",
        f"{_A}:1: first\nmalformed",
    ],
)
def test_reject_untrusted_or_ambiguous_search_blocks(prefix: str) -> None:
    assert parse_search("search_code", prefix + "\n" + _SECOND) is None


@pytest.mark.parametrize(
    "tail",
    [
        "",
        "\n[2 ok]",
        "\n[2 ok]\n",
        "\n[2 empty]",
        "\n[2 truncated]\nsome",
        "\n[2 ok]\nbody\n[3 error=invalid_path]",
        "\n[2 ok]\nbody\n[3 truncated]\nsome",
        "\n[2 ok]\n[redacted]",
        "\n[2 ok]\nbody\n[2 ok]\nduplicate",
        "\n[2 ok]\nbody\n[4 ok]\nmissing",
        "\n[2 ok]\n[3 ok]\nempty section",
        "\n[2 ok]\nbody\n[3 ok]\n",
    ],
)
def test_inspect_needs_complete_unambiguous_sections(tail: str) -> None:
    assert parse_search("inspect_code", f"[1 ok]\n{_SEARCH}{tail}") is None


_TASK = "定位搜索函数"
_ROLE = Role.FRONTEND_DEVELOPER
_CALL: tuple[str, object] = ("search_code", {"query": "search"})


@pytest.mark.parametrize("answer", [(), (2,), (0,), (1, 1), (8,), RuntimeError("offline")])
def test_selection_failure_and_small_savings_preserve_original(
    tmp_path: Path, answer: object
) -> None:
    original = agent_tools._result(_SEARCH, name="search_code")
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch.object(search_delivery, "has_public_paths", return_value=True),
        patch.object(search_delivery, "select_candidates", side_effect=[answer]) as select,
        patch.object(search_delivery, "log_event") as log,
        patch.object(search_delivery, "record_skip") as skip,
    ):
        for role in (_ROLE, Role.PROJECT_MANAGER):
            replies = [original]
            search_delivery.filter_search_results(tmp_path, role, [_CALL], replies, Mock())
            assert replies[0] is original
        select.assert_called_once()
        skip.assert_called_once_with("search_limit", Role.PROJECT_MANAGER)
        assert "privateText" not in str(log.call_args_list) and _TASK not in str(log.call_args_list)


def test_unfiltered_evidence_and_identical_batch_entries(tmp_path: Path) -> None:
    original = agent_tools._result(_SEARCH, name="search_code")
    short = agent_tools._result(_FIRST, name="search_code")
    truncated = agent_tools._result(_SEARCH + "\n… [truncated]", name="search_code")
    error = agent_tools._result(error="invalid_arguments")
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch.object(search_delivery, "has_public_paths", return_value=True),
        patch.object(search_delivery, "select_candidates", return_value=(1,)) as select,
        patch.object(search_delivery, "record_skip") as skip,
    ):
        calls: list[tuple[str, object]] = [
            ("search_code", {"query": "search", key: True})
            for key in ("symbol", "auto_read", "paired")
        ]
        calls.extend((name, {}) for name in ("read_batch", "git_diff", "run_tests"))
        before = [original] * len(calls) + [short, truncated, error]
        calls.extend([_CALL] * 5)
        replies = [*before, original, original]
        search_delivery.filter_search_results(tmp_path, _ROLE, calls, replies, Mock())
        assert replies[:-2] == before and replies[-1] is original
        assert decode_reply("search_code", replies[-2]).truncated
        assert decode_reply("search_code", original).text == _SEARCH
        select.assert_called_once()
        assert skip.call_args_list == [
            *([call("search_mode", _ROLE)] * 3),
            call("search_short", _ROLE),
            call("search_gap", _ROLE),
            call("search_failed", _ROLE),
            call("search_limit", _ROLE),
        ]


@pytest.mark.parametrize(
    ("name", "text", "reason"),
    [
        ("inspect_code", format_sections([_FIRST, _SECOND], has_search=True), "search_short"),
        ("inspect_code", format_sections(["", _SECOND], has_search=True), "search_empty"),
        ("inspect_code", "[1 ok]\n" + _SEARCH, "search_format"),
        ("search_code", "", "search_empty"),
        ("search_code", _SECOND, "search_files"),
        ("search_code", _SEARCH + " [redacted]", "search_private"),
        ("search_code", _SEARCH.replace(_A, "tests/test_a.py"), "search_scope"),
    ],
)
def test_search_skip_classifies_search_segment_once(
    tmp_path: Path, name: str, text: str, reason: str
) -> None:
    original = agent_tools._result(text, name=name)
    replies = [original]
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch.object(search_delivery, "record_skip") as skip,
        patch.object(search_delivery, "has_public_paths", side_effect=AssertionError),
    ):
        search_delivery.filter_search_results(tmp_path, _ROLE, [(name, {})], replies, Mock())
        skip.assert_called_once_with(reason, _ROLE)
        assert replies[0] is original


@pytest.mark.parametrize(
    ("task", "reason"),
    [
        ("定位全部调用方", "search_all"),
        ("只查入口", "search_scope"),
        ("定位函数 api_key=sample", "search_private"),
        (_TASK, "search_scope"),
    ],
)
def test_search_batch_stops_without_examining_later_results(
    tmp_path: Path, task: str, reason: str
) -> None:
    original = agent_tools._result(_SEARCH, name="search_code")
    with (
        retrieval_session(task, "gemma_code"),
        patch.object(search_delivery, "record_skip") as skip,
        patch.object(search_delivery, "has_public_paths", return_value=False) as check,
        patch.object(search_delivery, "decode_reply", wraps=decode_reply) as decode,
        patch.object(search_delivery, "select_candidates", side_effect=AssertionError),
    ):
        calls = [_CALL, ("read_batch", {}), _CALL]
        search_delivery.filter_search_results(tmp_path, _ROLE, calls, [original] * 3, Mock())
        assert skip.call_args_list == [call(reason, _ROLE), call("search_batch", _ROLE)]
        assert check.call_count == int(task == _TASK)
        decode.assert_called_once()


def test_search_skips_only_for_enabled_unbound_requests(tmp_path: Path) -> None:
    original = agent_tools._result(_SEARCH, name="search_code")
    with (
        patch.object(search_delivery, "record_skip") as skip,
        patch.object(search_delivery, "decode_reply", side_effect=AssertionError),
    ):
        with retrieval_session(_TASK, "static"):
            search_delivery.filter_search_results(tmp_path, _ROLE, [_CALL], [original], Mock())
        with retrieval_session(_TASK, "gemma_code"):
            with public_task_scope(tmp_path, _TASK + _A, _TASK, (_A,)):
                search_delivery.filter_search_results(tmp_path, _ROLE, [_CALL], [original], Mock())
            skip.assert_not_called()
            search_delivery.filter_search_results(
                tmp_path, Role.TEST_ENGINEER, [_CALL], [original], Mock()
            )
        skip.assert_called_once_with("search_role", Role.TEST_ENGINEER)


def test_scope_checks_or_monitoring_failure_do_not_release_filtered_text(tmp_path: Path) -> None:
    original = agent_tools._result(_SEARCH, name="search_code")
    replies = [original]
    with (
        patch.object(search_delivery, "select_candidates", return_value=(1,)) as select,
        patch.object(search_delivery, "has_public_paths", return_value=True),
    ):
        for task in (
            "定位全部调用方",
            "定位函数 api_key=sample",
            "只查入口",
            "定位每个调用点",
            "查找并列全引用位置",
            "找出每一处匹配代码",
            "检查整个工作台并列出每处命中",
            "find each reference",
        ):
            with retrieval_session(task, "gemma_code"):
                search_delivery.filter_search_results(tmp_path, _ROLE, [_CALL], replies, Mock())
        with (
            retrieval_session(_TASK, "gemma_code"),
            public_task_scope(tmp_path, _TASK + _A, _TASK, (_A,)),
        ):
            search_delivery.filter_search_results(tmp_path, _ROLE, [_CALL], replies, Mock())
        with (
            retrieval_session(_TASK, "gemma_code"),
            patch.object(search_delivery, "has_public_paths", side_effect=ToolError("timeout")),
        ):
            search_delivery.filter_search_results(tmp_path, _ROLE, [_CALL], replies, Mock())
        select.assert_not_called()
        with (
            retrieval_session(_TASK, "gemma_code"),
            patch.object(search_delivery, "has_public_paths", return_value=True),
        ):
            for stop in ([RuntimeError("stop")], [None, RuntimeError("stop")]):
                with pytest.raises(RuntimeError, match="stop"):
                    search_delivery.filter_search_results(
                        tmp_path, _ROLE, [_CALL], replies, Mock(side_effect=stop)
                    )
        select.assert_called_once()
        assert replies[0] is original
