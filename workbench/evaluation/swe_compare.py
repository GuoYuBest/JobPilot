"""只读比较指定 SWE 工作台轮次，不启动模型、补丁或判分。"""

import argparse
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from workbench.agents import Role
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.monitor.backend.swe_api import ROUND_ID, Outcome, load_report
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.read_metrics import ReadRequests

from .swe_dataset import TASKS, Task
from .swe_eval import _OUTPUT, read_trial_receipt
from .swe_trial import TrialReceipt
from .trial_metrics import RoleMetrics, TrialMetrics


class _Calibration(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    baseline: dict[str, dict[str, bool]]


@dataclass(frozen=True)
class _Sample:
    round_id: str
    outcome: Outcome
    archive: TrialMetrics | None
    conditions: tuple[object, ...]
    warmups: int | None
    red: int
    green: int

    @property
    def runs(self) -> list[RoleMetrics]:
        return self.archive.runs if self.archive else []

    @property
    def graded(self) -> bool:
        return self.outcome.status in ("resolved", "unresolved")


def _load(folder: Path, task: Task) -> _Sample:
    try:
        report = load_report(folder / "report.json")
    except FileNotFoundError:
        report = load_report(folder / "dataset.json")
        if any(c.platform for c in report.cases):
            raise ValueError("题集不应包含成绩") from None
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
    dest = folder / f"{task.id}-platform"
    if side is None or (side.status == "blocked" and (dest / "continuation").exists()):
        _, latest = read_trial_receipt(dest, "platform")
        if side and latest.request_id != side.request_id:
            raise ValueError("原请求不匹配")
        if latest.status not in ("blocked", "error") or latest.patch_sha256:
            raise ValueError("未判分的补丁不能计为失败")
        side = latest
    if side.status in ("resolved", "unresolved") and not side.request_id:
        raise ValueError("已判工作台无请求编号")
    raw = read_snapshot(folder / "calibration.json", 1024**2)
    calibration = _Calibration.model_validate(parse_unique_json(raw.decode("utf-8-sig")))
    checks = calibration.baseline.get(task.id, {})
    if sum(checks.values()) != case.green or len(checks) != case.red + case.green:
        raise ValueError("验收基线不匹配")
    calls = side.cache_calls or side.tool_trace
    warmups = sum(c.role == "warmup" for c in calls) if calls else None
    archive = TrialMetrics.load(folder, task.id, side.request_id)
    model = report.model
    runtime = False
    if model.startswith("runtime["):
        prefix, separator, _ = model.partition("] / base=")
        dataset = load_report(folder / "dataset.json")
        if (
            not separator
            or dataset.id != report.id
            or model != (prefix + separator + dataset.model)[:160]
        ):
            raise ValueError("校准模型不匹配")
        runtime = task.id in prefix.removeprefix("runtime[").split(",")
        model = dataset.model
    if isinstance(side, TrialReceipt):
        runtime = side.runtime_policy
    if runtime != bool(archive and archive.conditions.policy == "runtime"):
        raise ValueError("运行策略不匹配")
    conditions = (
        model,
        calibration.digest,
        case.base,
        checks,
        archive.conditions if archive else None,
    )
    return _Sample(report.id, side, archive, conditions, warmups, case.red, case.green)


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


def _role_reads(samples: list[_Sample]) -> list[str]:
    """仅汇总各自有记录的轮次。宿主预读不进入模型发起的工具次数。"""
    tools: defaultdict[str, Counter[str]] = defaultdict(Counter)
    recovery: defaultdict[str, Counter[str]] = defaultdict(Counter)
    requests: defaultdict[str, list[ReadRequests]] = defaultdict(list)
    denials: defaultdict[str, Counter[str]] = defaultdict(Counter)
    recorded = 0
    traces = profiles = 0
    for sample in samples:
        if trace := sample.outcome.tool_trace:
            traces += 1
            for turn in trace:
                counts = tools[turn.role]
                for response in turn.responses:
                    counts["total"] += len(response.tools)
                    for tool in response.tools:
                        counts.update(tool.stages)
                        if "read" in tool.stages:
                            counts["both"] += int("search" in tool.stages)
                            counts[tool.status] += 1
        for run in sample.runs:
            if run.read_recovery:
                role = run.role if run.role in Role else "unknown"
                recovery[role].update(run.read_recovery.model_dump())
        if sample.archive and sample.archive.read_requests is not None:
            profiles += 1
            for role, profile in sample.archive.read_requests.items():
                requests[role].append(profile)
        if sample.archive and sample.archive.evidence_denials is not None:
            recorded += 1
            for role, reasons in sample.archive.evidence_denials.items():
                denials[role].update(reasons)

    lines = [
        f"按角色合计，工具明细覆盖 {traces}/{len(samples)} 轮，"
        f"标准搜读请求覆盖 {profiles}/{len(samples)} 轮。缺测不补零。"
    ]
    if recorded:
        total = sum(counts.total() for counts in denials.values())
        lines.append(f"独占定位补读拒绝共 {total} 次，记录覆盖 {recorded}/{len(samples)} 轮。")
        for role, reasons in sorted(denials.items()):
            lines.append(role + " " + "、".join(f"{k} {v}" for k, v in sorted(reasons.items())))
    if tools:
        lines.extend(
            [
                "模型工具按次计。读取含 Git，搜读合用在搜索、读取中各计一次，总数仅计一次。",
                "读取状态以工具事件为准。策略拦截可能记为失败，不能仅凭状态判断原因。",
                "",
                "|角色|总数|搜索|读取|搜读合用|读取完成|读取失败|读取拒绝（declined）|"
                "读取状态未知|验证|",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for role, c in tools.items():
            lines.append(
                f"|{role}|{c['total']}|{c['search']}|{c['read']}|{c['both']}|{c['completed']}|"
                f"{c['failed']}|{c['declined']}|{c['unknown'] + c['incomplete']}|{c['verify']}|"
            )
    if recovery:
        lines.extend(["", "宿主搜读含预读。截断按段计，续读按成功次数和尝试次数计。"])
        for role, c in recovery.items():
            status = f"{c['continued']}/{c['continuations']}" if c["continuations"] else "无尝试"
            lines.append(
                f"- {role} 单段 {c['file']}、批次 {c['batch']}、检索 {c['search']}、"
                f"超长行 {c['line']}，续读 {status}，"
                f"未补齐 {c['opened'] - c['closed']} 个区间。"
            )
    if requests:
        lines.extend(["", "标准搜读按工具请求计，错误仅计首个错误码。选择器和资料按请求项计。"])
        for role, records in requests.items():
            lines.append(
                f"- {role}（{len(records)} 轮）截断 {sum(r.truncated for r in records)} 次，"
                f"空结果 {sum(r.empty for r in records)} 次。"
            )
            groups: defaultdict[str, Counter[str]] = defaultdict(Counter)
            for record in records:
                groups["工具"].update(record.tools)
                groups["选择器"].update(record.selectors)
                groups["资料"].update(record.sources)
                groups["错误"].update(record.errors)
                groups["截断段"].update(record.gaps)
            for label, values in groups.items():
                totals = "、".join(f"{k} {v}" for k, v in sorted(values.items()))
                lines.append(f"  - {label} {totals or '无'}")
    return lines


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
    intervals = [
        sample.archive.intervals
        for sample in samples
        if sample.archive and sample.archive.intervals
    ]
    if intervals:
        total_lines = sum(item.lines for item in intervals)
        overlap = sum(item.overlap for item in intervals)
        cross = sum(item.cross_role for item in intervals)
        lines.append(
            f"显式行区间有记录 {len(intervals)}/{len(samples)} 轮，"
            f"完整返回 {total_lines} 行，重复 {overlap} 行，其中跨角色 {cross} 行。"
        )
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
    return [*lines, "", *_role_reads(samples)]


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
    graded_warmups: set[int | None] = set()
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
            if rid and rid in requests:
                raise ValueError("不能重复计入同一请求")
            if rid:
                requests.add(rid)
            if sample.graded:
                graded_warmups.add(sample.warmups)
                if len(graded_warmups) > 1:
                    raise ValueError("预热次数不一致")
            if conditions is not None and sample.conditions != conditions:
                raise ValueError("模型、校准、代码起点、参考版或预热次数不一致")
            conditions = sample.conditions
            groups[label].append(sample)
        if len({s.archive.build for s in groups[label] if s.archive}) > 1:
            raise ValueError("组内宿主版本不一致")
    lines = [
        f"# {task.id} 工作台离线对比",
        "",
        "均值只计已判轮次，含未解决样本。受阻和异常单列已知消耗。",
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
    for label, attempts in groups.items():
        samples = [s for s in attempts if s.graded]
        failures = [s for s in attempts if not s.graded]
        resolved = sum(s.outcome.status == "resolved" for s in samples)
        warmups = samples[0].warmups if samples else None
        archive = attempts[0].archive
        setup = "旧报告缺少运行条件和搜读归档，版本及策略未知，不能判断严格可比性。"
        if archive:
            policy = archive.conditions
            trigger = "（强制提取关键词）" if policy.force_gemma else ""
            setup = (
                f"宿主 {archive.build or '未知'}，策略 {policy.policy}，"
                f"模式 {policy.mode}{trigger}，标准工具 {policy.standard_tools}，"
                f"检索 {policy.retrieval}，"
                f"配置 {policy.settings_digest[:12]}。"
            )
        failed_rows = [_metrics(s, args.weights, args.prices) for s in failures]
        costs = []
        if failures:
            costs.append(f"尝试 {len(attempts)} 轮，受阻或异常 {len(failures)} 轮。")
            for metric in ("总输入", "输出", "总 Token", "作答秒数", "估算费用"):
                if metric == "估算费用" and not args.prices:
                    continue
                known = [r[metric] for r in failed_rows if metric in r]
                costs.append(
                    f"失败{metric}合计 {sum(known) if known else '—'}"
                    f"（已知 {len(known)}/{len(failures)}）。"
                )
            costs.extend(f"- {s.round_id} {s.outcome.status}" for s in failures)
        lines.extend(
            [
                "",
                f"## {label}（解决 {resolved}/{len(samples)}）",
                setup,
                *costs,
                f"已判轮次每轮预热次数为 {warmups if warmups is not None else '未知'}。",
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
        if samples:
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
    except (OSError, ValueError, RecursionError):
        parser.error("请核对分组、唯一轮次及请求、评测归档、校准和运行条件")


if __name__ == "__main__":
    main()
