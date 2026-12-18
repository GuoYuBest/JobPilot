"""只读比较指定 SWE 工作台轮次，不启动模型、补丁或判分。"""

import argparse
import re
import sqlite3
import statistics
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from workbench.monitor.backend.json_body import parse_unique_json
from workbench.monitor.backend.swe_api import ROUND_ID, Outcome, load_report
from workbench.tools.file_snapshot import read_snapshot
from workbench.workflow import task_store
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.delivery import delivery_gap
from workbench.workflow.intent.dispatch import DispatchRun

from .swe_dataset import TASKS, Task
from .swe_eval import _OUTPUT


class _Calibration(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    baseline: dict[str, dict[str, bool]]


@dataclass(frozen=True)
class _Sample:
    round_id: str
    outcome: Outcome
    runs: tuple[DispatchRun, ...]
    conditions: tuple[object, ...]
    warmups: int | None
    red: int
    green: int


def _load(folder: Path, task: Task) -> _Sample:
    report = load_report(folder / "report.json")
    case = next((c for c in report.cases if c.id == task.id), None)
    if (
        not case
        or report.id != folder.name
        or case.requirement != task.requirement
        or case.reference != task.reference
        or case.title != task.title
    ):
        raise ValueError("轮次或题面不匹配")
    side = case.platform
    if not side or side.status not in ("resolved", "unresolved") or not side.request_id:
        raise ValueError("工作台未判分或无请求编号")
    raw = read_snapshot(folder / "calibration.json", 1024**2)
    calibration = _Calibration.model_validate(parse_unique_json(raw.decode("utf-8-sig")))
    checks = calibration.baseline.get(task.id, {})
    if sum(checks.values()) != case.green or len(checks) != case.red + case.green:
        raise ValueError("验收基线不匹配")
    calls = side.cache_calls or side.tool_trace
    warmups = sum(c.role == "warmup" for c in calls) if calls else None
    conditions = (report.model, calibration.digest, case.base, checks, warmups)
    saved = task_store.read_task_snapshot(side.request_id)
    if saved is not None and (
        not saved.is_evaluation
        or saved.request != ChatRequest(text=task.prompt)
        or delivery_gap(saved.state) is not None
    ):
        raise ValueError("评测快照与工作台回执不符")
    runs = saved.state.dispatch_runs if saved is not None else ()
    return _Sample(report.id, side, runs, conditions, warmups, case.red, case.green)


def _metrics(
    sample: _Sample, weights: list[Decimal] | None, prices: list[Decimal] | None
) -> dict[str, Decimal]:
    side = sample.outcome
    values = {"作答秒数": Decimal(side.elapsed_ms) / 1000}
    inputs, outputs = side.input_tokens, side.output_tokens
    if inputs is not None:
        values["总输入"] = Decimal(inputs)
    if outputs is not None:
        values["输出"] = Decimal(outputs)
    if inputs is not None and outputs is not None:
        values["总 Token"] = Decimal(inputs + outputs)
    if side.tool_counts:
        values["工具调用"] = Decimal(side.tool_counts.total)
    if calls := side.cache_calls or side.tool_trace:
        values["模型调用"] = Decimal(len(calls))
    if side.stages and inputs is not None:
        values["模型响应"] = Decimal(sum(row.responses for row in side.stages))
        cached = sum(row.cached_input_tokens for row in side.stages)
        values["缓存输入"] = Decimal(cached)
        values["未缓存输入"] = Decimal(inputs - cached)
        if outputs is not None and weights:
            values["折算输入 Token"] = inputs - cached + cached * weights[0] + outputs * weights[1]
        if outputs is not None and prices:
            values["估算费用"] = (
                (inputs - cached) * prices[0] + cached * prices[1] + outputs * prices[2]
            ) / 1_000_000
    return values


def _reads(samples: list[_Sample]) -> list[str]:
    runs = [run for sample in samples for run in sample.runs]
    quality = [run.read_quality for run in runs if run.read_quality]
    recovery = [run.read_recovery for run in runs if run.read_recovery]
    quality_n = sum(any(r.read_quality for r in s.runs) for s in samples)
    recovery_n = sum(any(r.read_recovery for r in s.runs) for s in samples)
    lines = [
        f"搜读质量有记录 {quality_n}/{len(samples)} 轮，续读明细有记录 "
        f"{recovery_n}/{len(samples)} 轮。仅汇总已记录的角色。"
    ]
    if quality:
        counts = Counter[str]()
        for q in quality:
            counts.update(q.model_dump())
        total = counts["observed"]
        lines.append(
            " · ".join(
                f"{label} {counts[key]}/{total}（{counts[key] / total:.2%}）"
                for label, key in (
                    ("截断", "truncated"),
                    ("重复", "repeated"),
                    ("非空完整", "complete"),
                )
            )
        )
    if recovery:
        counts = Counter()
        for r in recovery:
            counts.update(r.model_dump())
        success, attempts = counts["continued"], counts["continuations"]
        rate = f"{success}/{attempts}（{success / attempts:.2%}）" if attempts else "—"
        lines.append(
            f"续读成功 {rate} · 再次截断 {counts['retruncated']} 次 · "
            f"未补齐 {counts['opened'] - counts['closed']} 个区间 · "
            f"续读正文约 {counts['estimated_tokens']} Token · "
            f"引用压缩前同查询重复原文 {counts['repeated_chars']} 字符"
        )
        lines.append(
            f"截断段数按原因分为单段 {counts['file']}、批次 {counts['batch']}、"
            f"检索 {counts['search']}、超长行 {counts['line']}。"
            f"截断段返回 {counts['returned_chars']}/{counts['original_chars']} 字符。"
            if counts["original_chars"]
            else "已记录的角色无截断段。"
        )
        if counts["opened"]:
            followups = Counter[str]()
            for run in runs:
                if run.read_followup:
                    followups.update(run.read_followup.model_dump())
            confirmed = followups.pop("confirmed", 0)
            recorded = followups.total()
            lines.append(f"签发后首批搜读有记录 {recorded}/{counts['opened']} 个编号。")
            if recorded:
                lines.append(
                    f"CLI 确认下发 {confirmed}/{recorded} 个续读编号。"
                    "仅计原样确认，无法判断模型是否阅读。"
                )
                lines.append(
                    f"按编号续读 {followups['resumed']} · 同文件行号相交 {followups['overlap']} · "
                    f"同文件其他读取 {followups['same_file']} · 仅搜索 {followups['search']} · "
                    f"其他读取 {followups['other']} · 全部失败 {followups['failed']} · "
                    f"无后续搜读 {followups['no_read']}。按编号计，不能据此推断是否补齐。"
                )
    return lines


def _rate(raw: str) -> Decimal:
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", raw):
        raise argparse.ArgumentTypeError("请输入非负数，整数和小数部分各不超过 12 位")
    return Decimal(raw)


def _compare(args: argparse.Namespace) -> str:
    task = next(t for t in TASKS if t.id == args.case)
    groups: dict[str, list[_Sample]] = {}
    rounds: set[str] = set()
    requests: set[str] = set()
    conditions = None
    for label, *names in args.group:
        if not names or label in groups or not re.fullmatch(r"[\w.-]{1,64}", label):
            raise ValueError("每组需唯一版本标签和至少一个轮次")
        groups[label] = []
        for name in names:
            if not ROUND_ID.fullmatch(name) or name in rounds:
                raise ValueError("非法或重复轮次")
            rounds.add(name)
            sample = _load(_OUTPUT / name, task)
            rid = sample.outcome.request_id
            if not rid or rid in requests:
                raise ValueError("不能重复计入同一请求")
            requests.add(rid)
            if conditions is not None and sample.conditions != conditions:
                raise ValueError("模型、校准、代码起点、参考版或预热次数不一致")
            conditions = sample.conditions
            groups[label].append(sample)
    lines = [
        f"# {task.id} 工作台离线对比",
        "",
        "按已判轮次统计，含未解决样本。版本标签由调用方指定，需另行核对实际版本和启动参数。",
        "单个样本不能判断稳定收益。样本标准差至少需要两次有效观测。缺测不计入均值。",
    ]
    if args.weights:
        lines.append(
            f"以未缓存输入为 1，缓存和输出权重分别为 {args.weights[0]}、{args.weights[1]}。"
        )
    if args.prices:
        lines.append(
            "每百万未缓存输入、缓存输入、输出单价依次为 "
            + "、".join(map(str, args.prices))
            + "。仅按这三项估算，单位与所给单价一致。"
        )
    for label, samples in groups.items():
        resolved = sum(s.outcome.status == "resolved" for s in samples)
        warmups = samples[0].warmups
        lines.extend(
            [
                "",
                f"## {label}（解决 {resolved}/{len(samples)}）",
                f"每轮预热次数为 {warmups if warmups is not None else '未知'}。",
                *(
                    f"- {s.round_id} 修复 {s.outcome.fixed}/{s.red}，"
                    f"回归通过 {s.outcome.retained}/{s.green}"
                    for s in samples
                ),
                "",
                "|指标|有效轮数|均值|样本标准差|",
                "|---|---:|---:|---:|",
            ]
        )
        rows = [_metrics(s, args.weights, args.prices) for s in samples]
        metrics = [
            "总 Token",
            "总输入",
            "未缓存输入",
            "缓存输入",
            "输出",
            "模型调用",
            "模型响应",
            "工具调用",
            "作答秒数",
        ]
        if args.weights:
            metrics.append("折算输入 Token")
        if args.prices:
            metrics.append("估算费用")
        for key in metrics:
            values = [r[key] for r in rows if key in r]
            fmt = ".10g" if key == "估算费用" else ".3f"
            avg = format(statistics.mean(values), fmt) if values else "—"
            sd = format(statistics.stdev(values), fmt) if len(values) > 1 else "—"
            lines.append(f"|{key}|{len(values)}|{avg}|{sd}|")
        lines.extend(["", *_reads(samples)])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--case", required=True, choices=[t.id for t in TASKS])
    parser.add_argument(
        "--group",
        nargs="+",
        action="append",
        required=True,
        help="版本标签及一个或多个轮次编号，可多次传入",
    )
    parser.add_argument("--weights", type=_rate, nargs=2, metavar=("缓存倍率", "输出倍率"))
    parser.add_argument(
        "--prices", type=_rate, nargs=3, metavar=("输入单价", "缓存单价", "输出单价")
    )
    args = parser.parse_args()
    try:
        print(_compare(args))
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        parser.error("请核对分组、唯一轮次及请求、已判报告、校准条件和任务快照")


if __name__ == "__main__":
    main()
