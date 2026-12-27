"""旧工作台工作流基准的历史样本定义。"""

import argparse
from pathlib import Path

import pytest

from workbench.evaluation.evaluation_store import (
    BenchmarkGroup,
    Branch,
    WorkflowSample,
)
from workbench.monitor.backend.event_feed import iter_history

# 每个场景计一次，其所有参数分支都通过才算通过。变更样本或预期时升级套件版本。
_SUITE = "workflow-v1"
# 每个内层列表是一条参数分支中按时间排列的请求暂停与结束状态，顺序同测试定义。
_CASES: dict[str, dict[str, tuple[str, list[Branch]]]] = {
    "需求与授权": {
        "chat_host_binds_history_without_granting_execution": (
            "历史消息不授予执行权限",
            [["routed", "routed", "unavailable"]],
        ),
        "chat_stops_before_breakdown_for_unresolved_document": (
            "需求未明确时停止拆分",
            [["clarify"], ["unavailable"]],
        ),
        "resume_clarification_uses_one_request_and_fresh_authorization": (
            "澄清后重新核验授权",
            [["clarify", "routed"], ["clarify", "routed"]],
        ),
    },
    "拆分与开发": {
        "chat_uses_one_document_and_ordered_subtasks_under_one_request": (
            "按同一份需求顺序执行",
            [["routed"]],
        ),
        "grouped_delivery_preserves_acceptance_with_fewer_developer_calls": (
            "合并开发保留验收条件",
            [["routed", "routed"]],
        ),
        "breakdown_preserves_separate_deliveries_and_external_dependencies": (
            "保留独立交付项和外部依赖",
            [["routed"]],
        ),
    },
    "中断与恢复": {
        "web_cancellation_keeps_inflight_receipt_and_stops_later_calls": (
            "取消后保留已有回执",
            [["unavailable"]],
        ),
        "web_resumes_only_pending_work_after_log_rotation": (
            "日志轮转后只恢复未完成项",
            [["routed"]],
        ),
        "web_lost_receipt_after_write_stays_unconfirmed_across_restart": (
            "写入后缺回执禁止重跑",
            [["error", "error"]],
        ),
    },
    "返工与审查": {
        "independent_test_and_review_share_rounds_and_retest_all": (
            "测试与审查共享修复轮次",
            [["routed"]],
        ),
        "third_repair_stops_on_same_task_and_cannot_be_reauthorized": (
            "三轮修复后等待人工介入",
            [["clarify"], ["clarify"]],
        ),
        "invalid_or_failed_review_cannot_confirm_delivery": (
            "审查异常时阻止交付",
            [["error"], ["unavailable"], ["error"]],
        ),
    },
}


class _Results:
    def __init__(self, *, collect_states: bool = False) -> None:
        self.collect_states = collect_states
        self.passed: set[str] = set()
        self.blocked: set[str] = set()
        self.observed: dict[str, list[Branch]] = {}

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item: pytest.Item) -> None:
        # 只读本次模拟 CLI 夹具生成的临时日志。清理前按分支取状态，不取参数或正文。
        if (
            not self.collect_states
            or not isinstance(item, pytest.Function)
            or "cli" not in item.funcargs
        ):
            return
        directory = item.funcargs.get("tmp_path")
        if not isinstance(directory, Path):
            return
        case = item.name.partition("[")[0].removeprefix("test_")
        branch: Branch = []
        for event in iter_history(directory):
            if event is None:
                branch.append("unknown")
            elif event.event == "request.paused":
                branch.append("clarify" if event.status == "clarify" else "unknown")
            elif event.event == "request.finished":
                match event.status:
                    case "routed" | "unavailable" | "error" as status:
                        branch.append(status)
                    case _:
                        branch.append("unknown")
        self.observed.setdefault(case, []).append(branch)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        case = report.nodeid.split("::")[-1].split("[")[0].removeprefix("test_")
        if not report.passed or hasattr(report, "wasxfail"):
            self.blocked.add(case)
        elif report.when == "call":
            self.passed.add(case)

    def groups(self) -> list[BenchmarkGroup]:
        successes = self.passed - self.blocked
        return [
            BenchmarkGroup(name=name, total=len(cases), passed=len(successes.intersection(cases)))
            for name, cases in _CASES.items()
        ]

    def samples(self) -> list[WorkflowSample]:
        return [
            WorkflowSample(
                name=name,
                group=group,
                expected=expected,
                observed=self.observed.get(case, []),
                assertions=case in self.passed and case not in self.blocked,
            )
            for group, cases in _CASES.items()
            for case, (name, expected) in cases.items()
        ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--langsmith", action="store_true", help=argparse.SUPPRESS)
    parser.parse_args(argv)
    parser.error("旧工作台工作流基准已退役，历史结果仍可查询")


if __name__ == "__main__":
    raise SystemExit(main())
