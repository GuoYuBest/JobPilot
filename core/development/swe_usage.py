"""SWE 临时会话中按响应计量，只保留数字和固定分类。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from os.path import commonprefix
from time import perf_counter_ns
from typing import Any, Literal, NamedTuple

from core.logger.command_labels import parse_command

type StageName = Literal["search", "read", "edit", "verify", "mixed", "other", "final"]


class Sample(NamedTuple):
    stage: StageName
    elapsed_ms: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int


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
    if kind == "commandExecution":
        _, labels = parse_command(item.get("command"))
        if labels:
            return {_action_stage(a) for a in labels.split("、")}
        actions = item.get("commandActions")
        if isinstance(actions, list) and actions:
            official: dict[str, StageName] = {
                "read": "read",
                "listFiles": "search",
                "search": "search",
            }
            return {
                official.get(str(a.get("type")), "other") if isinstance(a, dict) else "other"
                for a in actions
            }
        return {"other"}
    if kind in ("userMessage", "agentMessage", "reasoning", "plan"):
        return set()
    return {"other"}


class TurnMeter:
    """一个临时线程只执行一轮。相同累计值的状态通知不切断区间。"""

    def __init__(self, role: str = "unknown") -> None:
        self.role = role
        self.prompt_chars: int | None = None
        self.prefix_chars: int | None = None
        self.repeated_chars: int | None = None
        self.cache_write_input_tokens: int | None = None
        self._last_writes = 0
        self.has_reliable_first = True
        self.samples: list[Sample] = []
        self._last_ns = perf_counter_ns()
        self._seen: set[str] = set()
        self._pending: set[StageName] = set()
        self._total = (0, 0, 0)
        self.is_valid = True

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
            self._pending.update(_stages(item))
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
        if total.get("totalTokens", current[0] + current[2]) != current[0] + current[2]:
            self.is_valid = False
            return
        writes = total.get("cacheWriteInputTokens")
        if writes is not None:
            if type(writes) is not int or not self._last_writes <= writes <= current[0]:
                self.is_valid = False
                return
            self._last_writes = writes
        if writes is not None or current != self._total:
            self.cache_write_input_tokens = writes
        if current == self._total:
            return
        inputs, cached, outputs = (x - y for x, y in zip(current, self._total, strict=True))
        if not 0 <= cached <= inputs or outputs < 0:
            self.is_valid = False
            return
        now = perf_counter_ns()
        stage: StageName = "mixed" if len(self._pending) > 1 else next(iter(self._pending), "final")
        last = usage.get("last") if isinstance(usage, dict) else None
        if isinstance(last, dict) and tuple(last.get(k) for k in fields) != (
            inputs,
            cached,
            outputs,
        ):
            stage = "other"
            if not self.samples:
                self.has_reliable_first = False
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


def start_meter(role: str = "unknown", prompt: str | None = None) -> TurnMeter:
    meters = _METERS.get()
    previous = _PROMPTS.get()
    if meters is None or previous is None:
        raise RuntimeError("未开启本题计量")
    meter = TurnMeter(role)
    if prompt is not None:
        # 只在本题本侧的内存里比较宿主可见文本。计量器及落盘结果均不保留正文。
        meter.prompt_chars = len(prompt)
        meter.prefix_chars = max((len(commonprefix((p, prompt))) for p in previous), default=0)
        seen = {line for p in previous for line in p.splitlines() if line.strip()}
        meter.repeated_chars = sum(len(line) for line in prompt.splitlines() if line in seen)
        previous.append(prompt)
    meters.append(meter)
    return meter
