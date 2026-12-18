"""单轮公共历史预热，以及可选的独立代码定位。"""

import json
import subprocess
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from typing import override

from pydantic import BaseModel, ConfigDict

from workbench.logger import is_request_tracked, log_event
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_usage import Sample, TurnMeter, start_meter
from workbench.tools.file_snapshot import read_snapshot
from workbench.workflow.intent.output_schema import render_output_schema
from workbench.workflow.intent.task_state import MonitoringInterruptedError

from .swe_driver import (
    _SOURCE,
    _WARM_TOOL_FLAGS,
    _exchange,
    _finish,
    _open_child,
    _Session,
    needs_code_map,
    prepare_fork,
)


class Ack(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    ack: bool


_CONFIRM = "本轮仅确认收到公共资料，不执行任务，禁止调用工具。只返回 ack 为 true 的 JSON。"


def run_confirmation(
    session: _Session, env: dict[str, str], schema: type[BaseModel], *, timeout: int = 90
) -> Sample:
    if session.can_write or not is_request_tracked(session.request_id):
        raise ValueError("确认轮次要求只读且监测有效")
    session.turn["outputSchema"] = json.loads(render_output_schema(schema))
    with ExitStack() as stack:
        child = _open_child(stack, session, env)
        _exchange(child, session, warning_seconds=30, timeout=timeout)
        _finish(child)
    meter = session.meter
    if (
        not session.events.has_completed
        or session.events.has_failed
        or not is_request_tracked(session.request_id)
        or meter.context_tokens is None
        or len(meter.samples) != 1
        or meter.tool_counts is None
        or meter.tool_counts["total"]
        or not all(schema.model_validate_json(session.reply).model_dump().values())
    ):
        raise ValueError("无法确认单次无工具推理及用量")
    return meter.samples[0]


def isolated_command(command: list[str], home: Path) -> list[str]:
    """父会话的索引和日志与登录目录隔离。"""
    if command[-1] != "-":
        raise ValueError("预热入口不符")
    local = json.dumps(str(home), ensure_ascii=False)
    return [
        *command[:-1],
        "-c",
        f"sqlite_home={local}",
        "-c",
        f"log_dir={local}",
        *_WARM_TOOL_FLAGS,
        "-",
    ]


class _CodeMapSession(_Session):
    @override
    def receive(self, line: bytes) -> None:
        # 在下一次写管道前停止，包含握手后监测失效和 CLI 声明可重试的错误。
        message = json.loads(line)
        method = message.get("method")
        if method == "error":
            raise ValueError("代码定位收到错误")
        if method in ("item/started", "item/completed"):
            kind = message["params"]["item"]["type"]
            if kind not in ("userMessage", "reasoning", "agentMessage"):
                raise ValueError("代码定位只允许消息")
        super().receive(line)
        if not is_request_tracked(self.request_id):
            raise MonitoringInterruptedError("代码定位监测中断")


def run_code_map(
    command: list[str],
    root: Path,
    env: dict[str, str],
    prompt: str,
    *,
    schema: type[BaseModel],
    timeout: int,
) -> str:
    """预热前独立定位一次。子目录随本次评测清理，失败也不能重新进入。"""
    source = _SOURCE.get()
    if source is None or not needs_code_map() or source.identity is not None:
        raise MonitoringInterruptedError("代码定位范围无效")
    try:
        home = source.home / "code-map"
        home.mkdir()
        if not prompt.strip() or "mcp_servers={}" not in command:
            raise ValueError("缺少定位材料或工具隔离")
        isolated = isolated_command(command, home)
        isolated[-1:-1] = ["--disable", "view_image", "--disable", "browser_use_external"]
        parts = dict(
            root_chars=0,
            reference_chars=len(prompt),
            role_chars=0,
            instructions_chars=0,
            task_chars=0,
            envelope_chars=0,
            schema_chars=len(render_output_schema(schema)),
        )
        meter = start_meter("warmup", prompt, parts=parts)
        session = _CodeMapSession(isolated, root, prompt.encode(), CodexEvents(None), meter)
        log_event(
            "codex.requested",
            "工作台代码定位",
            sandbox="read-only",
            model=session.model,
            model_source="requested",
        )
        run_confirmation(session, env, schema, timeout=timeout)
        return session.reply
    except (
        OSError,
        ValueError,
        LookupError,
        AttributeError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        raise MonitoringInterruptedError("工作台代码定位未确认") from None


def confirm_parent(
    command: list[str],
    root: Path,
    env: dict[str, str],
    shared: str,
    meter: TurnMeter,
    *,
    timeout: int = 90,
) -> _Session:
    source = _SOURCE.get()
    if source is None or source.identity is not None or not shared:
        raise ValueError("缺少独立预热范围或重复预热")
    parent = _Session(
        command,
        root,
        (shared + _CONFIRM).encode(),
        CodexEvents(None),
        meter,
        shared,
    )
    parent.resume_source = True
    if source.warm:
        log_event(
            "codex.requested",
            "工作台公共资料预热",
            sandbox="read-only",
            model=parent.model,
            model_source="requested",
        )
    prepare_fork(parent, warning_seconds=10, timeout=min(20, timeout))
    path = parent.history_path
    if not path:
        raise ValueError("缺少公共历史")
    run_confirmation(parent, env, Ack, timeout=timeout)
    raw = read_snapshot(path, 4 * 1024**2)
    lines = raw.splitlines()
    header, tail = json.loads(lines[0]), json.loads(lines[-1])
    if (
        header["type"] != "session_meta"
        or header["payload"]["id"] != parent.thread_id
        or tail["type"] != "event_msg"
        or tail["payload"]["type"] != "task_complete"
        or tail["payload"]["turn_id"] != parent.turn_id
    ):
        raise ValueError("未确认父轮完成，停止分叉")
    source.digest = sha256(raw).digest()
    if source.warm:
        source.baseline = parent
    return parent


def warm_workbench(
    command: list[str],
    root: Path,
    env: dict[str, str],
    shared: str,
    *,
    root_chars: int,
    instruction_chars: int,
    timeout: int,
) -> None:
    source = _SOURCE.get()
    if source is None or not source.warm or source.identity is not None:
        raise ValueError("预热范围无效")
    parts = dict(
        root_chars=root_chars,
        reference_chars=0,
        role_chars=0,
        instructions_chars=instruction_chars + len(_CONFIRM),
        task_chars=0,
        envelope_chars=len(shared) - root_chars - instruction_chars,
        schema_chars=len(render_output_schema(Ack)),
    )
    meter = start_meter("warmup", shared + _CONFIRM, parts=parts)
    try:
        confirm_parent(
            isolated_command(command, source.home), root, env, shared, meter, timeout=timeout
        )
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
        raise MonitoringInterruptedError("工作台预热未确认") from None
