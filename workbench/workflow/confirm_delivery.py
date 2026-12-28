"""旧工作台交付确认入口已退役。"""

import os
import subprocess
from pathlib import Path

from workbench.workflow.delivery import DeliveryReceipt
from workbench.workflow.task_decisions import DecisionDeniedError

_RETIRED = "旧工作台交付确认已退役。已有凭据仍可查询。"


_ROOT = Path(__file__).resolve().parents[2]


def _git_commit(
    *args: str, root: Path | None = None, index_file: Path | None = None
) -> subprocess.CompletedProcess[bytes]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    if index_file is not None:
        if not index_file.is_absolute():
            raise ValueError("临时 Git 索引须使用绝对路径")
        env["GIT_INDEX_FILE"] = str(index_file)
    return subprocess.run(
        ["git", "--no-pager", "--no-replace-objects", "-c", "core.fsmonitor=false", *args],
        cwd=_ROOT if root is None else root,
        capture_output=True,
        timeout=10,
        check=False,
        env=env,
    )


def _check_commit(commit_id: str, *, root: Path | None = None) -> None:
    """只核实提交身份与非空改动。实际范围和逐项验收由入口核查。"""
    head = _git_commit("rev-parse", "--verify", "HEAD^{commit}", root=root)
    if head.returncode or head.stdout.strip() != commit_id.encode("ascii"):
        raise ValueError("提交与当前项目不符")
    diff = _git_commit("diff-tree", "--root", "--quiet", "--exit-code", commit_id, root=root)
    if diff.returncode != 1:
        raise ValueError("无法确认该提交包含改动")


def confirm_delivery(_request_id: str, _receipt: DeliveryReceipt) -> None:
    raise DecisionDeniedError(_RETIRED)


def main() -> int:
    print(_RETIRED)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
