"""仅在 Gemma 独占定位的评测中收窄模型工具和补读范围。"""

import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from workbench.agents import Role

from . import check_tools, evidence_scope, source_tools
from .tool_scope import ToolError

ALLOWED_TOOLS = frozenset(
    {
        "read_batch",
        "git_status",
        "git_diff",
        "check_diff",
        "verify_python",
        "run_tests",
        "run_lint",
        "type_check",
    }
)


def check_workspace(root: Path) -> evidence_scope.EvidenceScope | None:
    scope = evidence_scope.current_evidence()
    if scope is not None and scope.root != root:
        raise ValueError("定位证据与评测副本不一致")
    return scope


@dataclass(repr=False)
class ReadGate:
    """一次只读批次内共享路径和 Git 清单，原工具仍须核验快照与角色续读编号。"""

    scope: evidence_scope.EvidenceScope
    role: Role
    stop_errors: frozenset[str]

    @cached_property
    def _paths(self) -> set[str]:
        return {key.partition(":")[0] for key in self.scope.known}

    @cached_property
    def _changed(self) -> set[str] | None:
        try:
            return {row[3:] for row in check_tools._changes(self.scope.root)}
        except (ValueError, ToolError) as exc:
            if isinstance(exc, ToolError) and exc.code in self.stop_errors:
                raise
            return None

    def first_denial(self, items: list[str]) -> str | None:
        for item in items:
            if item.startswith("@more-"):
                continue
            try:
                path, marker, selector = source_tools._split_item(self.scope.root, item)
            except (ValueError, ToolError) as exc:
                if isinstance(exc, ToolError) and exc.code in self.stop_errors:
                    raise
                return "invalid_item"
            if path.endswith(".md"):
                continue
            if path not in self._paths:
                if self._changed is None:
                    return "change_check_failed"
                if path not in self._changed:
                    return "unlisted_path"
            if not marker:
                continue
            if marker != ":":
                return "unsupported_selector"
            if bounds := source_tools._RANGE.fullmatch(selector):
                if any(number.startswith("0") for number in bounds.groups()):
                    return "invalid_range"
                continue
            if path + ":" + re.sub(r"@[1-9][0-9]*$", "", selector) not in self.scope.known:
                return "unlisted_symbol"
        return None
