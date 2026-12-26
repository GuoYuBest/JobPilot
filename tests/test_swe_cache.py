"""显式启用的本机 Codex 请求对照。仅比较字段，不推算服务端命中率。

JOBPILOT_CACHE_PROBE=1 时运行 uv run --locked pytest tests/test_swe_cache.py -s。
使用临时配置与合成文本，模拟端拒绝首个请求或返回虚构用量。验证工具只返回模拟结果。
验证独立启动和同源分叉，按请求比较公共消息、角色隔离、缓存键与工具正文标记，不记录原文。
"""

import json
import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from functools import partial
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from queue import Queue
from threading import Thread, Timer
from typing import Any, override
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ConfigDict, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from workbench.agents import Role
from workbench.evaluation import cache_probe
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_usage import TurnMeter, measure_trial, start_meter
from workbench.models import fork_warmup, swe_driver
from workbench.models.codex_workspace import codex_command, evaluation_workspace
from workbench.models.role_contract import build_role_contract
from workbench.models.role_thread import NativeRoleThread, NativeThreadUsage
from workbench.models.swe_driver import _Session
from workbench.tools import agent_tools, check_tools, tool_cache
from workbench.tools.agent_tools import resolve_fork_tool, tool_specs
from workbench.tools.file_snapshot import read_snapshot
from workbench.workflow.intent import ExecutionReport, ReviewReport, TaskBreakdown
from workbench.workflow.intent.output_schema import render_output_schema
from workbench.workflow.intent.task_state import MonitoringInterruptedError
from workbench.workflow.intent.work_plan import IndependentTestReport, RequirementAnalysis


class RoleReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    report: (
        RequirementAnalysis | TaskBreakdown | ExecutionReport | IndependentTestReport | ReviewReport
    )

    @classmethod
    @override
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        schema = handler(core_schema)
        if handler.mode != "serialization":
            return schema
        # 兼容要求 anyOf 的各对象以不同字段起始的结构化输出端点。
        for branch in schema["properties"]["report"]["anyOf"]:
            definition = handler.resolve_ref_schema(branch)
            fields = definition["properties"]
            for key in ("handoff", "passed"):
                if key in fields:
                    definition["properties"] = {key: fields[key], **fields}
                    required = definition["required"]
                    required.insert(0, required.pop(required.index(key)))
                    break
        return schema


def _digest(value: object) -> bytes:
    return sha256(json.dumps(value).encode()).digest()


def _summarize(body: dict[str, Any], *, fork_home: Path | None = None) -> dict[str, bytes]:
    # 不保留凭据、文本、工具参数、缓存键或线程号。只比较同一批内的差异。
    items = body["input"]
    schema = body["text"]["format"].get("schema", {})
    if schema.get("title") == "RoleReply":
        _check_branches(schema)
    declarations = json.dumps(items[0]["tools"])
    groups = {
        "key": body["prompt_cache_key"],
        "instructions": body.get("instructions"),
        "format": body["text"]["format"],
        "tools": items[0]["tools"],
        "settings": [body["model"], body["reasoning"], body["parallel_tool_calls"]],
        "has_action": "jobpilot__role_action" in declarations,
        "has_shell": "write_stdin" in declarations,
        "has_patch": "apply_patch" in declarations,
    }
    for index, item in enumerate(items[1:], 1):
        if item.get("type") == "additional_tools":
            groups[f"tools_{index}"] = item["tools"]
            continue
        if item["role"] not in ("user", "developer", "assistant"):
            raise ValueError("未识别的消息角色")
        content = item["content"]
        if fork_home and item["role"] in ("developer", "user"):
            # CLI 会把临时目录写入权限说明。只替换本组的准确路径，保留其余权限和顺序。
            for path in (str(fork_home), fork_home.as_posix()):
                content = [
                    dict(part, text=part["text"].replace(path, "<fork-home>")) for part in content
                ]
        groups[f"{item['role']}_{index}"] = content
    return {k: _digest(v) for k, v in groups.items()}


def _check_branches(schema: dict[str, Any]) -> None:
    variants = schema["properties"]["report"]["anyOf"]
    first = []
    for branch in variants:
        definition = schema["$defs"][branch["$ref"].split("/")[-1]]
        first.append(next(iter(definition["properties"])))
        assert list(definition["properties"]) == definition["required"]
    assert len(set(first)) == len(variants) == 5


def test_distinct_schema_branches() -> None:
    shared = render_output_schema(RoleReply)
    _check_branches(json.loads(shared))
    # 单项开发免拆分时，分别比较四次启动要发送的契约。字符不等于计费 Token。
    contracts = (RequirementAnalysis, ExecutionReport, IndependentTestReport, ReviewReport)
    separate = sum(len(render_output_schema(model)) for model in contracts)
    print("schema_chars", {"per_role": separate, "shared": len(shared) * len(contracts)})
    assert separate < len(shared) * len(contracts)
    validation = RoleReply.model_json_schema(mode="validation")
    required = validation["$defs"]["ExecutionReport"]["required"]
    assert "handoff" in required
    assert set(required) == set(json.loads(shared)["$defs"]["ExecutionReport"]["required"])


def test_summarize_ignores_metadata_and_preserves_tool_order() -> None:
    tools = ["one", "two"]
    body = {
        "prompt_cache_key": "secret",
        "text": {"format": {"type": "json_schema"}},
        "model": "demo",
        "reasoning": {},
        "parallel_tool_calls": True,
        "input": [{"tools": tools}, {"role": "user", "content": "secret"}],
    }
    sample = _summarize(body)
    assert "secret" not in repr(sample)
    assert _summarize(dict(body, client_metadata={"trace": "secret"})) == sample
    assert _summarize(dict(body, instructions="changed")) != sample

    def permission(home: Path, mode: str) -> dict[str, bytes]:
        content = [{"type": "input_text", "text": f"{home.as_posix()} {mode}"}]
        items = [{"tools": tools}, {"role": "developer", "content": content}]
        return _summarize(dict(body, input=items), fork_home=home)

    assert permission(Path("cold"), "read") == permission(Path("warm"), "read")
    assert permission(Path("cold"), "read") != permission(Path("warm"), "write")
    tools.reverse()
    assert _summarize(body)["tools"] != sample["tools"]
    with pytest.raises(ValueError, match="未识别"):
        _summarize(dict(body, input=[{"tools": []}, {"role": "secret"}]))


def _probe_command(server: HTTPServer, write: bool) -> tuple[Path, list[str]]:
    executable = shutil.which("codex.exe" if os.name == "nt" else "codex")
    assert executable
    root, cmd = codex_command(executable, write)
    for option in (
        'model_provider="probe"',
        'model_providers.probe.name="probe"',
        f'model_providers.probe.base_url="http://127.0.0.1:{server.server_port}/v1"',
        'model_providers.probe.wire_api="responses"',
        "model_providers.probe.request_max_retries=0",
        "model_providers.probe.stream_max_retries=0",
        "project_doc_max_bytes=0",
        "analytics.enabled=false",
        'cli_auth_credentials_store="file"',
        "check_for_update_on_startup=false",
    ):
        cmd.extend(["-c", option])
    cmd.extend(["--enable", "compress_skill_paths", "--disable", "sleep_tool", "-"])
    return root, cmd


def _probe_env(home: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(CODEX_HOME=str(home), HOME=str(home), USERPROFILE=str(home))
    return env


def _check_fork_permissions(session: _Session, role: Role, write: bool) -> None:
    assert session.can_write is write
    assert session.tools == tool_specs(write, role)
    assert ("find_symbol" in session.tool_names) == (role is Role.PROJECT_MANAGER)
    assert ("git_diff" in session.tool_names) == (role is not Role.PROJECT_MANAGER)
    args = {"action": "run_tests", "args": {"path": ["tests/test_sample.py"]}}
    if write:
        assert resolve_fork_tool("role_action", args, session.tool_names)[0] == "run_tests"
    else:
        with pytest.raises(ValueError):
            resolve_fork_tool("role_action", args, session.tool_names)


def _capture(
    server: HTTPServer,
    incoming: Queue[dict[str, bytes]],
    home: Path,
    role: Role,
    schema: str,
    *,
    write: bool = False,
    read_tools_only: bool = False,
    text: str = "plan",
    histories: set[Path] | None = None,
) -> dict[str, bytes]:
    root, cmd = _probe_command(server, write)
    session = _Session(
        cmd,
        root,
        b"shared " + text.encode(),
        CodexEvents(role),
        TurnMeter(),
        shared="shared ",
        standard_tools=True,
    )
    session.turn["outputSchema"] = json.loads(schema)
    if read_tools_only:
        # 只切换原生沙箱，不同时新增验证工具。模拟端永远不下发工具调用。
        session.tools = tool_specs(False, role)
    if histories is not None:
        swe_driver.prepare_fork(session, warning_seconds=10, timeout=15)
        assert session.history_path is not None
        histories.add(session.history_path)
        _check_fork_permissions(session, role, write)
    with subprocess.Popen(
        session.args,
        cwd=root,
        env=_probe_env(home),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        timer = Timer(15, child.kill)
        timer.start()
        try:
            assert child.stdin and child.stdout
            while session.pending:
                child.stdin.write(session.pending)
                child.stdin.flush()
                sent_turn = json.loads(session.pending.splitlines()[-1])["method"] == "turn/start"
                session.pending = b""
                if sent_turn:
                    break
                for line in child.stdout:
                    if json.loads(line).get("id") == session.pending_id:
                        session.receive(line)
                        break
                else:
                    pytest.fail("CLI 握手失败")
            snapshot = incoming.get(timeout=8)
            assert snapshot.pop("header") == snapshot["key"]
            if histories is not None:
                assert session.parent_id and session.parent_id != session.thread_id
                assert snapshot["key"] == _digest(session.parent_id)
                assert snapshot["has_action"] == _digest(True)
                snapshot["child"] = _digest(session.thread_id)
            else:
                assert snapshot["key"] == _digest(session.thread_id)
            return snapshot
        finally:
            timer.cancel()
            child.kill()


def _stream_reply(index: int, program: str = "") -> bytes:
    """回放固定用量，验证分叉后读取的是本轮用量。"""
    inputs, cached, field = ((5000, 0, "ack"), (5100, 4900, "ack"), (5100, 0, "accepted"))[
        min(index, 2)
    ]
    usage = dict(
        input_tokens=inputs,
        input_tokens_details=dict(cached_tokens=cached),
        output_tokens=5,
        total_tokens=inputs + 5,
    )
    item: dict[str, Any] = dict(
        type="message",
        id=f"msg_{index}",
        role="assistant",
        phase="final_answer",
        content=[dict(type="output_text", text=json.dumps({field: True}, separators=(",", ":")))],
    )
    if program:
        item = dict(
            type="custom_tool_call",
            id=f"tool_{index}",
            call_id=f"call_{index}",
            namespace="functions",
            name="exec",
            input=program,
            status="completed",
        )
    response = dict(id=f"resp_{index}")
    events = (
        dict(type="response.created", response=response),
        dict(type="response.output_item.done", output_index=0, item=item),
        dict(type="response.completed", response=dict(response, status="completed", usage=usage)),
    )
    return b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in events)


@contextmanager
def _serve_probe(
    *,
    replies_count: int = 0,
    programs: tuple[str, ...] = (),
    reply_indices: tuple[int, ...] = (),
    markers: tuple[str, ...] = (),
) -> Iterator[tuple[HTTPServer, Queue[dict[str, bytes]]]]:
    if os.getenv("JOBPILOT_CACHE_PROBE") != "1":
        pytest.skip("需显式开启本机 CLI 对照")
    incoming: Queue[dict[str, bytes]] = Queue()
    replies = (
        (_stream_reply(i, program) for i, program in enumerate(programs))
        if programs
        else map(_stream_reply, reply_indices or range(replies_count))
    )

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            size = int(self.headers["Content-Length"])
            if self.path == "/v1/responses" and 0 < size < 1_000_000:
                body = json.loads(self.rfile.read(size))
                if programs:
                    # 只核对最新一条输出，历史中相同的标记不能替当前回执作证。
                    last = body["input"][-1]
                    output = str(last.get("output", ""))
                    snapshot = {
                        "call": _digest(last.get("call_id")),
                        "markers": _digest([marker for marker in markers if marker in output]),
                    }
                else:
                    snapshot = _summarize(body)
                snapshot["header"] = _digest(self.headers.get("Session-Id"))
                incoming.put(snapshot)
                if (reply := next(replies, None)) is not None:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)
                    return
            self.send_error(400)

    with (
        evaluation_workspace("gpt-6.3-astra"),
        HTTPServer(("127.0.0.1", 0), Handler) as server,
        patch("workbench.logger.codex_events.log_event"),
    ):
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server, incoming
        finally:
            server.shutdown()
            thread.join()
    assert server.fileno() == -1


_MARKERS = ("alpha_begin", "alpha_end", "beta_begin", "beta_end", "?? a.py")


@contextmanager
def _tool_probe(
    tmp_path: Path, programs: tuple[str, ...], *, warm: bool, markers: tuple[str, ...] = _MARKERS
) -> Iterator[tuple[HTTPServer, Queue[dict[str, bytes]]]]:
    with (
        _serve_probe(programs=("",) * int(warm) + programs, markers=markers) as probe,
        patch.object(swe_driver, "gettempdir", return_value=str(tmp_path)),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "check_cancellation"),
        patch.object(swe_driver, "get_request_id", return_value="a" * 32),
        patch.object(fork_warmup, "is_request_tracked", return_value=True),
        patch.object(fork_warmup, "log_event"),
        patch.object(agent_tools, "log_event"),
        tool_cache.tool_session(),
        measure_trial(),
        swe_driver.fork_session(warm=True) if warm else nullcontext(),
    ):
        yield probe


def test_native_resume_restores_dynamic_tool_on_reopened_app_server(tmp_path: Path) -> None:
    """独立启停两个真实 App Server 进程，模型与工具材料均为本地模拟。"""
    marker = "native_resume_fixture"
    programs = ("", 'text(await tools.jobpilot__read_batch({items:["native.py"]}))', "")
    with (
        _tool_probe(tmp_path, programs, warm=False, markers=(marker,)) as (server, incoming),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
    ):
        root, command = _probe_command(server, False)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "native.py").write_text(f"{marker} = 1\n", encoding="utf8")
        role = Role.CODE_REVIEWER

        def call(
            source: NativeRoleThread, prompt: bytes
        ) -> tuple[str, str, NativeThreadUsage | None]:
            result = swe_driver.run_metered(
                command,
                cwd=root,
                env=_probe_env(tmp_path),
                events=CodexEvents(role),
                prompt=prompt,
                standard_tools=True,
                warning_seconds=10,
                timeout=20,
                meter=TurnMeter(role.value),
                evaluation=False,
                native_role=True,
                role_thread=source,
            )
            assert result is not None
            return result

        opened = call(NativeRoleThread(), b"First role turn")
        assert opened[2] is not None and opened[2].input_tokens == 5000
        continued = call(NativeRoleThread(*opened), b"Follow up with local evidence")
        assert continued[:2] == opened[:2]
        assert continued[2] is not None and continued[2].input_tokens == 15200
        incoming.get_nowait()
        incoming.get_nowait()
        last = incoming.get_nowait()
        assert last["call"] == _digest("call_1")
        assert last["markers"] == _digest([marker])
        assert incoming.empty()


@pytest.mark.parametrize(("warm", "failed"), [(True, False), (False, True), (True, True)])
def test_cli_delivers_verification_in_one_cell(tmp_path: Path, warm: bool, failed: bool) -> None:
    """真实 CLI 收到长验证结果或失败回执后，下一次请求须包含对应标记。"""
    role = Role.BACKEND_DEVELOPER
    rules, schema_text = build_role_contract(
        role,
        "task",
        can_write=True,
        standard_tools=True,
        fork=warm,
        warm=warm,
        single_development=True,
    )
    pragma = '// @exec: {"yield_time_ms": 120000}'
    assert pragma in rules
    args = '{path:"a.py",tests:"tests/test_demo.py"}'
    call = f"verify_python({args})"
    if warm:
        call = 'role_action({action:"verify_python",args:' + args + "})"
    program = f"{pragma}\ntext(await tools.jobpilot__{call})"
    markers: tuple[str, ...] = (
        "check_failed",
        "[run_tests] 失败",
        "test_demo.py::test_alpha",
        "L12 AssertionError",
    )
    if not failed:
        markers = ("[run_tests] 完成 1 passed",)

    def verify(executable: str, root: Path, name: str, values: object) -> dict[str, object]:
        if name != "run_tests":
            return agent_tools._result(
                {
                    "verify_python": f"git diff --check OK (1). {check_tools._SCOPE}",
                    "run_lint": "ruff OK",
                    "type_check": "mypy OK",
                }[name]
            )
        if failed:
            detail = "1 failed\ntests/test_demo.py::test_alpha\n[1] L12 AssertionError"
            return agent_tools._result(detail, "check_failed", 1)
        time.sleep(34)  # 跨过 CLI 默认等待时间，不启动实际验证进程。
        return agent_tools._result("tests/test_demo.py: 1 passed")

    shared = "shared instructions"
    env = _probe_env(tmp_path)
    with (
        _tool_probe(tmp_path, (program, ""), warm=warm, markers=markers) as (server, incoming),
        patch.object(agent_tools, "_run_check", side_effect=verify) as check,
    ):
        if warm:
            root, command = _probe_command(server, False)
            fork_warmup.warm_workbench(
                command, root, env, shared, root_chars=4, instruction_chars=5, timeout=15
            )
            incoming.get_nowait()
        root, command = _probe_command(server, True)
        schema = tmp_path / "schema.json"
        schema.write_text(schema_text, encoding="utf8")
        prompt = shared + rules
        swe_driver.run_metered(
            [*command[:-1], "--output-schema", str(schema), "-"],
            cwd=root,
            env=env,
            events=CodexEvents(role),
            prompt=prompt.encode(),
            shared=shared,
            standard_tools=True,
            warning_seconds=45,
            timeout=60,
            meter=start_meter(role.value, prompt),
        )
        assert [step.args[2] for step in check.call_args_list] == [
            "verify_python",
            "run_lint",
            "type_check",
            "run_tests",
        ]
        incoming.get_nowait()
        result = incoming.get_nowait()
        assert result["call"] == _digest(f"call_{int(warm)}")
        assert result["markers"] == _digest(markers)
        assert incoming.empty()


@pytest.mark.parametrize("warm", [False, True])
def test_cli_delivers_repeated_reads_after_missing_or_partial_output(
    tmp_path: Path, warm: bool
) -> None:
    first = 'tools.jobpilot__read_batch({items:["a.py"]})'
    second = 'tools.jobpilot__inspect_code({query:"demo",items:["b.py"]})'
    batch = f"await Promise.all([{first},{second}])"
    diff = "text(await tools.jobpilot__git_diff({include_status:true}))"
    if warm:
        diff = (
            "text(await tools.jobpilot__role_action("
            '{action:"git_diff",args:{include_status:true}}))'
        )
        assert diff in agent_tools.fork_tool_hint(Role.CODE_REVIEWER, False)
    programs = (
        batch,
        f"const [,b] = {batch}; text(b)",
        f"text({batch})",
        f"text(await {first})",
        diff,
        "",
    )
    shared = "shared instructions"
    env = _probe_env(tmp_path)
    with (
        _tool_probe(tmp_path, programs, warm=warm) as (server, incoming),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
    ):
        root, command = _probe_command(server, False)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        for path, name in (("a.py", "alpha"), ("b.py", "beta")):
            (root / path).write_text(
                f"# {name}_begin\n" + "demo = 1\n" * 40 + f"# {name}_end\n", encoding="utf8"
            )
        if warm:
            fork_warmup.warm_workbench(
                command, root, env, shared, root_chars=4, instruction_chars=5, timeout=15
            )
            incoming.get_nowait()
            root, command = _probe_command(server, False)
        schema = tmp_path / "schema.json"
        schema.write_text(render_output_schema(ReviewReport), encoding="utf8")
        prompt = shared + "review"
        swe_driver.run_metered(
            [*command[:-1], "--output-schema", str(schema), "-"],
            cwd=root,
            env=env,
            events=CodexEvents(Role.CODE_REVIEWER),
            prompt=prompt.encode(),
            shared=shared,
            standard_tools=True,
            warning_seconds=10,
            timeout=20,
            meter=start_meter(Role.CODE_REVIEWER.value, prompt),
        )
        incoming.get_nowait()
        expected = ((), _MARKERS[2:4], _MARKERS[:4], _MARKERS[:2], _MARKERS[4:])
        for index, markers in enumerate(expected, int(warm)):
            data = incoming.get_nowait()
            assert data["call"] == _digest(f"call_{index}")
            assert data["markers"] == _digest(markers), index
        assert incoming.empty()
        assert tool_cache.read_counts() == (5, 7)


@pytest.fixture
def probe_server() -> Iterator[tuple[HTTPServer, Queue[dict[str, bytes]]]]:
    with _serve_probe() as probe:
        yield probe


def test_warm_probe_requires_explicit_execution() -> None:
    with patch("sys.argv", ["cache_probe"]), patch.object(cache_probe, "_probe") as run:
        with pytest.raises(SystemExit) as caught:
            cache_probe.main()
        assert caught.value.code == 2
        run.assert_not_called()


def test_warm_probe_rejects_missing_final_log(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch("sys.argv", ["cache_probe", "--execute"]),
        patch.object(cache_probe, "get_development_settings"),
        patch.object(cache_probe, "configure_llm_logging"),
        patch.object(cache_probe, "configured_codex_model", return_value="gpt-test"),
        patch.object(cache_probe, "resolve_codex_cli", return_value="codex"),
        patch.object(cache_probe, "log_event"),
        patch.object(cache_probe, "is_request_tracked", return_value=False),
        patch.object(cache_probe, "_probe") as run,
        pytest.raises(SystemExit, match="监测收尾失败"),
    ):
        cache_probe.main()
    run.assert_called_once()
    assert not capsys.readouterr().out


@pytest.mark.parametrize("fault", ["none", "parent_reply", "changed_history", "monitor"])
def test_warm_probe_forks_only_after_verified_parent(tmp_path: Path, fault: str) -> None:
    reply = _stream_reply

    def snapshot(path: Path, limit: int) -> bytes:
        data = read_snapshot(path, limit)
        if fault == "changed_history" and fetch.call_count == 2:
            return data + b" "
        return data

    def respond(index: int) -> bytes:
        data = reply(index)
        return data.replace(b"true", b"false") if fault == "parent_reply" else data

    with (
        patch(__name__ + "._stream_reply", respond),
        _serve_probe(replies_count=3) as (server, incoming),
        patch.object(swe_driver, "gettempdir", return_value=str(tmp_path)),
        patch.object(swe_driver, "is_request_tracked", return_value=True) as tracked,
        patch.object(fork_warmup, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "get_request_id", return_value="1" * 32),
        patch.object(cache_probe, "read_snapshot", side_effect=snapshot) as fetch,
    ):
        root, command = _probe_command(server, False)
        args = (command, root, _probe_env(tmp_path))
        if fault == "monitor":
            with patch("workbench.logger.codex_events.log_event") as log:
                log.side_effect = lambda *a, **kw: setattr(tracked, "return_value", False)
                with pytest.raises(MonitoringInterruptedError, match="握手后"):
                    cache_probe._probe(*args)
                assert incoming.empty()
        elif fault != "none":
            with pytest.raises(ValueError, match="无法确认单次|父历史发生变化"):
                cache_probe._probe(*args)
            assert incoming.qsize() == 1
        else:
            rows = cache_probe._probe(*args)
            assert [(r.input_tokens, r.cached_input_tokens, r.output_tokens) for r in rows] == [
                (5000, 0, 5),
                (5100, 4900, 5),
                (5100, 0, 5),
            ]
            first, same, changed = (incoming.get_nowait() for _ in range(3))
            assert incoming.empty()
            assert first["header"] == first["key"]
            assert first.items() <= same.items()
            assert len(same) == len(first) + 2
            assert any(key.startswith("assistant_") for key in same.keys() - first.keys())
            assert same.keys() == changed.keys()
            differences = {key for key in same if same[key] != changed[key]}
            assert "format" in differences
            assert len(differences) == 2
            assert any(k.startswith("user_") and k not in first for k in differences)
    assert not list((tmp_path / "JobPilot").iterdir())
    assert not list(tmp_path.rglob("*.jsonl"))


@pytest.mark.parametrize(
    "kind", ["commandExecution", "mcpToolCall", "fileChange", "unknown", "retry", "monitor"]
)
def test_code_map_rejects_tools_and_never_retries(tmp_path: Path, kind: str) -> None:
    def inject_event(child: object, session: _Session, **kwargs: int) -> None:
        assert not session.can_write and not session.tools and not session.shared
        assert "shell_tool" in session.args and "mcp_servers={}" in session.args
        assert not session.parent_id and not session.resume_source
        message: dict[str, object] = {"method": "item/started", "params": {"item": {"type": kind}}}
        if kind == "retry":
            message = {"method": "error", "params": {"willRetry": True}}
        elif kind == "monitor":
            tracked.return_value = False
            message = {"id": 1, "result": {}}
        session.receive(json.dumps(message).encode())
        pytest.fail("未在收到异常通知时立即停止")

    with (
        evaluation_workspace("mock"),
        patch.object(swe_driver, "gettempdir", return_value=str(tmp_path)),
        patch.object(fork_warmup, "is_request_tracked", return_value=True) as tracked,
        patch.object(fork_warmup, "log_event"),
        patch.object(fork_warmup, "_open_child") as opened,
        patch.object(fork_warmup, "_exchange", side_effect=inject_event),
        measure_trial() as meters,
        swe_driver.fork_session(warm=True, code_map=True),
    ):
        root, cmd = codex_command("mock", False)
        for _ in range(2):
            with pytest.raises(MonitoringInterruptedError):
                fork_warmup.run_code_map(
                    [*cmd, "-"], root, {}, "sample", schema=fork_warmup.Ack, timeout=10
                )
        opened.assert_called_once()
        assert len(meters) == 1 and swe_driver.needs_warmup()


def test_code_map_is_separate_from_warm_history(tmp_path: Path) -> None:
    prompt = "sample code map"
    with (
        _serve_probe(replies_count=2) as (server, incoming),
        patch.object(swe_driver, "gettempdir", return_value=str(tmp_path)),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(fork_warmup, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "get_request_id", return_value="a" * 32),
        patch.object(fork_warmup, "log_event"),
        measure_trial() as meters,
        swe_driver.fork_session(warm=True, code_map=True),
    ):
        root, cmd = _probe_command(server, False)
        env = _probe_env(tmp_path)
        reply = fork_warmup.run_code_map(cmd, root, env, prompt, schema=fork_warmup.Ack, timeout=15)
        assert json.loads(reply) == {"ack": True} and swe_driver.needs_warmup()
        fork_warmup.warm_workbench(
            cmd, root, env, "shared context", root_chars=6, instruction_chars=7, timeout=15
        )
        isolated, parent = incoming.get_nowait(), incoming.get_nowait()
        marker = _digest([{"type": "input_text", "text": prompt}])
        assert marker in isolated.values() and marker not in parent.values()
        assert isolated["has_shell"] == isolated["has_action"] == _digest(False)
        assert isolated["header"] != parent["header"] and incoming.empty()
        assert [m.samples[0].input_tokens for m in meters] == [5000, 5100]
        parts = meters[0].parts
        assert parts and parts.reference_chars == len(prompt)
        assert parts.schema_chars == len(render_output_schema(fork_warmup.Ack))


def test_workbench_warm_fork_preserves_parent_and_counts_only_new_tokens(tmp_path: Path) -> None:
    request = "a" * 32
    shared = "shared instructions"
    env = _probe_env(tmp_path)
    profiles = (
        (Role.PROJECT_MANAGER, RequirementAnalysis, False, "document"),
        (Role.PROJECT_MANAGER, TaskBreakdown, False, "breakdown"),
        (Role.BACKEND_DEVELOPER, ExecutionReport, True, None),
        (Role.TEST_ENGINEER, IndependentTestReport, True, None),
        (Role.CODE_REVIEWER, ReviewReport, False, None),
    )
    with (
        _serve_probe(replies_count=6) as (server, incoming),
        patch.object(swe_driver, "gettempdir", return_value=str(tmp_path)),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(fork_warmup, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "get_request_id", return_value=request),
        patch.object(fork_warmup, "log_event") as requested,
        patch("workbench.logger.codex_events.log_event") as log,
        measure_trial() as meters,
        swe_driver.fork_session(warm=True),
    ):
        root, command = _probe_command(server, False)
        assert swe_driver.needs_warmup()
        assert swe_driver.warm_fork_enabled()
        fork_warmup.warm_workbench(
            command,
            root,
            env,
            shared,
            root_chars=4,
            instruction_chars=5,
            timeout=15,
        )
        assert not swe_driver.needs_warmup()
        assert swe_driver.warm_fork_enabled()
        requested.assert_called_once()
        assert meters[0].parts and meters[0].parts.root_chars == 4
        parent = incoming.get_nowait()
        assert parent["has_shell"] == _digest(False)
        assert parent["has_patch"] == parent["has_action"] == _digest(True)
        for role, contract, write, phase in profiles:
            root, command = _probe_command(server, write)
            schema = tmp_path / "schema.json"
            schema.write_text(render_output_schema(contract), encoding="utf8")
            private = phase or role.value
            prompt = shared + private
            swe_driver.run_metered(
                [*command[:-1], "--output-schema", str(schema), "-"],
                cwd=root,
                env=env,
                events=CodexEvents(role),
                prompt=prompt.encode(),
                shared=shared,
                standard_tools=True,
                warning_seconds=10,
                timeout=20,
                meter=start_meter(role.value, prompt),
                planning=swe_driver.PlanningStep(request, phase, 100, 50000) if phase else None,
            )
            data = incoming.get_nowait()
            assert all(data.get(k) == v for k, v in parent.items() if k != "format")
            # 只比较首段无法发现 CLI 在父轮回复之后再附加一次工具定义。
            assert not any(k.startswith("tools_") for k in data)
            assert any(k.startswith("assistant_") for k in data)
            marker = _digest([{"type": "input_text", "text": private}])
            assert marker in data.values()
            if phase is None:
                assert _digest([{"type": "input_text", "text": "document"}]) not in data.values()
        assert incoming.empty()
        assert [m.role for m in meters] == ["warmup", *[r.value for r, *_ in profiles]]
        assert [m.samples[0].input_tokens for m in meters] == [5000] + [5100] * 5
        counts = [
            event.kwargs["input_tokens"]
            for event in log.call_args_list
            if event.args[0] == "turn.completed"
        ]
        assert counts == [5000] + [5100] * 5
    assert not swe_driver.warm_fork_enabled()
    assert not list((tmp_path / "JobPilot").iterdir())


def _user_marker(text: str) -> bytes:
    return _digest([{"type": "input_text", "text": text}])


def _fork_messages(data: dict[str, bytes]) -> list[tuple[str, bytes]]:
    return [
        (key.split("_")[0], value)
        for key, value in data.items()
        if key.startswith(("user_", "developer_", "assistant_", "tools_"))
    ]


def _check_fork_pair(
    cold: dict[str, bytes], warm: dict[str, bytes], parent: dict[str, bytes], shared: str
) -> None:
    assert cold["key"] != warm["key"] == parent["key"] == parent["header"]
    for key in ("settings", "instructions", "tools"):
        assert cold[key] == warm[key] == parent[key], key
    assert cold["format"] == warm["format"]
    assert cold["allowed"] == warm["allowed"]
    prefix = _fork_messages(parent)
    assert prefix[-2:] == [
        ("user", _user_marker(shared)),
        ("user", _user_marker(fork_warmup._CONFIRM)),
    ]
    # CLI 0.179.0-alpha.5.1 分叉未完成的注入历史时会插入一条 <turn_aborted>。
    # 固定整条 developer 消息的摘要，不能忽略其他通知或沙箱变化。
    aborted = bytes.fromhex("b426ea28e2d19d9b03dfc8d99b8e00199a6eda599cb4c1c2f1fb83e8dc872901")
    ack = _digest([{"type": "output_text", "text": '{"ack":true}'}])
    before, after = _fork_messages(cold), _fork_messages(warm)
    assert before[: len(prefix)] == [*prefix[:-1], ("developer", aborted)]
    assert after == [*prefix, ("assistant", ack), *before[len(prefix) :]]


def test_matched_fork_warmup(tmp_path: Path) -> None:
    """只切换公共确认轮。固定实际传输的角色契约和工具，不使用默认冷分叉提示。"""
    shared = "shared instructions"
    profiles = (
        (Role.PROJECT_MANAGER, "document", False),
        (Role.BACKEND_DEVELOPER, "task", True),
        (Role.TEST_ENGINEER, "test", True),
        (Role.CODE_REVIEWER, "review", False),
    )
    # 两组同角色收到同一合成回执。第 0 条只给预热确认。
    replies = (1, 2, 3, 4)
    children: set[bytes] = set()
    parents: set[bytes] = set()
    cold: dict[Role, dict[str, bytes]] = {}
    private_markers: set[bytes] = set()
    with (
        _serve_probe(reply_indices=(*replies, 0, *replies)) as (server, incoming),
        patch.object(swe_driver, "gettempdir", return_value=str(tmp_path)),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(fork_warmup, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "get_request_id", return_value="a" * 32),
        patch.object(fork_warmup, "log_event"),
        patch.object(swe_driver, "_exchange", wraps=swe_driver._exchange) as exchange,
    ):
        for warm in (False, True):
            with (
                measure_trial() as meters,
                swe_driver.fork_session(warm=warm) as home,
                patch(__name__ + "._summarize", partial(_summarize, fork_home=home)),
            ):
                env = _probe_env(home)
                if warm:
                    root, command = _probe_command(server, False)
                    fork_warmup.warm_workbench(
                        command, root, env, shared, root_chars=4, instruction_chars=5, timeout=15
                    )
                    parent = incoming.get_nowait()
                for role, phase, write in profiles:
                    private, schema = build_role_contract(
                        role,
                        phase,
                        can_write=write,
                        standard_tools=True,
                        fork=True,
                        warm=True,
                        single_development=True,
                    )
                    path = home / "schema.json"
                    path.write_text(schema, encoding="utf8")
                    root, command = _probe_command(server, write)
                    if not warm:
                        command[-1:-1] = swe_driver._WARM_TOOL_FLAGS
                    prompt = shared + private
                    swe_driver.run_metered(
                        [*command[:-1], "--output-schema", str(path), "-"],
                        cwd=root,
                        env=env,
                        events=CodexEvents(role),
                        prompt=prompt.encode(),
                        shared=shared,
                        standard_tools=True,
                        warning_seconds=10,
                        timeout=20,
                        meter=start_meter(role.value, prompt),
                    )
                    session: _Session = exchange.call_args.args[1]
                    _check_fork_permissions(session, role, write)
                    data = incoming.get_nowait()
                    data["allowed"] = _digest(sorted(session.tool_names))
                    assert data["key"] == data["header"] == _digest(session.parent_id)
                    parents.add(data["key"])
                    children.add(_digest(session.thread_id))
                    assert data["has_shell"] == _digest(False)
                    assert data["has_action"] == data["has_patch"] == _digest(True)
                    messages = _fork_messages(data)
                    marker = _user_marker(private)
                    assert messages[-1] == ("user", marker)
                    private_markers.add(marker)
                    assert messages.count(("user", _user_marker(shared))) == 1
                    assert all(kind != "tools" for kind, _ in messages)
                    if not warm:
                        cold[role] = data
                        assert all(kind != "assistant" for kind, _ in messages)
                    else:
                        _check_fork_pair(cold[role], data, parent, shared)
                    assert incoming.empty()
                roles = [role.value for role, _, _ in profiles]
                assert [m.role for m in meters] == (["warmup"] if warm else []) + roles
                expected = [(5100, 4900, 5)] + [(5100, 0, 5)] * 3
                if warm:
                    expected.insert(0, (5000, 0, 5))
                assert all(m.context_tokens is not None and len(m.samples) == 1 for m in meters)
                assert [m.samples[0][2:] for m in meters] == expected
                assert len(parents) == 1 + int(warm)
            assert not home.exists()
    assert len(children) == 2 * len(profiles) and children.isdisjoint(parents)
    assert len(private_markers) == len(profiles)
    for snapshot in cold.values():
        assert sum(value in private_markers for _, value in _fork_messages(snapshot)) == 1


def test_cli_cache_fields(
    tmp_path: Path, probe_server: tuple[HTTPServer, Queue[dict[str, bytes]]]
) -> None:
    pm = Role.PROJECT_MANAGER
    dev = Role.BACKEND_DEVELOPER
    plan = render_output_schema(RequirementAnalysis)
    code = render_output_schema(ExecutionReport)
    shared = render_output_schema(RoleReply)
    server, incoming = probe_server
    args = (server, incoming, tmp_path)
    previous = _capture(*args, pm, plan)
    snapshots = {
        "schema": _capture(*args, pm, code),
        "shared_schema": _capture(*args, pm, shared),
        "thread": _capture(*args, pm, shared),
        "tool_group": _capture(*args, dev, shared),
        "sandbox": _capture(*args, dev, shared, write=True, read_tools_only=True),
        "verification_tools": _capture(*args, dev, shared, write=True),
        "role_text": _capture(*args, dev, shared, write=True, text="develop"),
        "test_role": _capture(*args, Role.TEST_ENGINEER, shared, write=True, text="test"),
        "review_role": _capture(*args, Role.CODE_REVIEWER, shared, text="review"),
    }
    changes = {}
    keys = {previous["key"]}
    for label, current in snapshots.items():
        keys.add(current["key"])
        fields = previous.keys() | current.keys()
        changes[label] = {k for k in fields if previous.get(k) != current.get(k)}
        print(label, sorted(changes[label]))
        previous = current
    assert len(keys) == len(snapshots) + 1
    assert changes["schema"] == changes["shared_schema"] == {"format", "key"}
    assert changes["thread"] == changes["tool_group"] == changes["verification_tools"] == {"key"}
    assert any(k.startswith("developer_") for k in changes["sandbox"])
    assert any(k.startswith("user_") for k in changes["role_text"])
    for label, fields in changes.items():
        if label not in ("schema", "shared_schema"):
            assert fields.isdisjoint({"format", "tools", "settings"})


def test_forked_roles_share_prefix_but_not_turns(
    tmp_path: Path, probe_server: tuple[HTTPServer, Queue[dict[str, bytes]]]
) -> None:
    server, incoming = probe_server
    profiles = (
        (Role.PROJECT_MANAGER, RequirementAnalysis, False),
        (Role.BACKEND_DEVELOPER, ExecutionReport, True),
        (Role.TEST_ENGINEER, IndependentTestReport, True),
        (Role.CODE_REVIEWER, ReviewReport, False),
    )
    children = set()
    prefixes = set()
    keys = set()
    histories: set[Path] = set()
    with (
        patch.object(swe_driver, "gettempdir", return_value=str(tmp_path)),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "get_request_id", return_value="1" * 32),
        swe_driver.fork_session(),
    ):
        for role, model, write in profiles:
            home = tmp_path / role.value
            home.mkdir()
            result = _capture(
                server,
                incoming,
                home,
                role,
                render_output_schema(model),
                write=write,
                text=role.value,
                histories=histories,
            )
            children.add(result["child"])
            keys.add(result["key"])
            assert result["has_shell"] == _digest(True)
            # 按真实传输顺序核对到公共消息为止的前缀，后续允许沙箱变更通知。
            items = [(k, v) for k, v in result.items() if k.startswith(("user_", "developer_"))]
            marker = _digest([{"type": "input_text", "text": "shared "}])
            (index,) = [i for i, (_, v) in enumerate(items) if v == marker]
            assert items[index][0].startswith("user_")
            prefixes.add((result["tools"], result["settings"], tuple(items[: index + 1])))
            for candidate, _, _ in profiles:
                private = _digest([{"type": "input_text", "text": candidate.value}])
                assert sum(value == private for _, value in items) == int(candidate == role)
            assert items[-1][1] == _digest([{"type": "input_text", "text": role.value}])
        (history,) = histories
        # 只比对虚构消息的摘要。CLI 自己也会提供 user 环境信息。
        messages = [
            _digest(item["payload"]["content"])
            for line in history.read_bytes().splitlines()
            if (item := json.loads(line))["type"] == "response_item"
            and item["payload"].get("role") == "user"
        ]
        assert messages.count(marker) == 1 and messages[-1] == marker
        assert history.is_relative_to(tmp_path / "JobPilot")
    assert not list((tmp_path / "JobPilot").iterdir())
    assert len(children) == len(profiles)
    assert len(keys) == len(prefixes) == 1
    assert incoming.empty()
