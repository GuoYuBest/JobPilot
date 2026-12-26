"""SWE 临时会话中按响应计量，只保留数字和固定分类。"""

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from os.path import commonprefix
from time import perf_counter_ns
from typing import Any, NamedTuple

from .swe_tools import TOOL_TYPES as TOOL_TYPES
from .swe_tools import StageName as StageName
from .swe_tools import ToolReading, ToolStage, display_actions, response_stage


class Sample(NamedTuple):
    stage: StageName
    elapsed_ms: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int


@dataclass(slots=True)
class _Activity:
    """用量边界时待完成的命令数，其余为该段观测到的事件数。"""

    pending_commands: int = 0
    completed_commands: int = 0
    pending_dynamic: int = 0
    completed_dynamic: int = 0
    queued_replies: int = 0
    unaccompanied_usage: int = 0
    commentary: int = 0
    final_answer: int = 0
    other_messages: int = 0
    terminal_interactions: int = 0


class _PromptParts(NamedTuple):
    root_chars: int
    reference_chars: int
    role_chars: int
    instructions_chars: int
    task_chars: int
    envelope_chars: int
    schema_chars: int


class ResponseClock:
    """共享同一进程的用量边界，交错响应只分配一次墙钟时间。"""

    def __init__(self) -> None:
        self._last_ns = perf_counter_ns()

    def take_elapsed_ms(self) -> int:
        now = perf_counter_ns()
        elapsed_ms = (now - self._last_ns) // 1_000_000
        self._last_ns = now
        return elapsed_ms


class TurnMeter:
    """按轮差分线程累计用量。相同累计值的状态通知不切断区间。"""

    def __init__(self, role: str = "unknown", *, clock: ResponseClock | None = None) -> None:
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
        self.activity: list[_Activity] | None = []
        self._activity = _Activity()
        self._message_phases: dict[str, str] = {}
        self.clock = clock or ResponseClock()
        self._seen: dict[str, tuple[ToolReading, int, int]] = {}
        self._pending: set[ToolStage] = set()
        self._tools: list[ToolReading] = []
        self.response_tools: list[list[ToolReading]] = []
        self.has_reliable_trace = True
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
        """只复制同角色上一轮或公共预热的数值基线，不继承工具、内容或响应计时。"""
        if (
            self.role != previous.role and previous.role != "warmup"
        ) or previous.context_tokens is None:
            raise ValueError("无法核实同角色上一轮用量或本轮已开始")
        self.resume_counts(previous._total, previous._reported_writes, previous._last_writes)

    def resume_counts(
        self, totals: tuple[int, int, int], cache_writes: int | None, min_cache_writes: int = 0
    ) -> None:
        """仅在新轮次装入由宿主核实的历史累计数值。"""
        if not self.is_valid or self._total != (0, 0, 0) or self._seen or self._pending:
            raise ValueError("无法核实同角色上一轮用量或本轮已开始")
        self._total = totals
        self._prior_inputs = totals[0]
        self._prior_writes = cache_writes
        self._last_writes = min_cache_writes

    def _observe_tool(self, item: dict[str, Any], completed: bool) -> None:
        kind = item.get("type")
        if not isinstance(kind, str) or kind not in TOOL_TYPES:
            return
        key = item.get("id")
        if not isinstance(key, str) or not key.strip():
            self._pending.update(ToolReading.from_item(item).stages)
            self.tool_counts = None
            return
        if key in self._message_phases:
            self.activity = None
        when = perf_counter_ns()
        previous = self._seen.get(key)
        if previous is not None:
            tool, started, position = previous
            if kind != tool.kind:
                self.tool_counts = None
            elif completed and tool.status == "incomplete":
                if kind == "commandExecution":
                    self._activity.pending_commands -= 1
                    self._activity.completed_commands += 1
                    self._recover_command(tool, position, item)
                elif kind == "dynamicToolCall":
                    self._activity.pending_dynamic -= 1
                    self._activity.completed_dynamic += 1
                tool.complete(item, (when - started) // 1_000_000)
            return
        tool = ToolReading.from_item(item)
        if kind == "dynamicToolCall":
            if completed:
                self._activity.completed_dynamic += 1
            else:
                self._activity.pending_dynamic += 1
        if kind == "commandExecution":
            if completed:
                self._activity.completed_commands += 1
            else:
                self._activity.pending_commands += 1
        self._seen[key] = tool, when, len(self.samples)
        self._pending.update(tool.stages)
        self._tools.append(tool)
        if self.tool_counts is not None:
            self.tool_counts["total"] += 1
            self.tool_counts.update(tool.stages)
        if completed:
            tool.complete(item, None)

    def _recover_command(self, tool: ToolReading, position: int, item: dict[str, Any]) -> None:
        # 命令和协议动作可能分两次提供。只合并同编号证据，仍归首次出现的响应。
        if self.tool_counts is None or not self.has_reliable_trace:
            return
        details = ToolReading.from_item(item)
        if not details.actions and details.subtypes == ["other_tool"]:
            return
        if tool.actions or tool.subtypes != ["other_tool"]:
            details.actions = display_actions(tool.actions + details.actions)
            details.subtypes = sorted(set(tool.subtypes).union(details.subtypes))
            details.stages = sorted(set(tool.stages).union(details.stages))
        tool.actions, tool.subtypes = details.actions, details.subtypes
        if tool.stages == details.stages:
            return
        self.tool_counts.subtract(tool.stages)
        self.tool_counts.update(details.stages)
        tool.stages = details.stages
        if position == len(self.samples):
            self._pending = {stage for entry in self._tools for stage in entry.stages}
        else:
            stages = {stage for entry in self.response_tools[position] for stage in entry.stages}
            self.samples[position] = self.samples[position]._replace(stage=response_stage(stages))

    def _observe_message(self, item: dict[str, Any]) -> None:
        key = item.get("id")
        if not isinstance(key, str) or not key.strip() or key in self._seen:
            self.activity = None
            return
        phase = item.get("phase")
        if phase not in ("commentary", "final_answer"):
            phase = "other"
        if key in self._message_phases:
            if self._message_phases[key] != phase:
                self.activity = None
            return
        self._message_phases[key] = phase
        if phase == "commentary":
            self._activity.commentary += 1
        elif phase == "final_answer":
            self._activity.final_answer += 1
        else:
            self._activity.other_messages += 1

    def record_queued_replies(self, count: int) -> None:
        """工具结果已加入宿主发送队列，不能推断 CLI 或模型已收到。"""
        self._activity.queued_replies += count

    def observe(self, method: str, params: dict[str, Any]) -> None:
        if method == "item/commandExecution/terminalInteraction":
            # 仅统计通知，不能据此推断轮询或读取终端输入。
            self._activity.terminal_interactions += 1
            return
        if method in ("item/started", "item/completed"):
            item = params.get("item")
            if not isinstance(item, dict):
                self.is_valid = False
                return
            if method == "item/completed" and item.get("type") == "agentMessage":
                self._observe_message(item)
            else:
                self._observe_tool(item, method == "item/completed")
            return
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
        stage = response_stage(self._pending)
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
            self.has_reliable_trace = False
            if not self.samples:
                self.has_reliable_first = False
                if self._prior_inputs:
                    # 线程可能在上轮之后产生了未计量的响应，不能把增量归给本轮。
                    self.is_valid = False
                    return
        self.samples.append(Sample(stage, self.clock.take_elapsed_ms(), inputs, cached, outputs))
        self.response_tools.append(self._tools)
        if self.activity is not None:
            row = self._activity
            # 无新工具的用量段未必有最终答复。保留实测用量，不把空段当成可删除调用。
            if not self._tools and not any(
                (
                    row.pending_commands,
                    row.completed_commands,
                    row.pending_dynamic,
                    row.completed_dynamic,
                    row.queued_replies,
                    row.commentary,
                    row.final_answer,
                    row.other_messages,
                    row.terminal_interactions,
                )
            ):
                row.unaccompanied_usage = 1
            self.activity.append(self._activity)
            self._activity = _Activity(
                pending_commands=row.pending_commands, pending_dynamic=row.pending_dynamic
            )
        self._tools = []
        self._pending.clear()
        self._total = current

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
    role: str = "unknown",
    prompt: str | None = None,
    *,
    parts: dict[str, int] | None = None,
    clock: ResponseClock | None = None,
) -> TurnMeter:
    meters = _METERS.get()
    previous = _PROMPTS.get()
    if meters is None or previous is None:
        raise RuntimeError("未开启本题计量")
    meter = TurnMeter(role, clock=clock)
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
