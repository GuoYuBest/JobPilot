"""JP 工作台评测的本地问题复盘。只读既有来源，绝不执行作答、判分或训练。"""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from backend.config import get_development_settings
from workbench.logger.llm_log import get_llm_log_directory
from workbench.monitor.backend.event_feed import iter_history
from workbench.monitor.backend.swe_api import ROUND_ID
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.task_store import read_task_snapshot

from .issue_records import IssueCase, Result
from .issue_store import decide, issue_path, list_cases, save_case
from .issue_timeline import build_timeline
from .swe_archive import OUTPUT, load_sample, read_trial_receipt
from .swe_dataset import TASKS, Task
from .swe_trial import TrialReceipt


def collect_case(folder: Path, task: Task) -> IssueCase:
    """仅在回执、评测任务、题面、度量与可选评分指向同一请求时组装证据。"""
    if (
        task not in TASKS
        or not ROUND_ID.fullmatch(folder.name)
        or folder.resolve() != folder.absolute()
    ):
        raise ValueError("评测来源无效")
    _, receipt = read_trial_receipt(folder / f"{task.id}-platform", "platform")
    rid = receipt.request_id
    if (
        not rid
        or receipt.status not in ("error", "blocked")
        or (receipt.status == "blocked" and receipt.patch_sha256)
    ):
        raise ValueError("缺少原始工作台请求")
    snapshot = read_task_snapshot(rid)
    if (
        not snapshot
        or snapshot.request_id != rid
        or not snapshot.is_evaluation
        or snapshot.request != ChatRequest(text=task.prompt)
    ):
        raise ValueError("评测任务快照不匹配")
    sample = load_sample(folder, task, receipt=receipt)
    metrics, outcome = sample.archive, sample.outcome
    if (
        not metrics
        or outcome.request_id != rid
        or outcome.elapsed_ms != receipt.elapsed_ms
        or outcome.input_tokens != receipt.input_tokens
        or outcome.output_tokens != receipt.output_tokens
        or receipt.runtime_policy != (metrics.conditions.policy == "runtime")
        or (sample.graded and (not receipt.patch_sha256 or snapshot.state.status != "completed"))
        or (receipt.patch_sha256 and outcome.status == "blocked")
        or (not receipt.patch_sha256 and receipt.status != outcome.status)
    ):
        raise ValueError("评测回执和归档不匹配")
    result: Result = outcome.status
    if isinstance(outcome, TrialReceipt) and receipt.patch_sha256:
        result = "pending"
    directory = get_llm_log_directory(get_development_settings().logging)
    try:
        timeline = build_timeline(snapshot, iter_history(directory), metrics.build)
    except OSError:
        timeline = build_timeline(snapshot, (), metrics.build)
    return IssueCase(
        request_id=rid,
        round_id=folder.name,
        case=task.id,
        revision=snapshot.revision,
        build=metrics.build,
        mode=metrics.conditions.mode,
        force_gemma=metrics.conditions.force_gemma,
        task_status=snapshot.state.status,
        stop_reason=snapshot.state.stop_reason,
        result=result,
        fixed=outcome.fixed,
        retained=outcome.retained,
        patch_sha256=receipt.patch_sha256,
        timeline=timeline,
    )


def collect_issues(folder: Path, task: Task) -> bool:
    """附加采集失败须可见，不能覆盖评测结果和原异常。"""
    try:
        record = collect_case(folder, task)
        timeline = record.timeline
        clean = (
            not timeline.events
            and not timeline.findings
            and not timeline.gaps
            and record.result in ("resolved", "pending")
            and record.task_status == "completed"
        )
        changed = save_case(record, existing_only=clean)
        if timeline.gaps:
            print(f"{task.id} 复盘来源不完整，缺口 {','.join(timeline.gaps)}", file=sys.stderr)
        if changed:
            print(
                f"{task.id} 复盘已更新，事件 {len(timeline.events)}，发现 {len(timeline.findings)}"
            )
        return not timeline.gaps
    except Exception as exc:
        # 不打印异常原文，可能包含角色答复和本机路径。
        print(
            f"{task.id} 评测问题未采集（{type(exc).__name__}），请核查来源与复盘库。",
            file=sys.stderr,
        )
        return False


def _sync(round_id: str, case: str | None) -> None:
    if not ROUND_ID.fullmatch(round_id):
        raise ValueError("非法轮次")
    folder = OUTPUT / round_id
    if folder.resolve() != folder.absolute() or not folder.is_dir():
        raise ValueError("轮次目录不存在或经过重定向")
    tasks = [
        task
        for task in TASKS
        if (case is None or case == task.id) and (folder / f"{task.id}-platform").exists()
    ]
    if not tasks:
        raise ValueError("没有工作台作答")
    results = [collect_issues(folder, task) for task in tasks]
    print(f"核对 {len(tasks)} 题，来源完整 {sum(results)} 题。")
    if not all(results):
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    sync = commands.add_parser("sync", help="从已有工作台评测补录")
    sync.add_argument("round_id")
    sync.add_argument("--case", choices=[t.id for t in TASKS])
    listing = commands.add_parser("list", help="按题目和筛选标记查看摘要")
    listing.add_argument("--case", choices=[t.id for t in TASKS])
    listing.add_argument("--decision", choices=("pending", "keep", "dismiss"))
    commands.add_parser("show", help="查看一条复盘的原始证据").add_argument("request_id")
    mark = commands.add_parser("mark", help="仅设置本地筛选标记")
    mark.add_argument("request_id")
    mark.add_argument("decision", choices=("pending", "keep", "dismiss"))
    args = parser.parse_args()
    try:
        if args.action == "sync":
            _sync(args.round_id, args.case)
        elif args.action == "mark":
            decide(args.request_id, args.decision)
            print("已更新本地筛选标记。")
        elif args.action == "show":
            for record, decision in list_cases():
                if record.request_id == args.request_id:
                    print(
                        json.dumps(
                            dict(
                                decision=decision,
                                record=record.model_dump(mode="json", exclude_none=True),
                            ),
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                    return
            raise ValueError("未找到记录")
        else:
            print(issue_path())
            total = 0
            for record, decision in list_cases():
                if (args.case and record.case != args.case) or (
                    args.decision and decision != args.decision
                ):
                    continue
                counts = Counter(e.event for e in record.timeline.events)
                print(
                    record.case,
                    record.round_id,
                    record.request_id,
                    record.result,
                    decision,
                    f"工具失败 {counts['tool.failed']}，"
                    f"重读 {sum(v for k, v in counts.items() if k.endswith('reread'))}，"
                    f"发现 {len(record.timeline.findings)}，缺口 {len(record.timeline.gaps)}",
                )
                total += 1
            print(f"共 {total} 条")
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"复盘操作失败（{type(exc).__name__}），请核对编号、来源或复盘库。\n")


if __name__ == "__main__":
    main()
