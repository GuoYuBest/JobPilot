"""本机 SWE 题集校准、单次作答、受信补丁验收与只读报告发布。"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from backend.config import get_development_settings
from workbench.logger.llm_log import get_llm_log_directory
from workbench.models.codex_workspace import configured_codex_model
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.monitor.backend.swe_api import (
    _REPORT_BYTES,
    ARCHIVE_PREFIX,
    REPORT_NAME,
    ROUND_ID,
    SweCase,
    SweReport,
    load_report,
)
from workbench.tools.file_snapshot import read_snapshot

from .swe_dataset import DOCUMENT_REVISION, HIDDEN_CHECKS, TASKS, Task, base_commit, checks
from .swe_trial import RECEIPT_BYTES, Arm, TrialReceipt, attempt, omit_tool_subtypes

_OUTPUT = Path(__file__).resolve().parents[2] / "output/tests"
_ERRORS = (ValueError, OSError, RuntimeError, subprocess.SubprocessError)


def _digest(model: str) -> str:
    digest = hashlib.sha256(HIDDEN_CHECKS.read_bytes())
    digest.update(model.encode())
    for task in TASKS:
        digest.update((task.prompt + task.reference + task.suite).encode())
        if task.workbench_layout:
            digest.update(DOCUMENT_REVISION.encode())
    return digest.hexdigest()


def calibrate(folder: Path, model: str) -> SweReport:
    cases = []
    baseline = {}
    for task in TASKS:
        base = base_commit(task)
        old = checks(task, base)
        new = checks(task, task.reference)
        if old.keys() != new.keys() or not all(new.values()):
            raise ValueError("参考提交未完整通过验收")
        baseline[task.id] = old
        cases.append(
            SweCase(
                id=task.id,
                title=task.title,
                requirement=task.requirement,
                base=base,
                reference=task.reference,
                red=len(old) - sum(old.values()),
                green=sum(old.values()),
                direct=None,
                platform=None,
            )
        )
    data = SweReport(
        version=1, id=folder.name, created=datetime.now(UTC).isoformat(), model=model, cases=cases
    )
    with (folder / "calibration.json").open("x", encoding="utf8") as fp:
        json.dump({"digest": _digest(model), "baseline": baseline}, fp, indent=2)
    with (folder / "dataset.json").open("x", encoding="utf8") as fp:
        fp.write(data.model_dump_json(indent=2))
    return data


def _read(folder: Path) -> tuple[SweReport, dict[str, dict[str, bool]]]:
    data = SweReport.model_validate_json(read_snapshot(folder / "dataset.json", 1024**2))
    calibration = json.loads(read_snapshot(folder / "calibration.json", 1024**2))
    if data.id != folder.name or calibration["digest"] != _digest(data.model):
        raise ValueError("评测版本已变化")
    for case, task in zip(data.cases, TASKS, strict=True):
        old = calibration["baseline"][task.id]
        if (
            case.id != task.id
            or case.base != base_commit(task)
            or case.reference != task.reference
            or case.requirement != task.requirement
            or case.title != task.title
            or any(type(v) is not bool for v in old.values())
            or sum(old.values()) != case.green
            or len(old) != case.red + case.green
            or case.direct
            or case.platform
        ):
            raise ValueError("题目与校准不符")
    return data, calibration["baseline"]


def read_trial_receipt(dest: Path, arm: Arm) -> tuple[Path, TrialReceipt]:
    """读取同一次作答的累计消耗，不触发判分。"""

    def read(path: Path) -> TrialReceipt:
        raw = read_snapshot(path / "receipt.json", RECEIPT_BYTES)
        return TrialReceipt.model_validate(parse_unique_json(raw.decode("utf8")))

    receipt = read(dest)
    if receipt.native_agents and (
        arm != "direct" or receipt.runtime_policy or (dest / "continuation").exists()
    ):
        raise ValueError("原生多 Agent 回执与作答入口不符")
    if receipt.runtime_policy and arm != "platform":
        raise ValueError("实际调度策略仅适用于工作台")
    if (dest / "continuation").exists():
        dest = dest / "continuation"
        first = receipt
        receipt = read(dest)
        if (
            arm != "platform"
            or first.runtime_policy
            or receipt.runtime_policy
            or receipt.native_agents
            or first.status != "blocked"
            or not first.request_id
            or first.request_id != receipt.request_id
        ):
            raise ValueError("继续回执与原请求不符")
        # 平台用量按原请求编号汇总，耗时则按各次实际执行累加。
        receipt.elapsed_ms += first.elapsed_ms
    return dest, receipt


def evaluate(
    task: Task, base: str, old: dict[str, bool], folder: Path, arm: Arm
) -> TrialReceipt | None:
    dest = folder / (task.id + "-" + arm)
    if not dest.exists():
        return None
    dest, receipt = read_trial_receipt(dest, arm)
    if receipt.native_agents and (
        task.id != "JP-001"
        or (
            receipt.patch_sha256
            and not (receipt.cache_calls and receipt.tool_trace and len(receipt.tool_trace) == 3)
        )
    ):
        raise ValueError("原生多 Agent 题目或计量不符")
    if receipt.status == "blocked":
        return receipt
    if receipt.status == "error" and not receipt.patch_sha256:
        return receipt
    if receipt.status != "error" or (arm == "platform") != bool(receipt.request_id):
        raise ValueError("原始回执无效")
    try:
        patch = read_snapshot(dest / "candidate.patch", 1024**2)
        if receipt.patch_sha256 != hashlib.sha256(patch).hexdigest():
            raise ValueError("候选补丁已改变")
        results = checks(task, base, patch)
        if old.keys() != results.keys():
            raise ValueError("验收集合变化")
        (dest / "checks.json").write_text(json.dumps(results, indent=2), encoding="utf8")
    except _ERRORS as error:
        receipt.reason = f"验收未完成（{type(error).__name__}），请核查补丁及环境。"
        return receipt
    receipt.fixed = sum(results[k] for k in old if not old[k])
    receipt.retained = sum(results[k] for k in old if old[k])
    receipt.status = "resolved" if all(results.values()) else "unresolved"
    receipt.reason = (
        "全部隐藏测试通过。"
        if all(results.values())
        else "未通过 " + "、".join(k for k in results if not results[k])[:360]
    )
    if receipt.native_agents:
        receipt.reason += (
            " Codex 原生多 Agent，依次记录主线程和两个子线程。"
            "响应耗时按跨线程相邻用量更新间隔分配。子线程模型与档位未独立核实。"
        )
    return receipt


def _write_report(path: Path, raw: str) -> None:
    if path.parent.resolve() != path.parent.absolute():
        raise OSError("评测报告目录不能经过重定向")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{uuid4().hex}.tmp")
    stream = temp.open("x", encoding="utf8", newline="\n")
    try:
        with stream:
            stream.write(raw)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _archive_path(directory: Path, report: SweReport) -> Path:
    if not ROUND_ID.fullmatch(report.id):
        raise ValueError("历史记录编号无效")
    return directory / f"{ARCHIVE_PREFIX}{report.id}.json"


def archive(folder: Path, directory: Path) -> None:
    """仅导入可信轮次已发布的脱敏报告，不读补丁或重新判分。"""
    report = load_report(folder / "report.json")
    if report.id != folder.name:
        raise ValueError("历史记录与轮次编号不符")
    path = _archive_path(directory, report)
    if path.exists():
        if load_report(path) != report:
            raise ValueError("该编号已归档其他内容")
        return
    _write_report(path, report.model_dump_json())


def publish(folder: Path, directory: Path) -> SweReport:
    data, baseline = _read(folder)
    runtime_cases = []
    for case, task in zip(data.cases, TASKS, strict=True):
        case.direct = evaluate(task, case.base, baseline[task.id], folder, "direct")
        platform = evaluate(task, case.base, baseline[task.id], folder, "platform")
        if platform and platform.runtime_policy:
            runtime_cases.append(task.id)
        case.platform = platform
    if runtime_cases:
        data.model = f"runtime[{','.join(runtime_cases)}] / base={data.model}"[:160]
    data.created = datetime.now(UTC).isoformat()
    report = SweReport.model_validate(data.model_dump())
    for entry in report.cases:
        for label, arm in (("直连", entry.direct), ("工作台", entry.platform)):
            if arm and arm.status in ("resolved", "unresolved") and not arm.tool_trace:
                print(f"{entry.id} {label}缺少逐响应明细，不纳入细分对比。", file=sys.stderr)
    raw = report.model_dump_json()
    if len(raw.encode()) > _REPORT_BYTES:
        for row in report.cases:
            for result in (row.direct, row.platform):
                if result is not None:
                    omit_tool_subtypes(result)
        raw = report.model_dump_json()
        print("报告超限，已省略工具子类。", file=sys.stderr)
    if len(raw.encode()) > _REPORT_BYTES:
        # 不让附加诊断挤掉可读取的成绩，完整工具明细仍保存在各侧回执。
        for row in report.cases:
            for result in (row.direct, row.platform):
                if result is not None:
                    result.tool_trace = None
        raw = report.model_dump_json()
        if len(raw.encode()) > _REPORT_BYTES:
            raise ValueError("评测报告超过读取上限")
        print("报告超限，工具明细仅保留在各题回执中。", file=sys.stderr)
    _write_report(folder / "report.json", raw)
    _write_report(_archive_path(directory, report), raw)
    _write_report(directory / REPORT_NAME, raw)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=["prepare", "run", "grade", "archive"])
    parser.add_argument("round_id")
    parser.add_argument("--case", choices=[t.id for t in TASKS])
    parser.add_argument("--arm", choices=["direct", "platform"])
    parser.add_argument("--execute", action="store_true")
    forks = parser.add_mutually_exclusive_group()
    forks.add_argument(
        "--native-agents", action="store_true", help="JP-001 直连使用原生主线程和两个子线程"
    )
    forks.add_argument(
        "--runtime-policy", action="store_true", help="按本机配置和调度计划选模型，推理固定 low"
    )
    forks.add_argument("--fork", action="store_true", help="工作台从本轮公共资料派生独立临时会话")
    forks.add_argument("--warm-fork", action="store_true", help="工作台先额外推理一次，再分叉")
    parser.add_argument(
        "--code-map", action="store_true", help="仅配合 --warm-fork，额外调用一次 Codex 梳理代码"
    )
    parser.add_argument(
        "--gemma-only", action="store_true", help="JP-001 实验，仅由 Gemma 和混合检索定位代码"
    )
    parser.add_argument(
        "--force-gemma", action="store_true", help="独占组 A–I 全开时，强制在定位前提取关键词"
    )
    parser.add_argument("--resume-access", metavar=("REQUEST_ID", "REVISION"), nargs=2)
    args = parser.parse_args()
    if args.force_gemma and not args.gemma_only:
        parser.error("--force-gemma 只能配合 --gemma-only 使用")
    if args.gemma_only and (not args.runtime_policy or args.case != "JP-001" or not args.execute):
        parser.error("--gemma-only 仅用于显式执行的 JP-001 工作台实际策略作答")
    if args.native_agents and (
        args.action != "run"
        or args.arm != "direct"
        or args.case != "JP-001"
        or not args.execute
        or args.resume_access
    ):
        parser.error("原生多 Agent 仅限新 JP-001 直连作答并显式执行")
    if args.code_map and not args.warm_fork:
        parser.error("--code-map 只能配合 --warm-fork 使用")
    if (args.fork or args.warm_fork or args.runtime_policy) and (
        args.action != "run" or args.arm != "platform" or args.resume_access
    ):
        parser.error("分叉或实际调度策略仅用于新工作台作答")
    if not ROUND_ID.fullmatch(args.round_id):
        parser.error("使用 swe- 开头的英文小写轮次编号")
    folder = _OUTPUT / args.round_id
    if folder.resolve() != folder:
        parser.error("目录不能经过重定向")
    if args.action == "prepare":
        folder.mkdir(parents=True)
        calibrate(folder, configured_codex_model())
    elif args.action == "archive":
        if args.execute or args.case or args.arm or args.resume_access:
            parser.error("归档只接收已核实的轮次编号")
        archive(folder, get_llm_log_directory(get_development_settings().logging))
    elif args.action == "grade":
        if not args.execute:
            parser.error("仅在核实本地补丁可信后使用 --execute 验收")
        publish(folder, get_llm_log_directory(get_development_settings().logging))
    else:
        if not args.execute or not args.case or not args.arm:
            parser.error("单次执行需要 --execute --case --arm")
        data, _ = _read(folder)
        task = next(t for t in TASKS if t.id == args.case)
        dest = folder / (task.id + "-" + args.arm)
        resume = None
        if args.resume_access:
            rid, rev = args.resume_access
            last = TrialReceipt.model_validate_json(
                read_snapshot(dest / "receipt.json", RECEIPT_BYTES)
            )
            if (
                args.arm != "platform"
                or last.runtime_policy
                or last.status != "blocked"
                or last.request_id != rid
            ):
                parser.error("不匹配原受阻请求")
            resume = (rid, int(rev))
            dest = dest / "continuation"
        modes = {"fork": args.fork, "warm_fork": args.warm_fork}
        if args.native_agents:
            modes["native_agents"] = True
        if args.code_map:
            modes["code_map"] = True
        if args.runtime_policy:
            modes["runtime_policy"] = True
        if args.gemma_only:
            modes["gemma_only"] = True
        if args.force_gemma:
            modes["force_gemma"] = True
        result = attempt(
            task,
            base_commit(task),
            data.model,
            args.arm,
            dest,
            resume_access=resume,
            **modes,
        )
        print(result.reason)
    print(folder)


if __name__ == "__main__":
    main()
