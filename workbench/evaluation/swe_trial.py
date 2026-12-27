"""本机 SWE 直连作答与历史评测回执。只向独立题目快照交付补丁。"""

import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from time import perf_counter
from typing import Literal, override

from langchain_core.prompts import PromptTemplate
from langchain_core.runnables import RunnableLambda
from langsmith import tracing_context
from pydantic import Field, ValidationError

from backend.config import get_development_settings
from workbench.logger.codex_events import CodexEvents
from workbench.logger.llm_log import get_llm_log_directory
from workbench.logger.retrieval_metrics import Decision
from workbench.logger.swe_usage import TurnMeter, measure_trial, start_meter
from workbench.models.codex_workspace import (
    build_child_environment,
    codex_command,
    evaluation_workspace,
    resolve_codex_cli,
)
from workbench.models.swe_driver import run_metered
from workbench.monitor.backend.event_feed import iter_history
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.monitor.backend.swe_api import CacheCall, Outcome, Stage, ToolCounts

from .swe_dataset import TASKS, Task, base_commit, extract_patch, prepare
from .trial_metrics import TrialMetrics, trial_materials, trial_usage

type Arm = Literal["direct", "platform"]
RECEIPT_BYTES = 1024 * 1024


class TrialReceipt(Outcome):
    native_agents: bool = Field(default=False, exclude_if=lambda value: not value)
    runtime_policy: bool = Field(default=False, exclude_if=lambda value: not value)
    patch_sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


_DIRECT = PromptTemplate.from_template(
    "你是独立编程助手 Codex。本次只做这道题，自行实现并验证，勿分派。\n{task}"
)
_NATIVE = PromptTemplate.from_template(
    "你是编程助手 Codex。本次只做这道题，明确要求通过 Codex 原生多 Agent 协作。"
    "你负责实现和自检，完成后用 spawn_agent 启动第一名子 Agent 独立执行相关离线验证，"
    "等待通过后再启动第二名子 Agent 只读审查本题差异并等待结果。只启动这两名子 Agent，"
    "沿用同一模型和 low 推理强度。向他们传达题目限制，禁止子 Agent 修改文件、"
    "再分派或访问副本外的项目和历史。你核对结果后交付。\n{task}"
)


class _DirectEvents(CodexEvents):
    def __init__(self) -> None:
        super().__init__(None)
        self.usage: list[tuple[int | None, int | None]] = []

    @override
    def handle_line(self, line: bytes) -> None:
        super().handle_line(line)
        try:
            event = json.loads(line)
            if event.get("type") == "turn.completed":
                usage = event["usage"]
                self.usage.append((usage.get("input_tokens"), usage.get("output_tokens")))
        except (ValueError, KeyError, AttributeError, RecursionError):
            self.usage.append((None, None))


def _total(values: list[int | None]) -> int | None:
    if not values or any(type(n) is not int or n < 0 for n in values):
        return None
    return sum(n for n in values if n is not None)


def _direct(
    task: Task, root: Path, *, native_agents: bool = False
) -> tuple[int | None, int | None]:
    settings = get_development_settings()
    cwd, args = codex_command(resolve_codex_cli(settings), True, native_agents=native_agents)
    if cwd != root or not settings.enabled or not settings.allow_writes:
        raise RuntimeError("评测工作区或授权无效")
    if os.name == "nt":
        args.extend(["-c", "allow_login_shell=false"])
        for name, value in (
            ("GIT_OPTIONAL_LOCKS", "0"),
            ("PYTHONDONTWRITEBYTECODE", "1"),
            ("UV_NO_CACHE", "1"),
        ):
            args.extend(["-c", f'shell_environment_policy.set.{name}="{value}"'])
    events = _DirectEvents()

    def invoke(prompt: str) -> None:
        run_metered(
            args + ["-"],
            prompt=prompt.encode(),
            cwd=cwd,
            env=build_child_environment(),
            events=events,
            warning_seconds=settings.execution_silence_warning_seconds,
            timeout=None,
            meter=start_meter("direct", None if native_agents else prompt),
        )

    with tracing_context(enabled=False):
        prompt = (
            _NATIVE.format(task=task.build_prompt(native_agents=True))
            if native_agents
            else _DIRECT.format(task=task.prompt)
        )
        RunnableLambda(invoke).invoke(prompt)
    if not events.has_completed or events.has_failed:
        raise RuntimeError("直接调用未确认")
    return _total([a for a, _ in events.usage]), _total([b for _, b in events.usage])


def read_trial_events(request_id: str) -> tuple[list[MonitorEvent], bool]:
    directory = get_llm_log_directory(get_development_settings().logging)
    events: list[MonitorEvent] = []
    damaged = False
    for e in iter_history(directory):
        if e and e.request_id == request_id:
            events.append(e)
        elif e is None and events and events[-1].event != "request.finished":
            damaged = True
    return events, damaged


def _tokens(
    request_id: str, metrics: TrialMetrics | None, attempts: list[Decision] | None
) -> tuple[int | None, int | None]:
    events, damaged = read_trial_events(request_id)
    if not damaged and metrics and metrics.conditions.supports_materials:
        metrics.material_usage = trial_materials(events, request_id, metrics.build)
    if not damaged and metrics and attempts is not None:
        metrics.gemma_usage = trial_usage(
            events, request_id, attempts, runtime=metrics.conditions.policy == "runtime"
        )
    turns = [e for e in events if e.event == "turn.completed"]
    if len(turns) != sum(e.event == "codex.requested" for e in events):
        return None, None
    return _total([e.input_tokens for e in turns]), _total([e.output_tokens for e in turns])


def omit_tool_subtypes(result: Outcome) -> None:
    """容量不足时先省略可选的二级标签，保留工具、响应序列和用量。"""
    for turn in result.tool_trace or ():
        for response in turn.responses:
            for tool in response.tools:
                tool.subtypes = None


def _record_tools(result: TrialReceipt, meters: list[TurnMeter]) -> None:
    # 以既有响应下标分组。合并的用量通知、缺少编号等均不猜测对应关系。
    if not result.tool_counts or not all(m.has_reliable_trace for m in meters):
        return
    trace = [
        {
            "role": meter.role,
            "responses": [
                {**sample._asdict(), "tools": [asdict(tool) for tool in tools]}
                for sample, tools in zip(meter.samples, meter.response_tools, strict=True)
            ],
        }
        for meter in meters
    ]
    try:
        checked = TrialReceipt.model_validate({**result.model_dump(), "tool_trace": trace})
        if len(checked.model_dump_json().encode()) > RECEIPT_BYTES:
            omit_tool_subtypes(checked)
            print("回执超限，已省略工具子类。", file=sys.stderr)
        if len(checked.model_dump_json().encode()) <= RECEIPT_BYTES:
            result.tool_trace = checked.tool_trace
            return
    except ValidationError:
        print("工具明细未通过一致性检查，已保留原有成绩与计量。", file=sys.stderr)
        return
    print("工具明细超过回执大小限制，已保留原有成绩与计量。", file=sys.stderr)


def _record_stages(result: TrialReceipt, meters: list[TurnMeter], dest: Path) -> None:
    if not meters or not all(m.is_complete for m in meters):
        return
    samples = [s for m in meters for s in m.samples]
    if (
        sum(s.input_tokens for s in samples) != result.input_tokens
        or sum(s.output_tokens for s in samples) != result.output_tokens
        or sum(s.elapsed_ms for s in samples) > result.elapsed_ms
    ):
        return
    stages = []
    for name in dict.fromkeys(s.stage for s in samples):
        group = [s for s in samples if s.stage == name]
        stages.append(
            Stage(
                stage=name,
                elapsed_ms=sum(s.elapsed_ms for s in group),
                input_tokens=sum(s.input_tokens for s in group),
                cached_input_tokens=sum(s.cached_input_tokens for s in group),
                output_tokens=sum(s.output_tokens for s in group),
                responses=len(group),
            )
        )
    # 保存调用及响应的先后顺序，禁止写入命令、路径、原文及事件。
    turns = [[s._asdict() for s in m.samples] for m in meters]
    (dest / "usage.json").write_text(json.dumps(turns, indent=2), encoding="utf8")
    result.stages = stages
    counts: Counter[str] = Counter()
    for meter in meters:
        if meter.tool_counts is None:
            break
        counts.update(meter.tool_counts)
    else:
        result.tool_counts = ToolCounts.model_validate(
            {name: counts[name] for name in ToolCounts.model_fields}
        )
    if len(meters) <= 64 and all(m.has_reliable_first for m in meters):
        result.cache_calls = [
            CacheCall(
                role=m.role,
                responses=len(m.samples),
                first_elapsed_ms=m.samples[0].elapsed_ms,
                first_input_tokens=m.samples[0].input_tokens,
                first_cached_input_tokens=m.samples[0].cached_input_tokens,
                input_tokens=sum(s.input_tokens for s in m.samples),
                cached_input_tokens=sum(s.cached_input_tokens for s in m.samples),
                cache_write_input_tokens=m.cache_write_input_tokens,
                prompt_chars=m.prompt_chars,
                prefix_chars=m.prefix_chars,
                repeated_chars=m.repeated_chars,
            )
            for m in meters
        ]
        _record_tools(result, meters)
        if result.tool_trace:
            activity = [
                [asdict(row) for row in m.activity] for m in meters if m.activity is not None
            ]
            if len(activity) == len(meters):
                try:
                    (dest / "activity.json").write_text(
                        json.dumps(activity, indent=2), encoding="utf8"
                    )
                except OSError:
                    print("响应活动明细未能完整写入，请勿使用本次活动数据。", file=sys.stderr)
        # 与 usage.json 和 cache_calls 按调用下标对应，任一缺测都不输出部分记录。
        parts = [m.parts._asdict() for m in meters if m.parts is not None]
        if len(parts) == len(meters):
            try:
                (dest / "context.json").write_text(json.dumps(parts, indent=2), encoding="utf8")
            except OSError:
                # 附加诊断不可使已取得的补丁失去判分资格。
                print("首轮上下文明细未能完整写入，请勿使用本次分段数据。", file=sys.stderr)


def attempt(
    task: Task,
    base: str,
    model: str,
    arm: Arm,
    dest: Path,
    *,
    resume_access: tuple[str, int] | None = None,
    fork: bool = False,
    warm_fork: bool = False,
    code_map: bool = False,
    runtime_policy: bool = False,
    native_agents: bool = False,
    gemma_only: bool = False,
    force_gemma: bool = False,
    rag: bool = False,
    rag_learning: bool = False,
) -> Outcome:
    """一次有明确授权的调用。拒绝复用旧目录，也不根据模型消息决定是否重发。"""
    if arm == "platform" or any(
        (
            resume_access,
            fork,
            warm_fork,
            code_map,
            runtime_policy,
            gemma_only,
            force_gemma,
            rag,
            rag_learning,
        )
    ):
        raise ValueError("旧工作台角色的 SWE 运行和续跑已退役")
    if task not in TASKS or base != base_commit(task) or arm != "direct":
        raise ValueError("未知评测输入")
    if native_agents and task.id != "JP-001":
        raise ValueError("原生多 Agent 仅限新 JP-001 直连作答")
    dest.mkdir()
    result = TrialReceipt(
        native_agents=native_agents,
        status="error",
        elapsed_ms=0,
        input_tokens=None,
        output_tokens=None,
        fixed=None,
        retained=None,
        reason="尚未完成准备",
        request_id=None,
    )
    started = perf_counter()
    try:
        with measure_trial() as meters:
            outcome = _collect(task, base, model, dest, result)
        _record_stages(result, meters, dest)
        if native_agents and not (
            result.cache_calls and result.tool_trace and len(result.tool_trace) == 3
        ):
            raise ValueError("原生多 Agent 计量明细不完整")
        return outcome
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        result.patch_sha256 = None
        result.elapsed_ms = round((perf_counter() - started) * 1000)
        result.reason = f"评测执行或清理异常（{type(error).__name__}），请核查原记录。"
        raise
    finally:
        (dest / "receipt.json").write_text(result.model_dump_json(), encoding="utf8")


def _collect(task: Task, base: str, model: str, dest: Path, result: TrialReceipt) -> Outcome:
    with evaluation_workspace(model) as root:
        prepare(root, base, task)
        print(task.id, "direct", "ready", flush=True)
        started = perf_counter()
        result.input_tokens, result.output_tokens = (
            _direct(task, root, native_agents=True) if result.native_agents else _direct(task, root)
        )
        result.elapsed_ms = round((perf_counter() - started) * 1000)
        try:
            patch = extract_patch(root, task)
        except ValueError:
            result.status = "blocked"
            result.reason = "发现超出约定文件范围的改动，补丁未进入评分。"
            return result
        (dest / "candidate.patch").write_bytes(patch)
        result.patch_sha256 = hashlib.sha256(patch).hexdigest()
        result.reason = "已提取补丁，等待独立测试。"
        return result
