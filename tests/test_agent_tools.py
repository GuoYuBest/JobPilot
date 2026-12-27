"""动态工具从注册到隔离执行的边界。"""

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from workbench.agents import ROUTABLE_ROLES, Role
from workbench.logger.tool_names import TOOL_SUBTYPES
from workbench.tools import agent_tools, check_tools, tool_cache, tool_scope
from workbench.tools.agent_tools import (
    _execute,
    _result,
    call_tool,
    fork_tool_hint,
    fork_tool_specs,
    resolve_fork_tool,
    tool_specs,
)
from workbench.tools.tool_reply import decode_reply, parse_replies
from workbench.tools.tool_scope import ToolError, list_sources, source_scope


def _contents(result: dict[str, Any]) -> dict[str, Any]:
    (block,) = result["contentItems"]
    assert block["type"] == "inputText"
    data: dict[str, Any] = json.loads(block["text"])
    assert result["success"] is (data["status"] != "error")
    return data


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "sample.py").write_text("class Visible:\n    pass\n", encoding="utf8")
    return tmp_path


def test_redaction_before_reading_or_truncating(repo: Path) -> None:
    marker = "-----BEGIN " + "PRIVATE KEY-----"
    value = marker + "\nFAKE_VALUE\n"
    assert "FAKE_VALUE" not in str(_result("+ " + value))
    assert "FAKE_VALUE" not in str(_result('8: EXAMPLE_API_KEY = "FAKE_VALUE"'))
    (repo / "fixture.txt").write_text(value, encoding="utf8")
    response = _execute(repo, False, "read_lines", dict(path="fixture.txt", start=2, end=2))
    assert _contents(response)["error"] == "access_denied"


def test_tools_available_only_with_their_contract() -> None:
    for can_write in (False, True):
        namespace: dict[str, Any] = tool_specs(can_write)[0]
        assert namespace["name"] == "jobpilot" and namespace["type"] == "namespace"
        # 全量前端验证还须有当前请求中绑定的计划项，无角色时不能注册。
        expected = set(TOOL_SUBTYPES) - {"verify_frontend"}
        if not can_write:
            expected -= {"run_tests", "run_lint", "type_check", "verify_python"}
        assert {t["name"] for t in namespace["tools"]} == expected
        for tool in namespace["tools"]:
            schema = tool["inputSchema"]
            assert "root" not in schema["properties"]
            assert not schema["additionalProperties"]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("run_tests", {"path": "tests/test_demo.py"}),
        ("run_lint", {"path": "sample.py"}),
        ("type_check", {"path": "sample.py"}),
        ("shell", {}),
        ("read_file", {"path": "sample.py", "root": "outside"}),
        ("read_lines", {"path": "sample.py", "start": True, "end": 4}),
        ("search_code", {"query": "a" * 513}),
        ("search_code", {"query": ["a"] * 9}),
        ("search_code", {"query": "a", "context_lines": True}),
        ("search_code", {"query": "a", "path": "sample.py", "paired": True}),
        ("search_code", {"query": ["a"], "path": ["a", "b"], "paired": True}),
        ("search_code", {"query": "a", "whole_word": 1}),
        ("search_code", {"query": "a", "symbol": True, "whole_word": True}),
        ("inspect_code", {"query": ["a"], "paired": True, "items": ["sample.py"]}),
        ("git_diff", {"include_status": 1}),
        ("run_tests", {"path": ["tests/test_demo.py"]}),
        ("read_batch", {"items": []}),
        ("inspect_code", {"query": "x", "items": []}),
        ("inspect_code", {"query": "x", "items": ["sample.py"] * 8}),
        ("inspect_code", {"query": "x", "items": ["sample.py"], "snapshots": {}}),
        ("read_batch", {"items": ["x" * 513]}),
    ],
)
def test_denied_requests_never_start_sandbox(
    repo: Path, name: str, args: dict[str, object]
) -> None:
    with patch("subprocess.run") as process:
        error = _contents(call_tool("codex", repo, False, name, args))
        assert error["error"] in ("access_denied", "invalid_arguments")
        process.assert_not_called()


def test_invalid_verification_batches_do_not_start_a_sandbox(repo: Path) -> None:
    with patch.object(agent_tools, "_sandbox") as sandbox:
        for name in ("run_tests", "type_check", "run_lint"):
            for paths in ([], ["sample.py"] * 9, ["sample.py", 1]):
                reply = call_tool("codex", repo, True, name, {"path": paths})
                assert _contents(reply)["error"] == "invalid_arguments"
        sandbox.assert_not_called()


def test_symbol_search_shares_permissions_but_not_literal_cache(repo: Path) -> None:
    query = {"query": "Visible", "path": "sample.py"}
    with patch.object(agent_tools, "_sandbox", side_effect=_worker), tool_cache.tool_session():
        literal = _contents(call_tool("codex", repo, False, "search_code", query))
        symbol = _contents(call_tool("codex", repo, False, "search_code", dict(query, symbol=True)))
        assert literal["text"] == "sample.py:1: class Visible:"
        assert "sample.py:Visible L1-2" in symbol["text"]
        assert len(tool_cache.current_cache() or {}) == 2
    for params in ({"query": ["Visible"]}, {"context_lines": 1}, {"symbol": 1}):
        args = {**query, "symbol": True, **params}
        assert _contents(_execute(repo, False, "search_code", args))["error"] == "invalid_arguments"


def test_pinned_worker_profile_and_no_leaked_arguments(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    with patch("subprocess.run") as run:
        run.return_value.stdout = json.dumps([{"reply": _result("safe")}]).encode()
        for tool, path, profile in (
            ("read_file", "sample.py", ":read-only"),
            ("run_tests", "tests/test_private.py", ":workspace"),
        ):
            assert _contents(call_tool("codex", repo, True, tool, {"path": path}))["text"] == "safe"
            cmd = run.call_args.args[0]
            assert cmd[1] == "sandbox" and cmd[cmd.index("-P") + 1] == profile
            assert "sandbox_workspace_write.network_access=false" in cmd
            assert path not in str(cmd) and run.call_args.kwargs["cwd"] == repo
            assert "OPENAI_API_KEY" not in run.call_args.kwargs["env"]
        run.side_effect = subprocess.TimeoutExpired("private", 1)
        assert _contents(call_tool("codex", repo, True, "git_status", {}))["error"] == "timeout"


@pytest.mark.parametrize("can_write", [False, True])
def test_role_contracts_share_ordered_prefix_without_widening_access(can_write: bool) -> None:
    shared = ["search_files", "search_code", "inspect_code", "read_batch", "git_status"]
    diff = [*shared, "git_diff", "check_diff"]
    python = [*diff, "run_tests", "run_lint", "type_check", "verify_python"] if can_write else diff
    expected = {
        Role.PROJECT_MANAGER: [*shared, "find_symbol"],
        Role.BACKEND_DEVELOPER: [*python, "find_references"],
        Role.FRONTEND_DEVELOPER: [*diff, "check_path"],
        Role.TEST_ENGINEER: python,
        Role.CODE_REVIEWER: [*diff, "find_references"],
    }
    # 同名工具的说明、参数、字段顺序都必须一致，仅比较字典相等无法发现顺序漂移。
    definitions: dict[str, str] = {}
    for role in ROUTABLE_ROLES:
        namespace: dict[str, Any] = tool_specs(can_write, role)[0]
        assert [spec["name"] for spec in namespace["tools"]] == expected[role]
        assert [
            spec["name"] for spec in namespace["tools"] if not spec.get("deferLoading")
        ] == shared
        for spec in namespace["tools"]:
            assert spec.get("deferLoading", False) is (spec["name"] not in shared)
            serialized = json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
            assert definitions.setdefault(spec["name"], serialized) == serialized


def test_fork_parent_only_registers_common_reads_and_role_action() -> None:
    namespace: dict[str, Any] = fork_tool_specs()[0]
    assert namespace["name"] == "jobpilot"
    *common, action = namespace["tools"]
    descriptions = {spec["name"]: spec["description"] for spec in common}
    assert "禁用续读编号" in descriptions["inspect_code"]
    for name in ("inspect_code", "read_batch"):
        assert "文件#完整标题" in descriptions[name] and "文件:符号" in descriptions[name]
    assert 'items=["编号"]' in descriptions["read_batch"]
    assert "next_reads[].id" in descriptions["read_batch"]
    assert action["name"] == "role_action" and not action.get("deferLoading")
    schema = action["inputSchema"]
    assert set(schema["required"]) == {"action", "args"}
    assert not schema["additionalProperties"] and "$defs" not in schema
    args = schema["properties"]["args"]
    assert not args["additionalProperties"]
    assert set(args["properties"]) == {"path", "symbol", "include_status", "tests"}
    for role in ROUTABLE_ROLES:
        original: dict[str, Any] = tool_specs(False, role)[0]
        assert common == [tool for tool in original["tools"] if not tool.get("deferLoading")]


@pytest.mark.parametrize("can_write", [False, True])
@pytest.mark.parametrize("role", ROUTABLE_ROLES)
def test_fork_routes_only_current_role_actions(role: Role, can_write: bool) -> None:
    namespace: dict[str, Any] = tool_specs(can_write, role)[0]
    allowed = {tool["name"] for tool in namespace["tools"]}
    hint = fork_tool_hint(role, can_write)
    assert "role_action(" in hint
    assert "page_start" not in hint and "page_digest" not in hint
    assert ("path 仅单文件字符串" in hint) == ("git_diff" in allowed)
    samples: dict[str, dict[str, object]] = {
        "find_symbol": {"symbol": "Visible", "path": ["src", "tests"]},
        "find_references": {"symbol": "Visible", "path": "sample.py"},
        "git_diff": {"include_status": True},
        "check_diff": {},
        "check_path": {"path": "sample.py"},
        "run_tests": {"path": ["tests/test_sample.py"]},
        "run_lint": {"path": "sample.py"},
        "verify_python": {"path": "sample.py", "tests": ["tests/test_sample.py"]},
        "type_check": {"path": ["sample.py"]},
    }
    for name, args in samples.items():
        request = {"action": name, "args": args}
        assert (name in hint) == (name in allowed)
        with pytest.raises(ValueError):
            resolve_fork_tool(name, args, allowed)
        if name in allowed:
            assert resolve_fork_tool("role_action", request, allowed) == (name, args)
            agent_tools._validate(name, args, can_write)
        else:
            with pytest.raises(ValueError):
                resolve_fork_tool("role_action", request, allowed)
    for name in allowed - samples.keys():
        assert resolve_fork_tool(name, {}, allowed) == (name, {})
        with pytest.raises(ValueError):
            resolve_fork_tool("role_action", {"action": name, "args": {}}, allowed)


def test_fork_rejects_malformed_or_unregistered_action() -> None:
    allowed = {"git_diff", "role_action", "read_file", "unknown"}
    for invalid in (
        {},
        {"action": "git_diff"},
        {"action": "git_diff", "args": None},
        {"action": "git_diff", "args": {"include_status": 1}},
        {"action": "git_diff", "args": {"path": [1]}},
        {"action": "git_diff", "args": {"path": "x" * 513}},
        {"action": "git_diff", "args": {"root": "other"}},
        {"action": "git_diff", "args": {}, "role": "backend_developer"},
        {"action": "role_action", "args": {}},
        {"action": "read_file", "args": {}},
        {"action": "unknown", "args": {}},
    ):
        with pytest.raises(ValueError):
            resolve_fork_tool("role_action", invalid, allowed)
    with pytest.raises(ValueError):
        resolve_fork_tool("git_status", {}, allowed)


def test_fork_keeps_underlying_argument_and_write_gates(repo: Path) -> None:
    with patch.object(agent_tools, "_sandbox") as sandbox:
        for action, args, writable in [
            ("git_diff", {"path": ["sample.py"]}, True),
            ("run_tests", {"path": "tests/test_sample.py"}, False),
            ("run_lint", {"path": ["sample.py"] * 9}, True),
            ("find_references", {"symbol": "Visible"}, True),
        ]:
            name, values = resolve_fork_tool(
                "role_action", {"action": action, "args": args}, {action}
            )
            reply = call_tool("codex", repo, writable, name, values)
            assert _contents(reply)["error"] == (
                "invalid_arguments" if writable else "access_denied"
            )
        sandbox.assert_not_called()


def _worker(
    executable: str, root: Path, verify: bool, jobs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    assert not verify
    return agent_tools._run_jobs(root, verify, jobs)


def test_long_batch_preserves_partial_errors_and_verified_replay(repo: Path) -> None:
    content = "示例" * 3500
    (repo / "notes.txt").write_text(content, encoding="utf8")
    jobs = [
        {"name": "read_batch", "arguments": {"items": ["notes.txt"]}},
        {"name": "inspect_code", "arguments": {"query": "Visible", "items": ["notes.txt"]}},
        {"name": "read_batch", "arguments": {"items": ["notes.txt", "notes.txt:2-2"]}},
    ]
    raw = json.dumps(_worker("mock", repo, False, jobs), ensure_ascii=False).encode()
    results = parse_replies(raw, jobs, cacheable=agent_tools._CACHEABLE)
    assert results[0]["parts"]["lengths"] == [len(content)]
    for job, result in zip(jobs, results, strict=True):
        body = decode_reply(str(job["name"]), result["reply"])
        assert not body.truncated and content in body.text
    assert not results[2]["reply"]["success"]
    with tool_cache.tool_session(), patch.object(agent_tools, "_sandbox", side_effect=_worker):
        for item in ("notes.txt", "notes.txt:1-1"):
            result = call_tool("mock", repo, False, "read_batch", {"items": [item]})
            assert decode_reply("read_batch", result).text.endswith(content)
        assert tool_cache.read_counts() == (1, 2)


@pytest.mark.parametrize("symbol", [False, True])
def test_search_supports_six_thousand_characters_for_both_modes(repo: Path, symbol: bool) -> None:
    (repo / "sample.py").write_text("def marker():\n" + "    marker()\n" * 500, encoding="utf8")
    result = _execute(repo, False, "search_code", dict(query="marker", symbol=symbol))
    body = decode_reply("search_code", result)
    assert body.truncated and 5900 <= len(body.text) <= 6000


def test_scoped_inspection_covers_two_searches_and_a_read_in_one_call(repo: Path) -> None:
    (repo / "api.py").write_text("check()\n" * 500 + "return Run()\n", encoding="utf8")
    (repo / "cases.py").write_text("Run()\n" * 500 + "check()\n", encoding="utf8")
    items = ["sample.py:Visible"]
    args = dict(query=["Run", "check"], path=["api.py", "cases.py"], items=items)
    broad = _contents(_execute(repo, False, "inspect_code", args))
    assert broad["truncated"] and "501: check()" not in broad["text"]
    first = _contents(
        _execute(repo, False, "inspect_code", dict(query="Run", path="api.py", items=items))
    )
    second = _contents(_execute(repo, False, "search_code", dict(query="check", path="cases.py")))
    combined = _contents(_execute(repo, False, "inspect_code", dict(args, paired=True)))
    assert not combined["truncated"]
    assert combined["text"] == first["text"].replace("\n[2 ok]", f"\n{second['text']}\n[2 ok]")
    assert "api.py:501: return Run()" in combined["text"]
    assert "cases.py:501: check()" in combined["text"] and "class Visible:" in combined["text"]


@pytest.mark.parametrize("lines", [3, 120])
def test_search_keeps_line_numbers_and_redacts_before_return(repo: Path, lines: int) -> None:
    name = "long_source_name_for_callers.py"
    (repo / name).write_text("Run()\n" * lines + "api_key = 'Run'\nend: Run()\n", encoding="utf8")
    for tool, extra in (("search_code", {}), ("inspect_code", {"items": ["sample.py"]})):
        data = _contents(_execute(repo, False, tool, dict(query="Run", path=name, **extra)))
        assert not data["truncated"] and data["text"].count(name) == 1
        assert f"{lines}: Run()\n[redacted]\n{lines + 2}: end: Run()" in data["text"]
    hidden = "bearer example.py"
    (repo / hidden).write_text("Run()\n" * (lines * 2), encoding="utf8")
    data = _contents(_execute(repo, False, "search_code", dict(query="Run", path=hidden)))
    assert set(data["text"].splitlines()) == {"[redacted]"}


def test_inspect_code_checks_both_inputs_and_redacts_before_reuse(repo: Path) -> None:
    other = repo / "other.py"
    other.write_text("demo = 1\napi_key='FAKE_VALUE'\n", encoding="utf8")
    args = {"query": "Visible", "path": "sample.py", "items": ["other.py"]}
    with (
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as sandbox,
        tool_cache.tool_session(),
    ):
        first = call_tool("codex", repo, False, "inspect_code", args)
        sandbox.assert_called_once()
        assert len(sandbox.call_args.args[-1]) == 1
        text = _contents(first)["text"]
        assert "Visible" in text and "demo = 1" in text and "FAKE_VALUE" not in text
        assert call_tool("codex", repo, False, "inspect_code", args) is first
        other.write_text("demo = 2", encoding="utf8")
        second = call_tool("codex", repo, False, "inspect_code", args)
        assert "demo = 2" in _contents(second)["text"]
        (repo / "sample.py").write_text("other = 3", encoding="utf8")
        third = call_tool("codex", repo, False, "inspect_code", args)
        assert _contents(third)["text"].startswith("[1 empty]")
        assert "Visible" not in str(third)


def test_inspect_code_keeps_read_when_search_cannot_decode(repo: Path) -> None:
    (repo / "bad.txt").write_bytes(b"private\xff")
    args = {"query": "missing", "path": "bad.txt", "items": ["sample.py:Visible"]}
    result = _contents(_execute(repo, False, "inspect_code", args))
    assert result["error"] == "read_failed"
    assert result["text"].startswith("[1 error=read_failed]\n[2 ok]\n1: class Visible:")
    assert "private" not in str(result)


def test_batch_never_references_redacted_lines_and_keeps_partial_failure(repo: Path) -> None:
    (repo / "private_example.py").write_text("api_key = 'fictional'\n", encoding="utf8")
    items = ["private_example.py:1-1"] * 2 + ["missing.py"]
    data = _contents(_execute(repo, False, "read_batch", {"items": items}))
    assert data["error"] == "not_found" and not data["truncated"]
    assert data["text"] == "[1 ok]\n[redacted]\n[2 ok]\n[redacted]\n[3 error=not_found]"


def test_batch_deduplicates_but_preserves_errors_and_order(repo: Path) -> None:
    read = ("read_batch", {"items": [r".\sample.py:Visible", "sample.py:1-1"]})
    with (
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as worker,
        tool_cache.tool_session(),
    ):
        results = agent_tools.call_read_batch(
            "codex",
            repo,
            [
                read,
                ("run_tests", {}),
                ("read_batch", {"items": ["sample.py", "missing.py"]}),
                ("search_code", {"query": ["Visible", "pass"], "path": [".", "*.py"]}),
                read,
            ],
        )
        worker.assert_called_once()
        assert len(worker.call_args.args[-1]) == 3
        first, denied, partial, search, last = map(_contents, results)
        assert first == last and first["text"].count("class Visible") == 1
        assert first["text"].endswith("[2 ok]\nL1-1 见[1]")
        assert denied["error"] == "access_denied"
        assert partial["error"] == "not_found" and "class Visible" in partial["text"]
        assert search["text"].count("class Visible") == 1
        assert len(tool_cache.current_cache() or {}) == 2


def test_reuse_rechecks_content_manifest_and_session(repo: Path) -> None:
    def read() -> str:
        reply = call_tool("codex", repo, False, "read_batch", {"items": ["sample.py"]})
        return str(_contents(reply)["text"])

    with (
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as worker,
        patch.object(agent_tools, "log_event") as log,
        tool_cache.tool_session(),
    ):
        assert "Visible" in read() and "Visible" in read()
        assert "stamp" in worker.call_args.args[-1][0]
        assert "Visible" not in str(worker.call_args)
        (repo / "sample.py").write_text("class Changed:\n    pass\n", encoding="utf8")
        assert "Changed" in read()
        (repo / "new.py").touch()
        assert "Changed" in read()
        with tool_cache.tool_session():
            assert "Changed" in read()
            assert "stamp" not in worker.call_args.args[-1][0]
        assert "Changed" in read()
        # 新增无关文件后，显式单文件请求仍能由只读沙箱复核原文。
        assert sum(c.args[0] == "retrieval.reused" for c in log.call_args_list) == 3
        assert "Visible" not in str(log.call_args_list)
        (repo / "alias.py").hardlink_to(repo / "sample.py")
        assert "Changed" not in read()
        assert not tool_cache.current_cache()
    assert tool_cache.current_cache() is None


@pytest.mark.parametrize(("name", "field"), [("search_code", "query"), ("find_symbol", "symbol")])
def test_cached_search_rechecks_previously_empty_glob(repo: Path, name: str, field: str) -> None:
    args = {field: "Visible", "path": ["sample.py", "backup*.py"]}
    hidden = repo / ".hidden"
    hidden.write_text("not visible", encoding="utf8")
    with patch.object(agent_tools, "_sandbox", side_effect=_worker), tool_cache.tool_session():
        assert _contents(call_tool("codex", repo, False, name, args))["status"] == "ok"
        assert tool_cache.current_cache()
        (repo / "backup-copy.py").hardlink_to(hidden)
        assert list_sources(repo) == ["sample.py"]
        assert _contents(call_tool("codex", repo, False, name, args))["error"] == "access_denied"
        assert not tool_cache.current_cache()


def test_lock_search_is_explicit_projected_and_never_cached(repo: Path) -> None:
    lock = repo / "uv.lock"
    lock.write_text(
        '[[package]]\nname = "visible-lib"\nversion = "1.2.3"\n'
        'source = { registry = "https://private.invalid/" }\n',
        encoding="utf8",
    )
    subprocess.run(["git", "add", "--", "uv.lock"], cwd=repo, check=True)
    args = {
        "query": ["visible-lib", "Visible", "private"],
        "path": [r".\uv.lock", "sample.py"],
        "context_lines": 2,
    }
    with patch.object(agent_tools, "_sandbox", side_effect=_worker), tool_cache.tool_session():

        def search() -> str:
            reply = call_tool("codex", repo, False, "search_code", args)
            assert reply["success"]
            return str(_contents(reply)["text"])

        result = search()
        assert "1.2.3" in result and "private" not in result and "class Visible" in result
        assert not tool_cache.current_cache()
        lock.write_text('[[package]]\nname = "visible-lib"\nversion = "1.2.4"\n', encoding="utf8")
        assert "1.2.4" in search()
        scoped = dict(query=["Visible", "visible-lib"], path=["sample.py", "uv.lock"], paired=True)
        paired = _contents(call_tool("codex", repo, False, "search_code", scoped))["text"]
        assert "1.2.4" in paired and "class Visible" in paired and "private" not in paired
        assert not tool_cache.current_cache()
        assert "uv.lock" not in list_sources(repo)
        assert not _execute(repo, False, "read_file", {"path": "uv.lock"})["success"]
        assert not _execute(repo, False, "read_batch", {"items": ["uv.lock"]})["success"]
        assert (
            _contents(_execute(repo, False, "search_code", {"query": "visible-lib"}))["status"]
            == "empty"
        )


def test_worker_short_response_is_not_retried(repo: Path) -> None:
    with patch("subprocess.run") as run:
        run.return_value.stdout = b"[]"
        replies = agent_tools.call_read_batch("codex", repo, [("git_status", {}), ("git_diff", {})])
        assert [_contents(r)["error"] for r in replies] == ["internal_error"] * 2
        run.assert_called_once()


def test_worker_cannot_claim_reuse_without_a_matching_stamp(repo: Path) -> None:
    with patch("subprocess.run") as run:
        run.return_value.stdout = json.dumps([{"reused": True, "reply": _result("bad")}]).encode()
        assert (
            _contents(call_tool("codex", repo, False, "git_status", {}))["error"]
            == "internal_error"
        )
        run.assert_called_once()


def test_tool_scope_redaction_no_match_and_change(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read(path: str) -> dict[str, Any]:
        return _contents(_execute(repo, False, "read_file", {"path": path}))

    assert _contents(_execute(repo, False, "check_path", {"path": "sample.py"}))["status"] == "ok"
    assert (
        _contents(_execute(repo, False, "search_code", {"query": "completely absent"}))["status"]
        == "empty"
    )
    assert read("missing.py")["error"] == "not_found"
    for path in (
        "../outside.py",
        "C:/outside.py",
        ".env",
        "output/x.txt",
        "workbench/evaluation/swe_checks.py.txt",
        "backend/config/settings.json",
        ".git/HEAD",
    ):
        assert read(path)["error"] == "invalid_path"
    (repo / "other.txt").write_text("password = 'fake-value'\n" + "a" * 5000, encoding="utf8")
    data = read("other.txt")
    assert data["truncated"] and len(data["text"]) == 4000 and "fake-value" not in data["text"]
    with source_scope():
        assert "sample.py" in list_sources(repo)
        (repo / "link.py").hardlink_to(repo / "sample.py")
        assert read("sample.py")["error"] == "not_found"
    monkeypatch.setenv("GIT_DIR", str(repo))
    with pytest.raises(ToolError):
        list_sources(repo)


def test_batch_shares_one_visible_change_list_and_resets(repo: Path) -> None:
    calls: list[tuple[str, object]] = [
        ("git_status", {}),
        ("git_diff", {"include_status": True}),
        ("check_diff", {}),
    ]
    checks = check_tools
    with (
        patch.object(agent_tools, "_sandbox", side_effect=_worker),
        patch.object(checks, "_git", wraps=checks._git) as git,
    ):
        status, diff, check = agent_tools.call_read_batch("codex", repo, calls)
        assert "sample.py" in _contents(status)["text"] and "sample.py" in _contents(diff)["text"]
        assert check["success"] and git.call_count == 1
        (repo / "added.py").touch()
        assert "added.py" in _contents(call_tool("codex", repo, False, "git_status", {}))["text"]
        assert git.call_count == 2


def test_point_batches_filter_only_requested_paths_without_narrowing_preflight(repo: Path) -> None:
    (repo / "tests").mkdir()
    (repo / "tests/test_sample.py").touch()
    for i in range(12):
        (repo / f"other{i}.py").touch()
    test = "tests/test_sample.py::test_single"
    jobs: list[dict[str, Any]] = [
        {"name": "read_batch", "arguments": {"items": ["sample.py:Visible"]}},
        {"name": "read_batch", "arguments": {"items": ["./sample.py:1-2"]}},
    ]
    with (
        patch.object(tool_scope, "_is_file", wraps=tool_scope._is_file) as checked,
        patch.object(
            check_tools,
            "_python",
            return_value=(0, f"=== short test summary info ===\nPASSED {test}\n1 passed"),
        ) as python,
    ):
        result = agent_tools._run_jobs(repo, False, jobs)
        assert all(item["reply"]["success"] for item in result)
        assert {call.args[0].name for call in checked.call_args_list} == {"sample.py"}
        for name in ("run_tests", "run_lint", "type_check"):
            checked.reset_mock()
            path = test if name == "run_tests" else "sample.py"
            job = {"name": name, "arguments": {"path": [path, path]}}
            assert agent_tools._run_jobs(repo, True, [job])[0]["reply"]["success"]
            assert {call.args[0].name for call in checked.call_args_list} == {
                Path(path.partition("::")[0]).name
            }
        assert python.call_count == 3
        checked.reset_mock()
        plan = dict(
            name="verify_python",
            preflight=True,
            arguments={"path": "sample.py", "tests": test},
        )
        assert agent_tools._run_jobs(repo, False, [plan])[0]["reply"]["success"]
        assert len({call.args[0] for call in checked.call_args_list}) == 14
        (repo / "copy.py").hardlink_to(repo / "sample.py")
        assert not agent_tools._run_jobs(repo, True, [job])[0]["reply"]["success"]
        assert python.call_count == 3


def test_interrupted_batch_counts_wait_without_caching_a_reply(repo: Path) -> None:
    with (
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=TimeoutError) as sandbox,
        patch.object(agent_tools, "perf_counter", side_effect=[0.0, 0.125]),
    ):
        with pytest.raises(TimeoutError):
            agent_tools.call_read_batch("codex", repo, [("read_batch", {"items": ["sample.py"]})])
        assert tool_cache.tool_timings() == tool_cache.ToolTimings(read_batches=1, read_ms=125)
        assert sandbox.call_count == 1 and not tool_cache.current_cache()


def test_tool_timings_count_batches_and_only_started_verification_steps(repo: Path) -> None:
    args = {"path": "sample.py", "tests": "tests/test_sample.py"}
    ok = {"reply": _result("OK")}
    fail = {"reply": _result("error", "check_failed", 1)}
    assert tool_cache.tool_timings() is None
    with (
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=[[ok], [ok], [ok], [fail], [ok]]),
        patch.object(agent_tools, "perf_counter", side_effect=range(10)),
    ):
        call = ("read_batch", {"items": ["sample.py"]})
        agent_tools.call_read_batch("codex", repo, [call, call])
        before = tool_cache.tool_timings()
        assert before == tool_cache.ToolTimings(read_batches=1, read_ms=1000)
        assert not call_tool("codex", repo, True, "verify_python", args)["success"]
        assert not call_tool("codex", repo, True, "verify_python", args, guard=lambda: None)[
            "success"
        ]
        after = tool_cache.tool_timings()
        assert after and after.delta(before) == tool_cache.ToolTimings(
            preflight_calls=1,
            preflight_ms=1000,
            lint_calls=1,
            lint_ms=1000,
            typecheck_calls=1,
            typecheck_ms=1000,
        )
        with tool_cache.tool_session():
            assert tool_cache.tool_timings() == tool_cache.ToolTimings()
        assert call_tool("codex", repo, True, "run_tests", {"path": args["tests"]})["success"]
        current = tool_cache.tool_timings()
        assert current and current.delta(after) == tool_cache.ToolTimings(
            tests_calls=1, tests_ms=1000
        )
        assert current.delta(current) is None
    assert tool_cache.tool_timings() is None
    with pytest.raises(ValueError):
        tool_cache.ToolTimings(read_ms=1)


def test_python_plan_guards_separate_sandboxes_and_checks_all_targets(repo: Path) -> None:
    (repo / "tests").mkdir()
    (repo / "tests/test_sample.py").touch()
    calls = []
    args = {"path": ["sample.py"], "tests": ["tests/test_sample.py"]}

    def sandbox(
        exe: str, root: Path, verify: bool, jobs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        calls.append((verify, jobs[0]["name"]))
        return agent_tools._run_jobs(root, verify, jobs)

    def guard() -> None:
        calls.append((False, "guard"))

    with (
        patch.object(agent_tools, "_sandbox", side_effect=sandbox),
        patch.object(
            check_tools, "_python", side_effect=[(0, ""), (0, ""), (0, "3 passed")]
        ) as run,
    ):
        for write, permission in ((False, guard), (True, None)):
            assert not call_tool("codex", repo, write, "verify_python", args, guard=permission)[
                "success"
            ]
        assert not calls
        bad = call_tool(
            "codex", repo, True, "verify_python", dict(args, tests="tests/missing.py"), guard=guard
        )
        assert _contents(bad)["error"] == "invalid_test"
        run.assert_not_called()
        calls.clear()
        result = _contents(call_tool("codex", repo, True, "verify_python", args, guard=guard))
        assert result["status"] == "ok" and "3 passed" in result["text"]
        assert calls == [
            item
            for i, step in enumerate(("verify_python", "run_lint", "type_check", "run_tests"))
            for item in ((False, "guard"), (i > 0, step), (False, "guard"))
        ]
        assert run.call_count == 3


@pytest.mark.parametrize("error", ["check_failed", "timeout", "internal_error"])
def test_python_plan_stops_after_first_failure(repo: Path, error: str) -> None:
    failure = _result("backend/sample.py:3", error, 1 if error == "check_failed" else None)
    with patch.object(
        agent_tools, "_sandbox", side_effect=[[{"reply": _result("OK")}], [{"reply": failure}]]
    ) as sandbox:
        data = _contents(
            call_tool(
                "codex",
                repo,
                True,
                "verify_python",
                dict(path="sample.py", tests="tests/test_sample.py"),
                guard=lambda: None,
            )
        )
        assert sandbox.call_count == 2
        assert data["error"] == error and data["text"].count("未执行") == 2
        assert "[run_lint] 失败" in data["text"] and "backend/sample.py:3" in data["text"]


def test_python_plan_respects_monitor_interruption(repo: Path) -> None:
    from unittest.mock import Mock

    guard = Mock(side_effect=[None, None, RuntimeError("lost")])
    with patch.object(agent_tools, "_sandbox", return_value=[{"reply": _result("OK")}]) as sandbox:
        with pytest.raises(RuntimeError, match="lost"):
            call_tool(
                "codex",
                repo,
                True,
                "verify_python",
                dict(path="sample.py", tests="tests/test_sample.py"),
                guard=guard,
            )
        sandbox.assert_called_once()


def test_mixed_reads_share_one_catalog_and_overlap_git_with_search(repo: Path) -> None:
    from threading import Barrier, get_ident

    barrier = Barrier(2, timeout=5)
    threads: dict[str, int] = {}
    original = agent_tools._run_read
    jobs = [
        dict(name="git_status", arguments={}),
        dict(name="read_batch", arguments={"items": ["sample.py:Visible"]}),
        dict(name="git_diff", arguments={"include_status": True}),
        dict(name="search_code", arguments={"query": "absent"}),
    ]

    def observe(root: Path, job: dict[str, Any]) -> dict[str, Any]:
        name = job["name"]
        threads[name] = get_ident()
        if name in ("git_status", "read_batch"):
            barrier.wait()
        return original(root, job)

    with (
        patch.object(agent_tools, "_run_read", side_effect=observe),
        patch.object(subprocess, "run", wraps=subprocess.run) as git,
    ):
        rows = agent_tools._run_jobs(repo, False, jobs)
    assert (
        threads["git_status"]
        == threads["git_diff"]
        != threads["read_batch"]
        == threads["search_code"]
    )
    assert sum("ls-files" in c.args[0] for c in git.call_args_list) == 1
    assert "sample.py" in _contents(rows[0]["reply"])["text"]
    assert "class Visible" in _contents(rows[1]["reply"])["text"]
    assert "[git_diff]" in _contents(rows[2]["reply"])["text"]
    assert _contents(rows[3]["reply"])["status"] == "empty"
    assert rows[1]["stamp"] and rows[3]["stamp"]
    assert "stamp" not in rows[0] and "stamp" not in rows[2]


def test_mixed_reads_reject_verification_and_never_retry_bad_manifest(repo: Path) -> None:
    jobs: list[dict[str, Any]] = [
        dict(name="git_status", arguments={}),
        dict(name="search_code", arguments={"query": "Visible"}),
    ]
    with (
        patch.object(agent_tools, "_run_read") as run,
        patch.object(agent_tools, "list_sources", side_effect=ToolError("git_failed")) as files,
    ):
        results = agent_tools._run_jobs(repo, False, jobs)
        assert [_contents(row["reply"])["error"] for row in results] == ["git_failed"] * 2
        files.assert_called_once()
        for name in ("verify_python", "run_tests", "type_check", "run_lint"):
            with pytest.raises(ValueError):
                agent_tools._run_jobs(repo, False, [*jobs, dict(name=name, arguments={})])
        run.assert_not_called()


def test_git_timeout_stops_unstarted_jobs_without_replaying_status(repo: Path) -> None:
    jobs: list[dict[str, Any]] = [
        dict(name=name, arguments={}) for name in ("git_status", "git_diff", "check_diff")
    ]
    with patch.object(check_tools, "_git", side_effect=ToolError("timeout")) as git:
        outcomes = agent_tools._run_jobs(repo, False, jobs)
        git.assert_called_once()
    first, *rest = [_contents(x["reply"]) for x in outcomes]
    assert first["error"] == "timeout"
    assert all(r["error"] == "internal_error" and "未执行" in r["text"] for r in rest)


@pytest.mark.parametrize("tool", ["verify_python", "type_check", "run_lint", "run_tests"])
def test_check_output_limit_is_unconfirmed_but_oversize_read_is_not(tool: str) -> None:
    result = _result(error="output_limit")
    assert agent_tools.must_stop(tool, result)
    assert not agent_tools.must_stop("search_code", result)


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (subprocess.TimeoutExpired("private", 8), "timeout"),
        (OSError("private"), "unavailable"),
        (subprocess.CalledProcessError(1, "private"), "git_failed"),
    ],
)
def test_manifest_failure_is_never_replayed(
    repo: Path, mixed: bool, failure: Exception, code: str
) -> None:
    jobs: list[dict[str, Any]] = [dict(name="search_files", arguments={"pattern": "*.py"})]
    if mixed:
        jobs.append(dict(name="git_status", arguments={}))
    with patch.object(subprocess, "run", side_effect=failure) as run:
        results = agent_tools._run_jobs(repo, False, jobs)
        run.assert_called_once()
    assert len(results) == len(jobs) and "private" not in str(results)
    assert all(_contents(row["reply"])["error"] == code for row in results)
    assert agent_tools.must_stop("search_files", results[0]["reply"]) == (code != "git_failed")
