"""GP 一次一侧，先校准，人工核对候选补丁后独立判分。"""

import argparse
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import Context
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from backend.config import get_development_settings, get_local_llm
from workbench.logger.llm_log import get_llm_log_directory
from workbench.logger.swe_usage import TurnMeter, measure_trial
from workbench.models.agent_runtime import AgentProvider
from workbench.models.codex_workspace import configured_codex_model, evaluation_workspace
from workbench.monitor.backend.event_feed import iter_history
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.tools.file_snapshot import read_snapshot
from workbench.workflow.delivery import delivery_gap
from workbench.workflow.entry import (
    ChatRequest,
    development_build_id,
    get_development_task,
    run_development,
)

from .gp_case import GP_LIMIT_TASK, GP_TASK, calibrate_gp, gp_checks, gp_materials
from .gp_scope import gp_root, gp_trial, limit_scope
from .swe_dataset import DOCUMENT_REVISION, Task, base_commit, command, extract_patch, prepare
from .swe_trial import TrialReceipt, _direct, _record_stages

type Side = AgentProvider | Literal["direct"]

_OUTPUT = Path(__file__).resolve().parents[2] / "output/tests"


def _save(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


def _identity(case: Task) -> dict[str, str]:
    hidden, reference = gp_materials(case)
    return dict(
        base=base_commit(case),
        documents=DOCUMENT_REVISION,
        prompt=sha256(case.prompt.encode()).hexdigest(),
        reference=sha256(reference.read_bytes()).hexdigest(),
        hidden=sha256(hidden.read_bytes()).hexdigest(),
    )


def _stages(
    request_id: str, provider: AgentProvider, meters: list[TurnMeter]
) -> list[dict[str, Any]]:
    task = get_development_task(request_id)
    runs = task.state.dispatch_runs if task else ()
    folder = get_llm_log_directory(get_development_settings().logging)
    rows: list[dict[str, Any]] = []
    group: list[MonitorEvent] = []
    for event in iter_history(folder):
        if not event or event.request_id != request_id:
            continue
        if event.event in ("agent.started", "intent.started"):
            if group or (event.event == "intent.started") != (event.role is None):
                return []
            group.append(event)
            continue
        if event.event not in (
            "turn.started",
            "turn.completed",
            "turn.failed",
            "tool.started",
            "chain.completed",
            "chain.failed",
        ):
            continue
        if not group or group[0].role != event.role:
            return []
        group.append(event)
        if event.event not in ("chain.completed", "chain.failed"):
            continue
        turns = [e for e in group if e.event == "turn.completed"]
        index = len(rows)
        role = event.role.value if event.role else "intent"
        if (index == 0) != (event.role is None):
            return []
        phase = "intent" if index == 0 else None
        if task and index:
            if index > len(runs) or runs[index - 1].role != event.role:
                return []
            phase = runs[index - 1].phase
        inputs = [e.input_tokens for e in turns if e.input_tokens is not None]
        outputs = [e.output_tokens for e in turns if e.output_tokens is not None]
        sequence = [e.event for e in group if e.event.startswith("turn.")]
        complete = (
            event.event == "chain.completed"
            and bool(turns)
            and sequence == ["turn.started", "turn.completed"] * len(turns)
            and len(inputs) == len(outputs) == len(turns)
        )
        responses: int | None = None
        tools: int | None = None
        cached = None
        if provider == "gemma":
            responses = len(turns) if complete else None
            tools = sum(e.event == "tool.started" for e in group)
        rows.append(
            dict(
                role=role,
                phase=phase,
                responses=responses,
                tools=tools,
                elapsed_ms=event.elapsed_ms,
                input_tokens=sum(inputs) if complete else None,
                output_tokens=sum(outputs) if complete else None,
                cached_input_tokens=cached,
            )
        )
        if provider == "codex" and index < len(meters) and meters[index].role == role:
            _add_counters(rows[-1], meters[index])
        group = []
    # 有整条链缺失时，不能按剩余链的位置推断阶段或将部分计量当作总量。
    if group or (task and len(rows) != len(runs) + 1):
        return []
    return rows


def _add_counters(row: dict[str, Any], meter: TurnMeter) -> None:
    if (
        meter.is_complete
        and sum(s.input_tokens for s in meter.samples) == row["input_tokens"]
        and sum(s.output_tokens for s in meter.samples) == row["output_tokens"]
    ):
        row["responses"] = len(meter.samples)
        row["cached_input_tokens"] = sum(s.cached_input_tokens for s in meter.samples)
        if meter.tool_counts is not None:
            row["tools"] = meter.tool_counts["total"]


@contextmanager
def _time_call(result: dict[str, Any]) -> Iterator[None]:
    started = perf_counter()
    try:
        yield
    finally:
        result["elapsed_ms"] = round((perf_counter() - started) * 1000)


def _attempt(folder: Path, provider: Side, case: Task, *, assist_padding: bool = False) -> None:
    dest = folder / provider
    model = get_local_llm().require_ollama() if provider == "gemma" else configured_codex_model()
    dest.mkdir()
    result: dict[str, Any] = dict(
        model=model,
        side=provider,
        task_id=case.id,
        request_id=None,
        status="error",
        reason="准备未完成",
        stages=[],
        elapsed_ms=None,
        input_tokens=None,
        output_tokens=None,
        build=development_build_id(),
    )
    if assist_padding:
        result["assist_padding"] = True
    try:
        with evaluation_workspace(model) as root:
            prepare(root, base_commit(case), case)
            print(case.id, provider, model, "ready", flush=True)
            if provider == "direct":
                result["reason"] = "直连调用未确认"
                with measure_trial() as meters, _time_call(result):
                    inputs, outputs = _direct(case, root)
                row = dict(
                    role="direct",
                    phase="direct",
                    elapsed_ms=result["elapsed_ms"],
                    input_tokens=inputs,
                    output_tokens=outputs,
                )
                if len(meters) == 1 and meters[0].role == "direct":
                    _add_counters(row, meters[0])
                    # 沿用 JP 的逐响应白名单统计，不保存命令或工具正文。
                    trace = TrialReceipt(
                        status="error",
                        reason="仅供计量",
                        elapsed_ms=result["elapsed_ms"],
                        input_tokens=inputs,
                        output_tokens=outputs,
                        fixed=None,
                        retained=None,
                        request_id=None,
                    )
                    _record_stages(trace, meters, dest)
                    if trace.stages:
                        _save(
                            dest / "metrics.json",
                            trace.model_dump(
                                mode="json",
                                include={"stages", "tool_counts", "cache_calls", "tool_trace"},
                            ),
                        )
                result.update(input_tokens=inputs, output_tokens=outputs, stages=[row])
            else:
                result["reason"] = "未取得完整工作台回执"
                with (
                    measure_trial() as meters,
                    gp_trial(root, provider, case, assist_padding=assist_padding),
                ):
                    with _time_call(result):
                        reply = run_development(case.prompt, agent=provider, execute=True)
                    rid = reply.request_id
                    if not rid or gp_root(rid, provider) != root:
                        return
                    if case == GP_LIMIT_TASK and provider == "gemma":
                        result["diagnostics"] = limit_scope(rid).diagnostics.model_dump()
                        result["engineering"] = limit_scope(rid).cost.model_dump()
                result["request_id"] = rid
                print(rid, reply.status, reply.intent, flush=True)
                task = get_development_task(rid)
                rows = _stages(rid, provider, meters) if task and task.request_id == rid else []
                result["stages"] = rows
                for key in ("input_tokens", "output_tokens"):
                    if rows and all(r[key] is not None for r in rows):
                        result[key] = sum(r[key] for r in rows)
                if not (
                    task
                    and task.request_id == rid
                    and task.is_evaluation
                    and task.request == ChatRequest(text=case.prompt)
                    and reply.status == "routed"
                    and reply.intent == "execution"
                    and reply.breakdown
                    and reply.reuse_reviews
                    and delivery_gap(task.state) is None
                ):
                    result["status"] = "error" if reply.status == "error" else "blocked"
                    result["reason"] = f"工作台未交付，状态 {reply.status}，未重派"
                    return
                result["repair_rounds"] = task.state.repair_rounds
            result["reason"] = "补丁未通过范围核验"
            patch = extract_patch(root, case)
            tests = command(root, "git", "diff", "--cached", "--no-ext-diff", "HEAD", "--", "tests")
            if not patch or not command(
                root, "git", "diff", "--cached", "--name-only", "HEAD", "--", "tests/test_*.py"
            ):
                return
            (dest / "candidate.patch").write_bytes(patch)
            (dest / "public-tests.patch").write_bytes(tests)
            result.update(
                status="pending",
                patch_sha256=sha256(patch).hexdigest(),
                reason="已提取补丁，等待核查和独立判分",
            )
    except Exception:
        result.pop("patch_sha256", None)
        raise
    finally:
        _save(dest / "receipt.json", result)


def _grade(folder: Path, provider: Side, baseline: dict[str, bool], case: Task) -> None:
    dest = folder / provider
    receipt = dest / "receipt.json"
    data = json.loads(read_snapshot(receipt, 1024**2))
    patch = read_snapshot(dest / "candidate.patch", 1024**2)
    if (
        data.get("task_id") != case.id
        or data.get("side") != provider
        or data.get("status") != "pending"
        or (dest / "checks.json").exists()
        or not patch
        or sha256(patch).hexdigest() != data.get("patch_sha256")
        or (provider == "direct") != (data.get("request_id") is None)
        or (provider != "direct" and not data.get("request_id"))
    ):
        raise ValueError("补丁与回执不符")
    scores = gp_checks(patch, task=case)
    if scores.keys() != baseline.keys():
        raise ValueError("验收集合已改变")
    _save(dest / "checks.json", scores)
    passed = all(scores.values())
    data.update(
        status="resolved" if passed else "unresolved",
        reason="全部隐藏验收通过" if passed else "存在未通过的隐藏验收",
    )
    _save(receipt, data)
    print(provider, sum(scores.values()), "/", len(scores))


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("action", choices=("prepare", "run", "grade", "report", "archive"))
    parser.add_argument("name")
    parser.add_argument("--agent", choices=("direct", "codex", "gemma"))
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--assist-padding", action="store_true", help="启用 GP-002 空白断言辅助")
    args = parser.parse_args()
    if not re.fullmatch(r"gp-00[12]-[a-z0-9-]{1,48}", args.name):
        parser.error("轮次必须以 gp-001- 或 gp-002- 开头")
    case = GP_LIMIT_TASK if args.name.startswith("gp-002-") else GP_TASK
    if case == GP_LIMIT_TASK and args.agent == "codex":
        parser.error("GP-002 使用 direct 直连或 gemma 工作台")
    if args.assist_padding and (
        case != GP_LIMIT_TASK or args.action != "run" or args.agent != "gemma" or not args.execute
    ):
        parser.error("--assist-padding 仅允许 GP-002 run --agent gemma --execute")
    if (args.action in ("run", "grade")) != bool(args.agent) or args.execute != (
        args.action == "run"
    ):
        parser.error("run 需指定 --agent 和 --execute，grade 需指定 --agent")
    folder = _OUTPUT / args.name
    if folder.resolve() != folder or (
        args.agent and (folder / args.agent).resolve() != folder / args.agent
    ):
        raise ValueError("评测路径不能重定向")
    if args.action == "archive":
        _publish(folder, case, historical=True)
        return
    if args.action == "prepare":
        folder.mkdir(parents=True)
        baseline = calibrate_gp(task=case)
        _save(folder / "baseline.json", baseline)
        _save(
            folder / "manifest.json",
            dict(
                **_identity(case),
                baseline=sha256((folder / "baseline.json").read_bytes()).hexdigest(),
            ),
        )
        print("red", len(baseline) - sum(baseline.values()), "green", sum(baseline.values()))
        return
    raw = read_snapshot(folder / "baseline.json", 1024**2)
    if json.loads(read_snapshot(folder / "manifest.json", 65536)) != dict(
        **_identity(case), baseline=sha256(raw).hexdigest()
    ):
        raise ValueError("轮次与校准材料不符")
    if args.action == "run":
        Context().run(_attempt, folder, args.agent, case, assist_padding=args.assist_padding)
        if args.agent != "codex":
            receipt = json.loads(read_snapshot(folder / args.agent / "receipt.json", 1024**2))
            if receipt["status"] in ("blocked", "error"):
                _publish(folder, case)
    elif args.action == "grade":
        _grade(folder, args.agent, json.loads(raw), case)
        if args.agent != "codex":
            _publish(folder, case)
    else:
        from .gp_report import write_report, write_workbench_report

        render = write_workbench_report if case == GP_LIMIT_TASK else write_report

        print(
            render(
                folder,
                base=base_commit(case),
                title=case.title,
                requirement=case.requirement,
            )
        )
        _publish(folder, case)


def _publish(folder: Path, case: Task, *, historical: bool = False) -> None:
    from .gp_archive import archive_gp

    archive_gp(
        folder,
        get_llm_log_directory(get_development_settings().logging),
        case,
        _identity(case),
        historical=historical,
    )


if __name__ == "__main__":
    main()
