"""核对桌面主线程声明和本地修复提交。仅生成一条指南的候选补丁。"""

import json
import os
import re
import subprocess
import sys
import unicodedata
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from workbench.capture.desktop import _context
from workbench.capture.desktop_source import DesktopTask
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.file_snapshot import read_snapshot

from . import sources

_GUIDE = "workbench/knowledge/lessons.md"
_MANIFEST = "workbench/knowledge/sources.py"
_HEADER = "# 开发经验"
_ANCHOR = "_REVIEWED = {"
_LIMIT = 256 * 1024
_RESTRICTED = re.compile(
    r"(?i)(?:^|[/._-])(?:eval|quiz|blind|swe|gp|jp|trial|hidden|fixtures?|demo|private|credentials?|"
    r"secrets?|auth|passwords?|cookies?|tokens?|dist|build|node_modules)(?:[/._-]|$)"
)
_UNCONFIRMED = re.compile(
    r"未知|存疑|不确定|尚待|待定|(?:未|待)(?:确认|核实|验证|解决|修复|通过|完成|执行|运行|审查|复核|测试)|"
    r"仍有缺陷|仍未|尚未|无效修复|(?:没有|未能|未获|不)(?:通过|解决|修复|合格)|"
    r"(?:修复|修补|处理|修改|验证|修正)(?:失败|无效|未生效)|"
    r"(?:仍然?|依然|依旧|还是|继续|仍旧)(?:存在|出错|报错|复现|失败|发生|有问题)|"
    r"\b(?:remains? (?:broken|open)|still (?:exists?|fails?|broken)|persists?)\b|"
    r"\bnot\s+(?:run|pass|passed|verified|fixed|resolved)\b|"
    r"\b(?:unknown|unconfirmed|unverified|unresolved|pending|fail(?:ed)?|skipped|blocked)\b",
    re.I,
)
type _Line = Annotated[str, Field(min_length=4, max_length=320)]


class _Lesson(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    title: _Line = Field(max_length=44)
    cause: _Line
    fix: _Line
    limits: _Line
    source: str
    test: str
    commit: str = Field(pattern="^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    verification: int = Field(ge=1, le=999999)
    review: str = Field(pattern=r"^L[1-9][0-9]{0,5}-L[1-9][0-9]{0,5}$")
    real_task: bool
    resolved: bool
    tests_passed: bool
    review_passed: bool

    @field_validator("title", "cause", "fix", "limits")
    @classmethod
    def check_line(cls, value: str) -> str:
        text = unicodedata.normalize("NFKC", value)
        if (
            sources.checked(value) != value
            or not re.fullmatch(r"[\w][\w .,，。:：、()（）!?！？%+/-]*", text)
            or re.search(r"(?:^| )[/\\]|\.\./|---|___|\bwww\.|^\d+[.)] ", text, re.I)
        ):
            raise ValueError("须提供脱敏的单行纯文本")
        return value

    def entry(self) -> sources.Entry:
        if not (self.real_task and self.resolved and self.tests_passed and self.review_passed):
            raise ValueError("缺少独立验证或复核声明")
        if _UNCONFIRMED.search(self.fix) or _UNCONFIRMED.search(_key(self.fix)):
            raise ValueError("未确认修复")
        DesktopTask(task=self.title, files=[self.source], real_task=self.real_task)
        if (
            not re.fullmatch(r"workbench/(?:[\w-]+/)+[\w-]+\.(?:py|tsx?)", self.source, re.ASCII)
            or not re.fullmatch(
                r"(?:(?:workbench/)?tests/(?:\w+/)*test_\w+\.py|"
                r"workbench/monitor/frontend/src/(?:[\w-]+/)*[\w-]+\.test\.tsx?)",
                self.test,
                re.ASCII,
            )
            or any(_RESTRICTED.search(sources.checked(path)) for path in (self.source, self.test))
        ):
            raise ValueError("不支持的生产或回归路径")
        return sources._entry(
            "guide",
            self.title,
            self.commit,
            self.title,
            f"原因是{self.cause.rstrip('。')}。处理方法是{self.fix.rstrip('。')}。",
            self.source,
            self.commit,
            f"{self.test} 所在独立测试共 {self.verification} 项通过。"
            f"只读审查已核对该提交的源码 {self.review}。",
            self.limits,
        )


def _git(*args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    return subprocess.run(
        [
            "git",
            "--no-pager",
            "--no-replace-objects",
            "--no-lazy-fetch",
            "--literal-pathspecs",
            "--git-dir=.git",
            "--work-tree=.",
            *args,
        ],
        cwd=sources.ROOT,
        env=dict(env, GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0"),
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=10,
        check=True,
    ).stdout


def _check_head(commit: str) -> None:
    if _git("rev-parse", "--verify", "HEAD^{commit}").strip() != commit.encode("ascii"):
        raise ValueError("提交不是当前版本")


def _read_committed(commit: str, name: str) -> str:
    raw = read_snapshot(sources.ROOT / name, _LIMIT).replace(b"\r\n", b"\n")
    if raw != _git("cat-file", "blob", f"{commit}:{name}").replace(b"\r\n", b"\n"):
        raise ValueError("文件已偏离提交")
    return raw.decode("utf8")


def _check_changes(lesson: _Lesson) -> None:
    _check_head(lesson.commit)
    paths = {lesson.source, lesson.test}
    changes = (
        _git(
            "diff-tree",
            "-r",
            "-z",
            "--no-commit-id",
            "--no-renames",
            "--no-abbrev",
            "--no-ext-diff",
            "--no-textconv",
            "--raw",
            lesson.commit,
            "--",
            *sorted(paths),
        )
        .decode("ascii")
        .split("\0")
    )
    if len(changes) != 5 or changes[-1] or set(changes[1::2]) != paths:
        raise ValueError("修复与回归须在同一次提交中变更")
    for row, name in zip(changes[:-1:2], changes[1::2], strict=True):
        before, after, old, new, status = row.split()
        if (
            before not in {":000000", ":100644", ":100755"}
            or after not in {"100644", "100755"}
            or status not in {"A", "M"}
            or old == new
        ):
            raise ValueError("无法确认普通文件内容变化")
        content = _read_committed(lesson.commit, name)
        if not content.strip():
            raise ValueError("文件内容为空")
        if name == lesson.source:
            start, end = (int(part[1:]) for part in lesson.review.split("-"))
            if not start <= end <= len(content.splitlines()):
                raise ValueError("审查范围不属于该版本")


def _key(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def propose(data: object) -> str:
    """只输出供主线程复核的补丁。通过记录为提交者声明，不能从 Git 推断。"""
    _context(report=True)
    lesson = _Lesson.model_validate(data)
    item = lesson.entry()
    _check_changes(lesson)
    guide = _read_committed(lesson.commit, _GUIDE)
    manifest = _read_committed(lesson.commit, _MANIFEST)
    entries, skipped = sources._guides()
    if (
        skipped
        or len(entries) != len(sources._REVIEWED)
        or not guide.startswith(_HEADER + "\n\n")
        or guide.splitlines().count(_HEADER) != 1
        or manifest.splitlines().count(_ANCHOR) != 1
        or any(
            _key(entry.title) == _key(item.title) or _key(entry.text) == _key(item.text)
            for entry in entries
        )
    ):
        raise ValueError("指南重复或现行目录未核实")
    section = f"## {item.title}\n" + "\n".join(
        [item.text, item.source, item.revision, item.evidence, item.limits]
    )
    if len((guide + "\n" + section + "\n").replace("\n", "\r\n").encode()) > _LIMIT:
        raise ValueError("指南超过大小限制")
    body = "\n".join("+" + line for line in section.splitlines())
    title = json.dumps(item.title, ensure_ascii=False)
    _check_head(lesson.commit)
    return (
        f"*** Begin Patch\n*** Update File: {_GUIDE}\n@@\n {_HEADER}\n+\n{body}\n"
        f"*** Update File: {_MANIFEST}\n@@\n {_ANCHOR}\n"
        f'+    {title}: (\n+        "{item.version}"\n+    ),\n*** End Patch'
    )


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise ValueError("输入过长")
        patch = propose(parse_unique_json(raw.decode("utf-8-sig")))
    except Exception:
        print(json.dumps({"status": "rejected"}))
        return 1
    print(json.dumps({"status": "proposed", "patch": patch}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
