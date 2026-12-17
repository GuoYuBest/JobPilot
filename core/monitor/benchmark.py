"""离线工作流基准，仅可信本地命令可启动。复用现有模拟角色、工具与验收断言。"""

from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

import pytest

from backend.config import get_development_settings
from core.development import development_build_id
from core.logger.llm_log import get_llm_log_directory

from .backend.evaluation_store import BenchmarkGroup, BenchmarkRun, save_benchmark

# 每个场景计一次，其所有参数分支都通过才算通过。变更样本或预期时升级套件版本。
_SUITE = "workflow-v1"
_CASES = {
    "需求与授权": (
        "chat_host_binds_history_without_granting_execution",
        "chat_stops_before_breakdown_for_unresolved_document",
        "resume_clarification_uses_one_request_and_fresh_authorization",
    ),
    "拆分与开发": (
        "chat_uses_one_document_and_ordered_subtasks_under_one_request",
        "grouped_delivery_preserves_acceptance_with_fewer_developer_calls",
        "breakdown_preserves_separate_deliveries_and_external_dependencies",
    ),
    "中断与恢复": (
        "web_cancellation_keeps_inflight_receipt_and_stops_later_calls",
        "web_resumes_only_pending_work_after_log_rotation",
        "web_lost_receipt_after_write_stays_unconfirmed_across_restart",
    ),
    "返工与审查": (
        "independent_test_and_review_share_rounds_and_retest_all",
        "third_repair_stops_on_same_task_and_cannot_be_reauthorized",
        "invalid_or_failed_review_cannot_confirm_delivery",
    ),
}


class _Results:
    def __init__(self) -> None:
        self.passed: set[str] = set()
        self.blocked: set[str] = set()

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


def main() -> int:
    directory = get_llm_log_directory(get_development_settings().logging)
    source = Path(__file__).resolve().parents[2] / "tests" / "test_development.py"
    targets = [f"{source}::test_{case}" for cases in _CASES.values() for case in cases]
    results = _Results()
    started = datetime.now(UTC)
    version = development_build_id()
    start = perf_counter()
    code = pytest.main(
        ["--disable-plugin-autoload", "-q", "--tb=short", "--show-capture=no", *targets],
        plugins=[results],
    )
    if code not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        return int(code)
    run = BenchmarkRun(
        suite=_SUITE,
        started=started,
        build_id=version,
        elapsed_ms=round((perf_counter() - start) * 1000, 2),
        groups=results.groups(),
    )
    save_benchmark(directory, run)
    print(run.model_dump_json())
    return int(any(group.passed != group.total for group in run.groups))


if __name__ == "__main__":
    raise SystemExit(main())
