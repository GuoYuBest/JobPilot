"""SWE 临时会话中按响应计量，只保留数字和固定分类。"""

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from os.path import commonprefix
from time import perf_counter_ns
from typing import Any, Literal, NamedTuple

from core.logger.command_labels import command_actions

TOOL_TYPES = {
    "commandExecution": "command_execution",
    "fileChange": "file_change",
    "mcpToolCall": "mcp_tool_call",
    "dynamicToolCall": "dynamic_tool_call",
    "webSearch": "web_search",
    "collabAgentToolCall": "collab_tool_call",
}

type StageName = Literal["search", "read", "edit", "verify", "mixed", "other", "final"]


class Sample(NamedTuple):
    stage: StageName
    elapsed_ms: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int


class _PromptParts(NamedTuple):
    root_chars: int
    reference_chars: int
    role_chars: int
    instructions_chars: int
    task_chars: int
    envelope_chars: int
    schema_chars: int


def _action_stage(action: str) -> StageName:
    if action in {
        "rg",
        "rg --files",
        "grep",
        "Select-String",
        "git grep",
        "git ls-files",
        "ls",
        "Get-ChildItem",
    }:
        return "search"
    if action in {
        "Get-Content",
        "cat",
        "git show",
        "git status",
        "git diff",
        "git log",
        "Get-Item",
        "Test-Path",
        "Get-Location",
    }:
        return "read"
    if action in {
        "Set-Content",
        "Add-Content",
        "New-Item",
        "Remove-Item",
        "Move-Item",
        "Copy-Item",
    } or action.endswith("ruff format"):
        return "edit"
    if action.startswith(
        ("npm run ", "npm test", "node --test", "tsc", "npx tsc", "git diff --check")
    ) or (set(action.split()) & {"pytest", "mypy", "ruff"}):
        return "verify"
    return "other"


def _stages(item: dict[str, Any]) -> set[StageName]:
    kind = item.get("type")
    if kind == "fileChange":
        return {"edit"}
    if kind == "webSearch":
        return {"search"}
    if kind == "commandExecution":
        stages = {_action_stage(a) for a in command_actions(item.get("command"))}
        actions = item.get("commandActions")
        if isinstance(actions, list):
            for action in actions:
                if not isinstance(action, dict):
                    continue
                if action.get("type") == "read":
                    stages.add("read")
                elif action.get("type") in ("listFiles", "search"):
                    stages.add("search")
        return stages or {"other"}
    return {"other"} if kind in TOOL_TYPES else set()


class TurnMeter:
    """按轮差分线程累计用量。相同累计值的状态通知不切断区间。"""

    def __init__(self, role: str = "unknown") -> None:
        self.role = role
        self.prompt_chars: int | None = None
        self.parts: _PromptParts | None = None
        self.prefix_chars: int | None = None
        self.repeated_chars: int | None = None
        self._prior_inputs = 0
        self._prior_writes: int | None = 0
        self._reported_writes: int | None = None
        self._last_writes = 0
        self._context_tokens: int | None = None
        self.has_reliable_first = True
        self.samples: list[Sample] = []
        self._last_ns = perf_counter_ns()
        self._seen: set[str] = set()
        self._pending: set[StageName] = set()
        self.tool_counts: Counter[str] | None = Counter()
        self._total = (0, 0, 0)
        self.is_valid = True

    @property
    def context_tokens(self) -> int | None:
        """只在本轮完整且最后一次响应可核实时提供预算依据。"""
        return self._context_tokens if self.is_complete and self.has_reliable_first else None

    @property
    def cache_write_input_tokens(self) -> int | None:
        if not self.samples or self._prior_writes is None or self._reported_writes is None:
            return None
        return self._reported_writes - self._prior_writes

    def resume_from(self, previous: "TurnMeter") -> None:
        """只复制同角色上一轮的数值基线，不继承工具、内容或响应计时。"""
        if (
            self.role != previous.role
            or previous.context_tokens is None
            or not self.is_valid
            or self._total != (0, 0, 0)
            or self._seen
            or self._pending
        ):
            raise ValueError("无法核实同角色上一轮用量或本轮已开始")
        self._total = previous._total
        self._prior_inputs = previous._total[0]
        self._prior_writes = previous._reported_writes
        self._last_writes = previous._last_writes

    def observe(self, method: str, params: dict[str, Any]) -> None:
        if method in ("item/started", "item/completed"):
            item = params.get("item")
            if not isinstance(item, dict):
                self.is_valid = False
                return
            key = item.get("id")
            if isinstance(key, str):
                if key in self._seen:
                    return
                self._seen.add(key)
            stages = _stages(item)
            self._pending.update(stages)
            if stages and self.tool_counts is not None:
                if not isinstance(key, str) or not key.strip():
                    # 缺少编号时无法在开始和结束之间去重，不发布本题工具次数。
                    self.tool_counts = None
                else:
                    self.tool_counts["total"] += 1
                    self.tool_counts.update(stages)
        if method != "thread/tokenUsage/updated":
            return
        usage = params.get("tokenUsage")
        total = usage.get("total") if isinstance(usage, dict) else None
        fields = ("inputTokens", "cachedInputTokens", "outputTokens")
        if not isinstance(total, dict) or any(
            type(total.get(k)) is not int or total[k] < 0 for k in fields
        ):
            self.is_valid = False
            return
        current = (total[fields[0]], total[fields[1]], total[fields[2]])
        count = total.get("totalTokens", current[0] + current[2])
        if type(count) is not int or count != current[0] + current[2]:
            self.is_valid = False
            return
        writes = total.get("cacheWriteInputTokens")
        if writes is not None:
            if (
                type(writes) is not int
                or not self._last_writes <= writes <= current[0]
                or (
                    self._prior_writes is not None
                    and writes - self._prior_writes > current[0] - self._prior_inputs
                )
            ):
                self.is_valid = False
                return
            self._last_writes = writes
        if writes is not None or current != self._total:
            self._reported_writes = writes
        if current == self._total:
            return
        inputs, cached, outputs = (x - y for x, y in zip(current, self._total, strict=True))
        if not 0 <= cached <= inputs or outputs < 0:
            self.is_valid = False
            return
        now = perf_counter_ns()
        stage: StageName = "mixed" if len(self._pending) > 1 else next(iter(self._pending), "final")
        last = usage.get("last") if isinstance(usage, dict) else None
        self._context_tokens = None
        if (
            isinstance(last, dict)
            and all(type(last.get(k)) is int for k in fields)
            and tuple(last[k] for k in fields) == (inputs, cached, outputs)
            and type(last.get("totalTokens", 0)) is int
            and last.get("totalTokens", inputs + outputs) == inputs + outputs
        ):
            if inputs:
                self._context_tokens = inputs + outputs
        elif last is not None or (self._prior_inputs and not self.samples):
            stage = "other"
            if not self.samples:
                self.has_reliable_first = False
                if self._prior_inputs:
                    # 线程可能在上轮之后产生了未计量的响应，不能把增量归给本轮。
                    self.is_valid = False
                    return
        self.samples.append(
            Sample(stage, (now - self._last_ns) // 1_000_000, inputs, cached, outputs)
        )
        self._pending.clear()
        self._total = current
        self._last_ns = now

    @property
    def is_complete(self) -> bool:
        return self.is_valid and bool(self.samples) and not self._pending


_METERS: ContextVar[list[TurnMeter] | None] = ContextVar("swe_meters", default=None)
_PROMPTS: ContextVar[list[str] | None] = ContextVar("swe_prompts", default=None)


@contextmanager
def measure_trial() -> Iterator[list[TurnMeter]]:
    meters: list[TurnMeter] = []
    token = _METERS.set(meters)
    prompts: list[str] = []
    scope = _PROMPTS.set(prompts)
    try:
        yield meters
    finally:
        prompts.clear()
        _PROMPTS.reset(scope)
        _METERS.reset(token)


def start_meter(
    role: str = "unknown", prompt: str | None = None, *, parts: dict[str, int] | None = None
) -> TurnMeter:
    meters = _METERS.get()
    previous = _PROMPTS.get()
    if meters is None or previous is None:
        raise RuntimeError("未开启本题计量")
    meter = TurnMeter(role)
    if prompt is not None:
        # 只在本题本侧的内存里比较宿主可见文本。计量器及落盘结果均不保留正文。
        meter.prompt_chars = len(prompt)
        if (
            type(parts) is dict
            and parts.keys() == set(_PromptParts._fields)
            and all(type(n) is int and 0 <= n < 2**53 for n in parts.values())
            and sum(parts.values()) - parts["schema_chars"] == meter.prompt_chars
        ):
            # 输出契约独立于提示词。只保存不可变计数，不保留外部字典。
            meter.parts = _PromptParts(**parts)
        meter.prefix_chars = max((len(commonprefix((p, prompt))) for p in previous), default=0)
        seen = {line for p in previous for line in p.splitlines() if line.strip()}
        meter.repeated_chars = sum(len(line) for line in prompt.splitlines() if line in seen)
        previous.append(prompt)
    meters.append(meter)
    return meter
