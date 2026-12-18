"""显式启用的本机 Codex 请求对照。仅比较字段，不推算服务端命中率。

JOBPILOT_CACHE_PROBE=1 时运行 uv run --locked pytest tests/test_swe_cache.py -s。
使用临时配置与合成文本，模拟端拒绝首个请求，不下发工具调用。输出仅列出相邻两次
请求变化的字段，消息编号为输入数组下标。不比较 CLI 客户端元数据或消息编号。
"""

import json
import os
import shutil
import subprocess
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

from core.development.agent_tools import tool_specs
from core.development.codex_model import codex_command, evaluation_workspace
from core.development.swe_driver import _Session
from core.development.swe_usage import TurnMeter
from core.intent import ExecutionReport, ReviewReport, TaskBreakdown
from core.intent.output_schema import render_output_schema
from core.intent.work_plan import IndependentTestReport, RequirementAnalysis
from core.logger.codex_events import CodexEvents
from core.roles import Role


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


def _summarize(body: dict[str, Any]) -> dict[str, bytes]:
    # 不保留凭据、文本、工具参数、缓存键或线程号。只比较同一批内的差异。
    items = body["input"]
    schema = body["text"]["format"].get("schema", {})
    if schema.get("title") == "RoleReply":
        _check_branches(schema)
    groups = {
        "key": body["prompt_cache_key"],
        "format": body["text"]["format"],
        "tools": items[0]["tools"],
        "settings": [body["model"], body["reasoning"], body["parallel_tool_calls"]],
    }
    for index, item in enumerate(items[1:], 1):
        if item["role"] not in ("user", "developer"):
            raise ValueError("未识别的消息角色")
        groups[f"{item['role']}_{index}"] = item["content"]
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
    legacy = RoleReply.model_json_schema(mode="validation")
    assert "handoff" not in legacy["$defs"]["ExecutionReport"]["required"]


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
    tools.reverse()
    assert _summarize(body)["tools"] != sample["tools"]
    with pytest.raises(ValueError, match="未识别"):
        _summarize(dict(body, input=[{"tools": []}, {"role": "secret"}]))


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
) -> dict[str, bytes]:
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
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(CODEX_HOME=str(home), HOME=str(home), USERPROFILE=str(home))
    with subprocess.Popen(
        session.args,
        cwd=root,
        env=env,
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
            assert snapshot["key"] == _digest(session.thread_id)
            return snapshot
        finally:
            timer.cancel()
            child.kill()


@pytest.mark.skipif(os.getenv("JOBPILOT_CACHE_PROBE") != "1", reason="需显式开启本机 CLI 对照")
def test_cli_cache_fields(tmp_path: Path) -> None:
    incoming: Queue[dict[str, bytes]] = Queue()

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            size = int(self.headers["Content-Length"])
            if self.path == "/v1/responses" and 0 < size < 1_000_000:
                incoming.put(_summarize(json.loads(self.rfile.read(size))))
            self.send_error(400)

    pm = Role.PROJECT_MANAGER
    dev = Role.BACKEND_DEVELOPER
    plan = render_output_schema(RequirementAnalysis)
    code = render_output_schema(ExecutionReport)
    shared = render_output_schema(RoleReply)
    with (
        evaluation_workspace("gpt-6.3-astra"),
        HTTPServer(("127.0.0.1", 0), Handler) as server,
        patch("core.logger.codex_events.log_event"),
    ):
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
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
        finally:
            server.shutdown()
            thread.join()
    assert server.fileno() == -1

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
