"""入口主 Codex 在实际核验并本地提交后，显式绑定开发任务和当前提交。"""

import argparse
import os
import sqlite3
import subprocess
from pathlib import Path

from backend.config import get_development_settings
from workbench.capture.session import capture_request
from workbench.logger import request_context
from workbench.logger.llm_log import get_llm_log_directory
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.monitor.backend.event_feed import iter_history
from workbench.workflow.delivery import DeliveryReceipt, delivery_gap
from workbench.workflow.delivery_monitor import DeliveryMonitor
from workbench.workflow.task_store import TaskConflictError, TaskSession, get_development_task

_ROOT = Path(__file__).resolve().parents[2]


def _check_commit(commit_id: str) -> None:
    """只核实提交身份与非空改动。实际范围和逐项验收由入口核查。"""

    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", "--no-pager", "--no-replace-objects", *args],
            cwd=_ROOT,
            capture_output=True,
            timeout=10,
            check=False,
            env={
                key: value
                for key, value in os.environ.items()
                if not key.upper().startswith("GIT_")
            },
        )

    head = git("rev-parse", "--verify", "HEAD^{commit}")
    if head.returncode or head.stdout.strip() != commit_id.encode("ascii"):
        raise ValueError("提交与当前项目不符")
    diff = git("diff-tree", "--root", "--quiet", "--exit-code", commit_id)
    if diff.returncode != 1:
        raise ValueError("无法确认该提交包含改动")


def confirm_delivery(request_id: str, receipt: DeliveryReceipt) -> None:
    if CHILD_MARKER in os.environ:
        raise PermissionError("角色不能确认交付")
    task = get_development_task(request_id)
    if task is None or task.revision != receipt.revision or task.delivery:
        raise TaskConflictError("任务版本不匹配或已确认")
    if task.is_evaluation or delivery_gap(task.state) is not None:
        raise ValueError("缺少完整的开发、测试或只读审查依据")
    settings = get_development_settings()
    directory = get_llm_log_directory(settings.logging)
    monitor = DeliveryMonitor()
    for event in iter_history(directory):
        if event is not None and event.request_id == request_id:
            monitor.add(event)
    if not monitor.matches(task.state):
        raise ValueError("缺少与原任务有效回执匹配的监测依据")
    _check_commit(receipt.commit_id)
    TaskSession(task).confirm_delivery(receipt)
    if settings.capture.enabled and not task.is_evaluation:
        with (
            request_context(request_id),
            capture_request(settings.capture, request_id, resume=True, excluded=False) as capture,
        ):
            if capture:
                capture.begin(resume=True, chat=True, build=None)
                capture.finalize(
                    "delivery_confirmed",
                    task.state,
                    len(task.state.dispatch_runs),
                    delivery=receipt,
                )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--request", required=True, help="完整开发请求编号")
    parser.add_argument("--revision", required=True, type=int, help="核验时的任务版本")
    parser.add_argument("--commit", required=True, help="已核对改动范围的当前提交完整 SHA")
    parser.add_argument(
        "--checked", required=True, type=int, nargs="+", help="逐项核验通过的全部子任务编号"
    )
    args = parser.parse_args()
    try:
        receipt = DeliveryReceipt(
            revision=args.revision, commit_id=args.commit, checked_ids=tuple(args.checked)
        )
        confirm_delivery(args.request, receipt)
    except TaskConflictError:
        print("未确认。请核对原任务版本和已有交付记录。")
        return 1
    except ValueError:
        print("未确认。请核对完整编号、验收项、开发与验证回执及当前提交。")
        return 1
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        print("交付记录无法核实。请检查入口权限、本机任务库和 Git，勿自动重试。")
        return 1
    print("已保存入口交付确认。请刷新原任务核对。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
