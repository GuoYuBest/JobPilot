"""SWE 专用的临时 App Server 会话。单次提交，通知只在内存中转换。"""

import json
import logging
import os
import subprocess
from collections import deque
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from core.intent.task_state import MonitoringInterruptedError
from core.logger import log_event
from core.logger.codex_events import CodexEvents

from .event_stream import READ_SIZE, EventLines
from .swe_usage import TurnMeter

type _Object = dict[str, Any]

_PROFILES = {
    "read-only": (":read-only", "readOnly"),
    "workspace-write": (":workspace", "workspaceWrite"),
}
_TOOLS = {
    "commandExecution": "command_execution",
    "fileChange": "file_change",
    "mcpToolCall": "mcp_tool_call",
    "dynamicToolCall": "dynamic_tool_call",
    "webSearch": "web_search",
    "collabAgentToolCall": "collab_tool_call",
}
_FIELDS = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "cachedInputTokens": "cached_input_tokens",
    "cacheWriteInputTokens": "cache_write_input_tokens",
    "reasoningOutputTokens": "reasoning_output_tokens",
}


def _encode(**message: object) -> bytes:
    return json.dumps(message, ensure_ascii=False).encode() + b"\n"


class _Session:
    def __init__(
        self, command: list[str], cwd: Path, prompt: bytes, events: CodexEvents, meter: TurnMeter
    ) -> None:
        # 只消费宿主 codex_command 生成的参数，拒绝不认识的新开关。
        if (
            command[1:6] != ["exec", "--ephemeral", "--json", "--color", "never"]
            or command[-1] != "-"
        ):
            raise ValueError("不支持的 SWE 入口")
        self.args = [command[0], "app-server", "--stdio"]
        options: dict[str, str] = {}
        for flag, value in zip(command[6:-1:2], command[7:-1:2], strict=True):
            if flag in ("-c", "--disable"):
                self.args.extend((flag, value))
            elif (
                flag in ("--cd", "--sandbox", "--model", "--output-last-message", "--output-schema")
                and flag not in options
            ):
                options[flag] = value
            else:
                raise ValueError("不支持的 SWE 参数")
        self.cwd = cwd
        self.model = options["--model"]
        self.profile, self.sandbox = _PROFILES[options["--sandbox"]]
        if Path(options["--cd"]) != cwd or f'default_permissions="{self.profile}"' not in self.args:
            raise ValueError("评测副本或权限不一致")
        self.output = (
            Path(options["--output-last-message"]) if "--output-last-message" in options else None
        )
        self.turn: _Object = {
            "input": [{"type": "text", "text": prompt.decode(), "text_elements": []}],
            "effort": "low",
        }
        if "--output-schema" in options:
            self.turn["outputSchema"] = json.loads(Path(options["--output-schema"]).read_bytes())
        self.events = events
        self.meter = meter
        self.thread_id = ""
        self.turn_id = ""
        self.reply = ""
        self.usage: _Object = {}
        self.items: dict[str, int] = {}
        self.pending_id = 1
        self.pending = _encode(
            id=1,
            method="initialize",
            params={
                "clientInfo": {"name": "jobpilot", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )

    def _respond(self, message: _Object) -> None:
        if (
            message.get("id") != self.pending_id
            or self.pending_id == 0
            or "method" in message
            or not isinstance(message.get("result"), dict)
        ):
            raise ValueError("评测协议请求或应答异常")
        result = message["result"]
        if self.pending_id == 1:
            self.pending = _encode(method="initialized") + _encode(
                id=2,
                method="thread/start",
                params={
                    "model": self.model,
                    "cwd": str(self.cwd),
                    "ephemeral": True,
                    "approvalPolicy": "never",
                    "permissions": self.profile,
                },
            )
            self.pending_id = 2
        elif self.pending_id == 2:
            sandbox = result["sandbox"]
            if (
                result["activePermissionProfile"]["id"] != self.profile
                or result["approvalPolicy"] != "never"
                or result["thread"]["ephemeral"] is not True
                or Path(result["cwd"]) != self.cwd
                or [Path(p) for p in result["runtimeWorkspaceRoots"]] != [self.cwd]
                or result["model"] != self.model
                or result["reasoningEffort"] != "low"
                or sandbox["type"] != self.sandbox
                or sandbox.get("networkAccess", False) is not False
                or sandbox.get("writableRoots")
            ):
                raise ValueError("无法确认副本、模型或权限隔离")
            self.thread_id = result["thread"]["id"]
            if not self.thread_id:
                raise ValueError("缺少评测会话编号")
            self.events.handle_line(_encode(type="thread.started"))
            self.pending = _encode(
                id=3, method="turn/start", params=dict(self.turn, threadId=self.thread_id)
            )
            self.pending_id = 3
        else:
            self._check_turn(result["turn"]["id"])
            self.pending_id = 0

    def _check_turn(self, turn_id: str) -> None:
        if not turn_id or (self.turn_id and self.turn_id != turn_id):
            raise ValueError("评测轮次不匹配")
        self.turn_id = turn_id

    def _item(self, method: str, item: _Object) -> None:
        kind = item["type"]
        if (
            method == "item/completed"
            and kind == "agentMessage"
            and item.get("phase") in ("final_answer", None)
        ):
            self.reply = item["text"]
        if kind not in _TOOLS:
            return
        # 沿用现有 CLI 的事件字段及脱敏工具分类，不持久化原始工具调用。
        index = self.items.setdefault(item["id"], len(self.items))
        translated = dict(
            item,
            type=_TOOLS[kind],
            id=f"item_{index}",
            exit_code=item.get("exitCode"),
            aggregated_output=item.get("aggregatedOutput"),
        )
        self.events.handle_line(_encode(type=method.replace("/", "."), item=translated))

    def receive(self, line: bytes) -> None:
        message = json.loads(line)
        if "id" in message:
            self._respond(message)
            return
        method = message["method"]
        params = message.get("params", {})
        if not self.thread_id or params.get("threadId") != self.thread_id:
            return
        if method == "model/rerouted":
            raise ValueError("评测模型发生改派")
        if method in ("turn/started", "turn/completed"):
            self._check_turn(params["turn"]["id"])
        elif params.get("turnId"):
            self._check_turn(params["turnId"])
        if method in ("thread/tokenUsage/updated", "item/started", "item/completed"):
            self.meter.observe(method, params)
        if method == "turn/started":
            self.events.handle_line(_encode(type="turn.started"))
        elif method in ("item/started", "item/completed"):
            self._item(method, params["item"])
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage")
            total = usage.get("total") if isinstance(usage, dict) else None
            self.usage = {}
            if (
                isinstance(total, dict)
                and all(
                    type(total.get(k)) is int and 0 <= total[k] < 2**63
                    for k in ("inputTokens", "cachedInputTokens", "outputTokens")
                )
                and total["inputTokens"] > 0
                and total["cachedInputTokens"] <= total["inputTokens"]
            ):
                self.usage = {snake: total[key] for key, snake in _FIELDS.items() if key in total}
        elif method == "turn/completed":
            if self.pending_id or params["turn"]["status"] != "completed":
                self.events.handle_line(_encode(type="turn.failed"))
                raise RuntimeError("Codex 本轮失败")
            if not self.meter.is_complete:
                self.usage = {}
            self.events.handle_line(_encode(type="turn.completed", usage=self.usage))
        elif method == "error":
            if params.get("willRetry") is False:
                self.events.handle_line(_encode(type="turn.failed"))
                raise RuntimeError("Codex 本轮失败")
            self.events.handle_line(_encode(type="error"))


def _exchange(
    child: subprocess.Popen[bytes], session: _Session, warning_seconds: int, timeout: int | None
) -> None:
    source, target = child.stdout, child.stdin
    if source is None or target is None:
        raise OSError("缺少执行管道")
    os.set_blocking(source.fileno(), False)
    os.set_blocking(target.fileno(), False)
    entries: deque[bytes] = deque()
    lines = EventLines(entries.append)
    started = last = monotonic()
    has_warned = False
    while not session.events.has_completed:
        if timeout is not None and monotonic() - started >= timeout:
            raise subprocess.TimeoutExpired("codex", timeout)
        chunk = source.read(READ_SIZE)
        if chunk:
            lines.feed(chunk)
            if lines.has_dropped_lines:
                raise OSError("评测协议存在缺失事件")
            while entries:
                session.receive(entries.popleft())
                if session.events.has_failed:
                    raise RuntimeError("Codex 本轮失败")
            last = monotonic()
            has_warned = False
        elif chunk == b"" or child.poll() is not None:
            raise OSError("执行通道提前关闭")
        elif not has_warned and (silent := monotonic() - last) >= warning_seconds:
            log_event(
                "execution.silent",
                "执行暂无新事件，继续观察",
                role=session.events.role,
                level=logging.WARNING,
                elapsed_ms=round(silent * 1000, 2),
            )
            has_warned = True
        if session.pending:
            written = target.write(session.pending)
            if written:
                session.pending = session.pending[written:]
                continue
        if not chunk:
            sleep(0.02)
    target.close()
    if child.wait(timeout=10) != 0:
        raise subprocess.CalledProcessError(child.returncode, "codex")


def run_metered(
    command: list[str],
    *,
    prompt: bytes,
    cwd: Path,
    env: dict[str, str],
    events: CodexEvents,
    warning_seconds: int,
    timeout: int | None,
    meter: TurnMeter,
) -> None:
    """单次发送，按原执行权限监测，在临时会话完成且正常退出后才交付回复。"""
    try:
        session = _Session(command, cwd, prompt, events, meter)
        with subprocess.Popen(
            session.args,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            shell=False,
        ) as child:
            try:
                _exchange(child, session, warning_seconds, timeout)
            finally:
                if child.poll() is None:
                    child.kill()
        if session.output is not None:
            with session.output.open("x", encoding="utf8") as fp:
                fp.write(session.reply)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
        log_event("stream.failed", "执行通道中断", role=events.role, level=logging.ERROR)
        raise MonitoringInterruptedError("执行通道中断") from None
