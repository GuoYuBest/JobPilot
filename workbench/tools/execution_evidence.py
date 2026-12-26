"""一次角色调用内，用宿主沙箱与 App Server 的配对回执核实执行证据。"""

import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, model_validator

from workbench.agents import Role
from workbench.logger import get_request_id, is_current_request, log_event
from workbench.retrieval.index import _is_test

from .check_tools import (
    format_python_checks,
    has_diff_receipt,
    is_test_target,
    iter_check_targets,
    parse_diff_page,
    source_failure_paths,
    split_test_failure,
)
from .tool_reply import BATCH_LIMIT, ToolBody, decode_reply
from .tool_scope import SECRET_LINE, ToolError, _allowed, normalize_path

_TESTS = {"run_tests", "verify_python"}
_CHECKS = _TESTS | {"check_diff", "type_check", "run_lint", "verify_frontend"}
_GIT = {"git_diff", "git_status"}
_REJECTED_CHECK_INPUT = {"invalid_arguments", "invalid_path", "invalid_test"}
_MAX_HUNKS = 3
_MAX_REVIEW_RECOVERY_PATHS = 16
type _Recheck = Callable[[list[tuple[str, object]]], Iterator[ToolBody]]


def _is_safe_path(name: str) -> bool:
    return (
        bool(re.fullmatch(r"[\w][\w./-]*", name))
        and not SECRET_LINE.search(name)
        and _allowed(name)
    )


def _head_hunks(diff: str, paths: set[str]) -> tuple[str, ...]:
    """仅提取已签收文件相对 HEAD 的新侧区间（含上下文），不归因到单次补丁。"""
    if not paths or "[redacted]" in diff or "… [truncated]" in diff:
        return ()
    hints: list[str] = []
    path = ""
    # Git 的正文行带空格或 +/- 前缀。只按 LF 分隔，源码里的其他换行符不能伪造头部。
    for row in diff.split("\n"):
        if row.startswith("diff --git "):
            header = re.fullmatch(r"diff --git a/(\S+) b/\1", row)
            path = header[1] if header and header[1] in paths else ""
        elif path and (match := re.match(r"@@ -\d+(?:,\d+)? \+(\d{1,7})(?:,(\d{1,7}))? @@", row)):
            start, count = int(match[1]), int(match[2] or 1)
            end = start + count - 1
            if 0 < start <= end < 10_000_000:
                hint = f"{path}:{start}-{end}"
                if hint not in hints:
                    hints.append(hint)
                if len(hints) == _MAX_HUNKS:
                    break
    return tuple(hints)


class VerificationEvidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    tests_passed: NonNegativeInt = 0
    failed: NonNegativeInt = 0
    is_confirmed: bool = True
    has_test_failure: bool = False
    changes: NonNegativeInt = 0
    diff_read: bool = False
    review_complete: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    frontend_passed: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    preflight_verified: bool = Field(default=False, exclude_if=lambda value: not value)
    verified_targets: tuple[str, ...] = ()
    changed_paths: tuple[str, ...] = ()
    head_hunks: tuple[str, ...] = Field(
        default=(), max_length=_MAX_HUNKS, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _check_evidence(self) -> Self:
        for hint in self.head_hunks:
            match = re.fullmatch(r"(.+):([1-9][0-9]{0,6})-([1-9][0-9]{0,6})", hint)
            if (
                not self.is_confirmed
                or not self.diff_read
                or not match
                or match[1] not in self.changed_paths
                or int(match[2]) > int(match[3])
            ):
                raise ValueError("差异定位必须属于本轮已核实文件")
        if (
            (self.review_complete and (not self.is_confirmed or not self.diff_read))
            or (self.frontend_passed and (not self.is_confirmed or self.failed))
            or bool(self.tests_passed) != bool(self.verified_targets)
            or self.tests_passed < len(self.verified_targets)
            or (self.failed and self.tests_passed)
            or (self.has_test_failure and not self.failed)
            or (not self.is_confirmed and (self.tests_passed or self.has_test_failure))
            or (self.preflight_verified and not self.is_confirmed)
            or (self.changed_paths and not self.changes)
            or any(not is_test_target(p) for p in self.verified_targets)
            or any(not _is_safe_path(p) for p in self.verified_targets + self.changed_paths)
            or any(
                len(set(paths)) != len(paths)
                for paths in (self.verified_targets, self.changed_paths, self.head_hunks)
            )
        ):
            raise ValueError("验证证据不完整或路径无效")
        return self

    @property
    def has_verified(self) -> bool:
        return bool(
            self.is_confirmed and self.tests_passed and self.verified_targets and not self.failed
        )


def _test_outcome(name: str, targets: list[str], body: ToolBody) -> tuple[int, set[str], set[str]]:
    """返回全通过计数与文件，或已核准的用例失败。其他结果均不能作为缺陷依据。"""
    files = {target.partition("::")[0] for target in targets}
    if not all(map(_is_safe_path, files)):
        raise ValueError
    failed = body.status == "error"
    text = body.text
    if name == "verify_python":
        # 只有前三步成功且第四步明确执行，才允许按 pytest 的结果核验。
        first = text.partition("\n")[0].removeprefix("[预检及 check_diff] 完成 ")
        checks = format_python_checks([first, "ruff OK", "mypy OK", "ok"])
        prefix = checks.rpartition("\n")[0] + "\n[run_tests] " + ("失败\n" if failed else "完成 ")
        if not text.startswith(prefix):
            raise ValueError
        text = text[len(prefix) :]
    elif not failed:
        prefix = ", ".join(targets) + ": "
        if not text.startswith(prefix):
            raise ValueError
        text = text[len(prefix) :]
    if failed:
        summary, _, detail = text.partition("\n")
        nodes, can_recheck = split_test_failure(detail)
        failures = re.fullmatch(r"([1-9][0-9]{0,5}) failed(?:, [1-9][0-9]{0,5} passed)?", summary)
        if (
            body.error != "check_failed"
            or body.exit_code != 1
            or not failures
            or len(nodes) != min(10, int(failures[1]))
            or any(
                "::" not in node
                or not is_test_target(node)
                or not any(node == target or node.startswith(target + "::") for target in targets)
                for node in nodes
            )
        ):
            raise ValueError
        # 节点最多展示十个。仅完整且逐条定位的断言可在本轮追踪修补。
        return 0, set(), set(nodes) if can_recheck and len(nodes) == int(failures[1]) else set()
    count = re.fullmatch(r"([1-9][0-9]{0,5}) passed", text)
    if not count or int(count[1]) < len(files):
        raise ValueError
    return int(count[1]), files, set()


@dataclass
class _SourceFailure:
    sources: set[str]
    tests: set[str]
    diagnostics: set[str]
    is_patched: bool = False
    is_rechecked: bool = False


@dataclass
class _TestFailure:
    sources: set[str]
    tests: set[str]
    patches: set[str]
    is_rechecked: bool = False


def _is_source_patch(name: str, edit: dict[str, Any]) -> bool:
    kind = edit.get("kind")
    return (
        name.startswith(("backend/", "workbench/"))
        and name.endswith(".py")
        and not _is_test(name.casefold())
        and Path(name).name.casefold() != "conftest.py"
        and _is_safe_path(name)
        and isinstance(kind, dict)
        and kind.get("type") == "update"
        and not any(value is not None for key, value in kind.items() if key != "type")
        and isinstance(edit.get("diff"), str)
        and bool(edit["diff"].strip())
    )


@dataclass
class _ReviewPages:
    path: str
    digest: str
    total: int
    end: int
    parts: list[str]


@dataclass(frozen=True, slots=True)
class _ReviewRecovery:
    status: str
    diffs: dict[str, bytes]
    files: dict[str, bytes]


class _Review:
    """只核对沙箱可见改动。清单、正文回执均来自当前只读审查。"""

    def __init__(self) -> None:
        self.status = ""
        self.tracked: set[str] = set()
        self.added: set[str] = set()
        self.diffs: dict[str, bytes] = {}
        self.paged: dict[str, tuple[str, int]] = {}
        self.pending_page: _ReviewPages | None = None
        self.files: dict[str, bytes] = {}
        self.has_global_diff = False

    def _clear(self) -> None:
        self.status = ""
        self.tracked.clear()
        self.added.clear()
        self.diffs.clear()
        self.paged.clear()
        self.pending_page = None
        self.files.clear()
        self.has_global_diff = False

    @staticmethod
    def _manifest(text: str) -> tuple[set[str], set[str]] | None:
        tracked, added = set[str](), set[str]()
        for row in text.split("\n"):
            if not re.fullmatch(r"(?:[ MADTC]{2}|\?\?) .+", row) or not _is_safe_path(row[3:]):
                return None
            (added if row.startswith("??") else tracked).add(row[3:])
        return tracked, added

    def _status(self, text: str) -> None:
        manifest = self._manifest(text)
        if manifest is None:
            self._clear()
            return
        if text != self.status:
            self._clear()
            self.status = text
            self.tracked, self.added = manifest

    @staticmethod
    def _blocks(text: str) -> Iterator[tuple[str, str]]:
        # 只识别行首 Git 头和真实差异块，源码行带有空格或 +/- 前缀。
        for block in re.split(r"(?m)(?=^diff --git )", text):
            match = re.match(r"diff --git a/(\S+) b/\1\n", block)
            if match and re.search(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", block):
                yield match[1], block

    def expand_diff(self, body: ToolBody, recheck: _Recheck, *, max_files: int) -> str | None:
        """补齐合并读取的截断差异，保留逐文件原文以供实际签收。"""
        header = "[git_status]\n"
        status, separator, _ = body.text.removeprefix(header).partition("\n[git_diff]\n")
        if (
            body.status != "ok"
            or not body.truncated
            or "[redacted]" in body.text
            or not body.text.startswith(header)
            or not separator
            or (manifest := self._manifest(status)) is None
        ):
            return None
        paths = sorted(manifest[0])
        if not 1 <= len(paths) <= max_files:
            return None
        calls: list[tuple[str, object]] = [("git_diff", {"path": path}) for path in paths]
        # 只在读取差异后复查一次状态，避免同批状态缓存掩盖清单变化。
        calls.append(("git_status", {}))
        *diffs, current = recheck(calls)
        if current.status != "ok" or current.truncated or current.text != status:
            return None
        for path, diff in zip(paths, diffs, strict=True):
            if (
                diff.status != "ok"
                or diff.truncated
                or "[redacted]" in diff.text
                or not diff.text.endswith("\n")
                or list(self._blocks(diff.text)) != [(path, diff.text)]
            ):
                return None
        text = header + status + separator + "".join(diff.text for diff in diffs)
        return text if len(text) <= BATCH_LIMIT else None

    def record(self, name: str, args: dict[str, Any], body: ToolBody) -> None:
        if not isinstance(args, dict) or not isinstance(args.get("path", ""), str):
            self._clear()
            return
        text = body.text
        complete = body.status == "ok" and not body.truncated and "[redacted]" not in text
        if name == "read_batch":
            items = args.get("items")
            if isinstance(items, list):
                paths = self.added.intersection(item for item in items if isinstance(item, str))
                for added_path in paths:
                    if not complete:
                        self.files.pop(added_path, None)
                    elif len(items) == 1 and text.startswith("[1 ok]\n"):
                        self.files[added_path] = sha256(text.encode()).digest()
            return
        if name == "git_status":
            self._status(text if complete else "")
            return
        if args.get("include_status"):
            status, sep, text = text.removeprefix("[git_status]\n").partition("\n[git_diff]\n")
            self._status(status if sep and body.text.startswith("[git_status]\n") else "")
        path = args.get("path")
        if not path:
            self.has_global_diff = complete
            self.diffs.clear()
            self.paged.clear()
            self.pending_page = None
        else:
            self.diffs.pop(path, None)
            self.paged.pop(path, None)
            if self.pending_page and self.pending_page.path == path:
                self.pending_page = None
        if not complete:
            return
        for changed, block in self._blocks(text):
            if changed in self.tracked and (not path or changed == path):
                self.diffs[changed] = sha256(block.encode()).digest()

    def confirm_page(self, args: dict[str, Any], body: ToolBody) -> None:
        """只拼接当前清单下、以相同摘要顺序签收的单文件差异。"""
        path, start = args.get("path"), args.get("page_start")
        chain, self.pending_page = self.pending_page, None
        if not isinstance(path, str) or path not in self.tracked:
            return
        self.diffs.pop(path, None)
        self.paged.pop(path, None)
        page = parse_diff_page(body.text) if body.status == "ok" and not body.truncated else None
        if (
            page is None
            or "[redacted]" in body.text
            or type(start) is not int
            or start != page.start
            or ((start or args.get("page_digest")) and args.get("page_digest") != page.digest)
        ):
            return
        if start == 0:
            chain = _ReviewPages(path, page.digest, page.total, 0, [])
        if chain is None or (chain.path, chain.digest, chain.total, chain.end) != (
            path,
            page.digest,
            page.total,
            page.start,
        ):
            return
        chain.parts.append(page.text)
        chain.end = page.end
        if page.end < page.total:
            self.pending_page = chain
            return
        text = "".join(chain.parts)
        digest = sha256(text.encode())
        if digest.hexdigest() == page.digest and list(self._blocks(text)) == [(path, text)]:
            self.diffs[path] = digest.digest()
            self.paged[path] = (page.digest, page.total)

    def covers(self, expected: frozenset[str], recheck: _Recheck) -> bool:
        if not self.status or not expected <= self.tracked | self.added:
            log_event("agent.review.manifest", "审查缺少完整变更清单", role=Role.CODE_REVIEWER)
        elif not self.tracked <= self.diffs.keys() or not (self.tracked or self.has_global_diff):
            log_event("agent.review.diff", "审查缺少完整差异", role=Role.CODE_REVIEWER)
        elif not self.added <= self.files.keys():
            log_event("agent.review.added", "审查缺少新增文件全文", role=Role.CODE_REVIEWER)
        else:
            return self._matches_current(recheck) and (
                not self.paged or self._status_current(recheck)
            )
        return False

    def _matches_current(self, recheck: _Recheck) -> bool:
        # 按文件比对，避免完整差异超出单次工具上限。
        calls: list[tuple[str, object]] = [("git_status", {})]
        for path in self.diffs:
            page_args = (
                {"page_start": 0, "page_digest": self.paged[path][0]} if path in self.paged else {}
            )
            calls.append(("git_diff", {"path": path, **page_args}))
        calls.extend(("read_batch", {"items": [path]}) for path in self.files)
        digests = [
            sha256(self.status.encode()).digest(),
            *self.diffs.values(),
            *self.files.values(),
        ]
        pages = [None, *(self.paged.get(path) for path in self.diffs), *([None] * len(self.files))]
        for body, digest, paged in zip(recheck(calls), digests, pages, strict=True):
            if body.status == "error" or body.truncated or "[redacted]" in body.text:
                log_event("agent.review.unavailable", "审查无法复核变更", role=Role.CODE_REVIEWER)
                return False
            if paged is None:
                matches = sha256(body.text.encode()).digest() == digest
            else:
                page = parse_diff_page(body.text)
                matches = page is not None and (page.start, page.digest, page.total) == (0, *paged)
            if not matches:
                log_event("agent.review.stale", "审查清单或文件已变化", role=Role.CODE_REVIEWER)
                return False
        return True

    def _status_current(self, recheck: _Recheck) -> bool:
        # 同批会共享状态快照，末次检查须在另一沙箱批次独立执行。
        (current,) = recheck([("git_status", {})])
        if current.status == "ok" and not current.truncated and current.text == self.status:
            return True
        log_event("agent.review.stale", "审查清单或文件已变化", role=Role.CODE_REVIEWER)
        return False

    def prepare_recovery(
        self, expected: frozenset[str], recheck: _Recheck
    ) -> tuple[tuple[str, ...], _ReviewRecovery] | None:
        missing = tuple(sorted(self.tracked - self.diffs.keys()))
        if (
            not self.status
            or not expected <= self.tracked | self.added
            or not self.added <= self.files.keys()
            or not 1 <= len(missing) <= _MAX_REVIEW_RECOVERY_PATHS
            or not self._matches_current(recheck)
        ):
            return None
        calls: list[tuple[str, object]] = [
            ("git_diff", {"path": p, "page_start": 0}) for p in missing
        ]
        diff_digests = self.diffs.copy()
        for path, body in zip(missing, recheck(calls), strict=True):
            page = (
                parse_diff_page(body.text)
                if body.status == "ok" and not body.truncated and "[redacted]" not in body.text
                else None
            )
            if (
                page is None
                or page.start != 0
                or not page.text.startswith(f"diff --git a/{path} b/{path}\n")
            ):
                return None
            diff_digests[path] = bytes.fromhex(page.digest)
        if not self._status_current(recheck):
            return None
        return missing, _ReviewRecovery(self.status, diff_digests, self.files.copy())


def supports_preflight(role: Role) -> bool:
    """标准工具通道目前只给后端开发签收开工用例。"""
    return role == Role.BACKEND_DEVELOPER


class _Turn:
    """每个已绑定的会话只由 App Server 收包循环顺序写入。"""

    def __init__(self, root: Path, role: Role, *, preflight: bool = False) -> None:
        self.root = root
        self.role = role
        self.review = _Review() if role == Role.CODE_REVIEWER else None
        self.expected: frozenset[str] = frozenset()
        self.source_failures: list[_SourceFailure] = []
        self.test_failures: list[_TestFailure] = []
        self.pending: dict[str, tuple[bool, bytes, bool | None]] = {}
        self.active: dict[str, str] = {}
        self.edited: set[str] = set()
        self.visible: set[str] = set()
        self.head_hunks: tuple[str, ...] = ()
        self.verified: set[str] = set()
        self.passed = self.failed = self.changes = 0
        self.diff_read = self.finished = False
        self.review_complete: bool | None = None
        self.frontend_passed: bool | None = None
        self.is_confirmed = True
        self.has_test_failure = False
        self.preflight_verified = False
        self._preflight_open = preflight and supports_preflight(role)
        self._preflight_receipts: set[str] = set()
        self._rejected_check_input = False
        self._unverified_edit = False
        self._review_pages: dict[str, tuple[str, dict[str, Any], ToolBody]] = {}
        self._review_recovery: _ReviewRecovery | None = None

    def _mark_unknown(self) -> None:
        self.is_confirmed = False
        self.failed += 1

    def observe_native(self, item: dict[str, Any], completed: bool) -> None:
        # shell 无法证明只读。开始和结束均隔断先前验证，重叠的测试也不能算通过。
        self.passed = 0
        if self.frontend_passed is not None:
            self.frontend_passed = False
        self.has_test_failure = False
        for failure in self.source_failures:
            failure.is_rechecked = False
        # 放弃抵扣资格不会扣减 failed。未签收、命令或改动越界均保留原失败。
        if self.pending or item["type"] != "fileChange":
            self.test_failures.clear()
        for previous in self.test_failures:
            previous.is_rechecked = False
        self.verified.clear()
        self.visible.clear()
        self.head_hunks = ()
        self.diff_read = False
        if self.review:
            self.review = _Review()
        key, kind = item.get("id"), item["type"]
        if kind != "fileChange":
            self._preflight_open = False
        if not isinstance(key, str) or not key.strip():
            self._mark_unknown()
        elif not completed:
            if key in self.active:
                self._mark_unknown()
            self.active[key] = kind
        elif (
            self.active.pop(key, None) != kind
            or item.get("status") != "completed"
            or item.get("error") is not None
            or item.get("success") is False
        ):
            self._mark_unknown()
        elif kind == "fileChange":
            edits = item.get("changes")
            if not isinstance(edits, list) or not edits:
                self._preflight_open = False
                self._mark_unknown()
                return
            self.changes += 1
            patches = set()
            test_edits = 0
            known_edits = 0
            for edit in edits:
                if isinstance(edit, dict) and isinstance(path := edit.get("path"), str):
                    try:
                        name = normalize_path(self.root, path)
                    except ToolError:
                        continue
                    if _is_safe_path(name):
                        kind_data = edit.get("kind")
                        if (
                            isinstance(kind_data, dict)
                            and kind_data.get("type") in ("add", "delete", "update")
                            and all(v is None for k, v in kind_data.items() if k != "type")
                        ):
                            known_edits += 1
                            test_edits += int(name.startswith("tests/"))
                        self.edited.add(name)
                        if self.test_failures and _is_source_patch(name, edit):
                            patches.add(name)
                        for failure in self.source_failures:
                            if name in failure.diagnostics:
                                failure.is_patched = True
            if test_edits != len(edits):
                self._preflight_open = False
            if known_edits != len(edits):
                self._unverified_edit = True
            if len(patches) != len(edits):
                self.test_failures.clear()
            for previous in self.test_failures:
                previous.patches.update(patches)

    def _record_test(self, key: str, name: str, arguments: dict[str, Any], body: ToolBody) -> None:
        combined = name == "verify_python"
        targets = list(
            iter_check_targets(self.root, arguments["tests" if combined else "path"], is_test=True)
        )
        sources = set()
        if combined and self.role == Role.BACKEND_DEVELOPER and not self.active:
            sources = set(iter_check_targets(self.root, arguments["path"], is_test=False))
            if self.source_failures and not has_diff_receipt(body.text):
                raise ValueError
            if body.error == "check_failed" and body.exit_code == 1:
                paths = source_failure_paths(self.root, body.text)
                if paths and paths <= sources and all(map(_is_safe_path, sources)):
                    self.source_failures.append(_SourceFailure(sources, set(targets), paths))
                    self.failed += 1
                    return
        count, files, assertions = _test_outcome(name, targets, body)
        if (
            self._preflight_open
            and not self.active
            and name == "run_tests"
            and len(targets) == 1
            and "::" in targets[0]
            and (count > 0 or assertions == {targets[0]})
        ):
            self._preflight_receipts.add(key)
        checked = not combined or has_diff_receipt(body.text)
        if not count:
            self.has_test_failure = True
            self.failed += 1
            if (
                assertions
                and checked
                and not self.active
                and self.role == Role.BACKEND_DEVELOPER
                and all(map(_is_safe_path, sources))
            ):
                self.test_failures.append(_TestFailure(sources, set(targets) | assertions, set()))
            return
        self.passed += count
        self.verified.update(files)
        # 原约束保留到轮末。签收只核实身份，不能让迟到的成功覆盖后续修改。
        if sources:
            if checked:
                for previous in self.test_failures:
                    if (
                        previous.patches
                        and (not previous.sources or previous.patches <= previous.sources)
                        and previous.sources | previous.patches <= sources
                        and previous.tests.issubset(targets)
                    ):
                        previous.is_rechecked = True
            for failure in self.source_failures:
                if (
                    failure.is_patched
                    and failure.sources <= sources
                    and failure.tests.issubset(targets)
                ):
                    failure.is_rechecked = True

    def record_batch(
        self,
        entries: Sequence[tuple[str, tuple[str, object], dict[str, object]]],
        *,
        original_diffs: dict[str, dict[str, object]] | None = None,
    ) -> None:
        """仅在本批首份清单之前暂缓登记全文。之后清单再变仍须重新读取。"""
        if self.review:
            for i, (_, (name, args), _) in enumerate(entries):
                if name == "git_status" or (
                    name == "git_diff"
                    and isinstance(args, dict)
                    and args.get("include_status") is True
                ):
                    prefix = sorted(entries[: i + 1], key=lambda e: e[1][0] == "read_batch")
                    entries = [*prefix, *entries[i + 1 :]]
                    break
        for key, (name, args), reply in entries:
            original = original_diffs.get(key) if original_diffs else None
            self.record(key, name, args, reply, original=original)

    def expand_review_diff(
        self, reply: dict[str, Any], recheck: _Recheck, *, max_files: int
    ) -> dict[str, Any]:
        if self.review is None:
            return reply
        body = decode_reply("git_diff", reply)
        if (text := self.review.expand_diff(body, recheck, max_files=max_files)) is None:
            return reply
        bundle = ToolBody(status="ok", text=text, truncated=False, review_bundle=True)
        return {
            "success": True,
            "contentItems": [
                {"type": "inputText", "text": bundle.model_dump_json(exclude_unset=True)}
            ],
        }

    def record(
        self,
        key: str,
        name: str,
        arguments: Any,
        reply: dict[str, Any],
        *,
        original: dict[str, Any] | None = None,
    ) -> None:
        if name not in _CHECKS and name not in _GIT and not (self.review and name == "read_batch"):
            return
        body = decode_reply(
            name,
            reply,
            allow_review_bundle=(
                self.review is not None
                and isinstance(arguments, dict)
                and arguments.get("include_status") is True
                and arguments.get("path", "") == ""
            ),
        )
        # 宿主用沙箱原件核验测试目标和差异坐标，签收摘要仍绑定实际交付的 JSON。
        # 审查必须亲自收到完整变更，永远不能用被省略的材料补签。
        if original is not None:
            source = decode_reply(name, original)
            if (
                self.review
                or name not in ("git_diff", "run_tests")
                or source.status != "ok"
                or source.truncated
                or body.status != "ok"
                or body.truncated != (name == "git_diff")
            ):
                raise ValueError("精简回执与原始证据不符")
            body = source
        if self.review and name in (*_GIT, "read_batch"):
            if (
                name == "git_diff"
                and isinstance(arguments, dict)
                and arguments.get("page_start") is not None
            ):
                self._review_pages[key] = self.review.status, arguments, body
            else:
                self.review.record(name, arguments, body)
        if body.truncated and name in _CHECKS:
            self._mark_unknown()
            return
        # 以宿主实际执行时序归属验证。稍后到达的完成事件只确认，不得恢复旧证据。
        digest = sha256(reply["contentItems"][0]["text"].encode()).digest()
        rejected_input = None
        if self.role == Role.BACKEND_DEVELOPER and name in _TESTS:
            rejected_input = (
                body.error in _REJECTED_CHECK_INPUT
                and body.exit_code is None
                and (name == "run_tests" or not has_diff_receipt(body.text))
            )
        self.pending[key] = reply["success"], digest, rejected_input
        if rejected_input:
            # 这些检查在启动命令前就拒绝了输入。保留回显签收，不把它当成 pytest 失败。
            return
        if name == "verify_frontend":
            # 签收沿用同一摘要。前端成功不能增加 pytest 计数或抵扣先前失败。
            self.frontend_passed = body.status == "ok" and not self.active
            self.failed += int(body.status == "error")
        elif name in _TESTS:
            try:
                self._record_test(key, name, arguments, body)
            except (ToolError, ValueError, TypeError, KeyError):
                self._mark_unknown()
        elif body.status == "error":
            self.failed += int(name in _CHECKS)
        elif name in _GIT:
            status = body.text
            diff = ""
            self.head_hunks = ()
            if name == "git_diff":
                self.diff_read = True
                if arguments.get("include_status") is not True or not status.startswith(
                    "[git_status]\n"
                ):
                    return
                status, separator, diff = status.removeprefix("[git_status]\n").partition(
                    "\n[git_diff]\n"
                )
                if not separator or "… [truncated]" in status:
                    return
            elif body.truncated:
                return
            # git_status 由沙箱对照允许清单生成。只取本轮补丁与现存改动的交集。
            self.visible = {
                row[3:]
                for row in status.splitlines()
                if re.fullmatch(r"(?:[ MADTCU]{2}|\?\?) .+", row)
            } & self.edited
            self.head_hunks = () if body.truncated else _head_hunks(diff, self.visible)

    def confirm(self, item: dict[str, Any]) -> None:
        pending = self.pending.pop(item["id"], None)
        review_page = self._review_pages.pop(item["id"], None)
        if pending is None:
            return
        preflight = item["id"] in self._preflight_receipts
        self._preflight_receipts.discard(item["id"])
        success, digest, rejected_input = pending
        blocks = item.get("contentItems")
        if not (
            item.get("status") == ("completed" if success else "failed")
            and item.get("success") is success
            and item.get("error") is None
            and isinstance(blocks, list)
            and len(blocks) == 1
            and isinstance(blocks[0], dict)
            and blocks[0].get("type") == "inputText"
            and isinstance(text := blocks[0].get("text"), str)
            and sha256(text.encode()).digest() == digest
        ):
            self.is_confirmed = False
            self.failed += int(success)
            self.diff_read = False
            self.visible.clear()
        else:
            if review_page is not None and self.review:
                status, args, body = review_page
                if status == self.review.status:
                    self.review.confirm_page(args, body)
            if rejected_input is not None:
                self._rejected_check_input = rejected_input
                if rejected_input:
                    self.passed = 0
                    self.verified.clear()
            if preflight and self._preflight_open and not self.active:
                self.preflight_verified = True

    def recovery_hint(self, *, claimed_complete: bool) -> str | None:
        """只根据本次已签收的动作判断能否补做，不生成或重置验证证据。"""
        if not self.is_confirmed or self.pending or self.active or self._unverified_edit:
            return None
        if self.role == Role.FRONTEND_DEVELOPER:
            if (
                claimed_complete
                and self.edited
                and self.frontend_passed is False
                and not self.failed
            ):
                return "前端验证已失效。核对当前差异，重做本轮已获准的检查。"
            return None
        if self.role != Role.BACKEND_DEVELOPER:
            return None
        unresolved = self.failed - sum(failure.is_rechecked for failure in self.source_failures)
        unresolved -= sum(failure.is_rechecked for failure in self.test_failures)
        repairable = sum(not failure.is_rechecked for failure in self.source_failures)
        repairable += sum(not failure.is_rechecked for failure in self.test_failures)
        if unresolved:
            if unresolved == repairable:
                return "已有可定位的检查失败。按上轮诊断修补本项源码，然后逐项复验。"
            return None
        if self._rejected_check_input and not self.passed:
            return "检查输入已在执行前被拒绝。核对工具参数和授权目标后运行必要检查。"
        if claimed_complete and self.edited and not self.passed:
            return "本轮已有改动，但当前版本缺少通过的测试。核对实际差异并补做最终检查。"
        return None

    def review_recovery_paths(self, recheck: _Recheck) -> tuple[str, ...]:
        """只识别已签收清单中的差异缺口，宿主预读不计作模型覆盖。"""
        if (
            self.review is None
            or self._review_recovery is not None
            or not self.is_confirmed
            or not self.diff_read
            or self.active
            or self.pending
            or self.finished
        ):
            return ()
        if prepared := self.review.prepare_recovery(self.expected, recheck):
            paths, self._review_recovery = prepared
            return paths
        return ()

    def can_reformat_test_receipt(self, *, require_frontend: bool) -> bool:
        """只复用本轮未被后续操作失效的通过证据，不以回执正文确定结果。"""
        return (
            self.role is Role.TEST_ENGINEER
            and self.is_confirmed
            and self.passed > 0
            and bool(self.verified)
            and (not require_frontend or self.frontend_passed is True)
            and self.frontend_passed is not False
            and not self.failed
            and not self.has_test_failure
            and not self.active
            and not self.pending
            and not self.finished
            and not self.changes
            and not self._rejected_check_input
            and not self._unverified_edit
        )

    def finish(self, recheck: _Recheck) -> None:
        if self.review and self.is_confirmed and not self.active and not self.pending:
            recovery = self._review_recovery
            if recovery is not None and (
                recovery.status != self.review.status
                or recovery.diffs != self.review.diffs
                or recovery.files != self.review.files
            ):
                log_event(
                    "agent.review.recovery_incomplete", "补读后审查覆盖仍无法核实", role=self.role
                )
                self.review_complete = False
            else:
                self.review_complete = self.review.covers(self.expected, recheck)
        self.finished = True

    def snapshot(self) -> VerificationEvidence:
        if not self.finished or self.active or self.pending:
            return VerificationEvidence(is_confirmed=False, failed=self.failed + 1)
        if not self.is_confirmed:
            return VerificationEvidence(is_confirmed=False, failed=self.failed)
        failed = self.failed - sum(failure.is_rechecked for failure in self.source_failures)
        failed -= sum(failure.is_rechecked for failure in self.test_failures)
        return VerificationEvidence(
            has_test_failure=self.has_test_failure,
            tests_passed=0 if failed else self.passed,
            verified_targets=() if failed else tuple(sorted(self.verified)),
            failed=failed,
            changes=self.changes,
            changed_paths=tuple(sorted(self.visible)),
            head_hunks=self.head_hunks,
            diff_read=self.diff_read,
            review_complete=self.review_complete,
            frontend_passed=self.frontend_passed and not failed,
            preflight_verified=self.preflight_verified,
        )


class _Stage:
    def __init__(
        self,
        role: Role | None,
        development: tuple[VerificationEvidence, ...],
        frontend: bool,
        preflight: bool,
    ) -> None:
        self.role = role
        self.frontend = frontend
        self.preflight = preflight
        self.expected = frozenset(path for proof in development for path in proof.changed_paths)
        self.development = development
        self.request_id = get_request_id()
        self.lock = Lock()
        self.turn: _Turn | None = None
        self.result: VerificationEvidence | None = None
        self.closed = False

    def snapshot(self) -> VerificationEvidence | None:
        with self.lock:
            if not self.closed:
                raise ValueError("角色调用尚未结束")
            return self.result


_stage: ContextVar[_Stage | None] = ContextVar("jobpilot_stage_evidence", default=None)


def current_role() -> Role | None:
    """只读取宿主为本次调用绑定的角色，不授予工具权限。"""
    stage = _stage.get()
    return stage.role if stage is not None and not stage.closed else None


def can_verify_frontend() -> bool:
    """只认可调度器在本次请求的当前计划项中核准的前端验证。"""
    from workbench.models.codex_workspace import in_evaluation
    from workbench.models.swe_driver import fork_enabled

    stage = _stage.get()
    return (
        stage is not None
        and not stage.closed
        and stage.frontend
        and stage.role in (Role.FRONTEND_DEVELOPER, Role.TEST_ENGINEER)
        and is_current_request(stage.request_id)
        and not in_evaluation()
        and not fork_enabled()
    )


@contextmanager
def collect_evidence(
    role: Role | None = None,
    *,
    development: tuple[VerificationEvidence, ...] = (),
    frontend: bool = False,
    preflight: bool = False,
) -> Iterator[_Stage]:
    stage = _Stage(role, development, frontend, preflight)
    token = _stage.set(stage)
    try:
        yield stage
    finally:
        _stage.reset(token)
        with stage.lock:
            stage.closed = True
            stage.development = ()
            if stage.turn is not None:
                stage.result = stage.turn.snapshot()
                stage.turn = None


def take_development_evidence(
    request_id: str, role: Role | None
) -> tuple[VerificationEvidence, ...]:
    """在本角色绑定工具前只取一次。模型材料和配置不能指定自动读取的文件。"""
    stage = _stage.get()
    if stage is None or role not in (Role.TEST_ENGINEER, Role.CODE_REVIEWER):
        return ()
    with stage.lock:
        if (
            stage.closed
            or stage.turn is not None
            or stage.role is not role
            or stage.request_id != request_id
            or not is_current_request(request_id)
        ):
            return ()
        result, stage.development = stage.development, ()
        return result


def bind_evidence(request_id: str, role: Role | None, root: Path) -> _Turn | None:
    """仅由实际使用标准工具的会话绑定。非标准后端不伪造空验证记录。"""
    stage = _stage.get()
    if stage is None:
        return None
    with stage.lock:
        if (
            stage.closed
            or stage.turn is not None
            or not is_current_request(request_id)
            or stage.request_id != request_id
            or role is None
            or (stage.role is not None and stage.role is not role)
        ):
            raise ValueError("角色执行证据与请求不符")
        stage.turn = _Turn(root, role, preflight=stage.preflight)
        stage.turn.expected = stage.expected
        return stage.turn
