"""原桌面宿主核对本次检索与实际采用。仅提供建议，不检索、不反馈、不执行。"""

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from workbench.agents.pilot_investigation import PilotRunId, _Line
from workbench.agents.pilot_tester import PilotCheckId
from workbench.capture.desktop import _context
from workbench.capture.session import alias
from workbench.knowledge import sources, usage
from workbench.knowledge.search import Hit
from workbench.monitor.backend.json_body import parse_unique_json

from .pilot_submissions import has_recorded_submission, validate_submission_id
from .task_store import read_store_snapshot


class _Evidence(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        revalidate_instances="always",
        hide_input_in_errors=True,
    )


class AdvisoryMatch(_Evidence):
    """由宿主核实原任务取得的回执、两个协议及排除条件，检索分数不能决定适用性。"""

    task_id: PilotRunId
    receipt: PilotRunId
    entry_id: PilotRunId
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_protocol: _Line
    task_protocol: _Line
    evidence: _Line
    counterexample: _Line
    applicability: Literal["applicable", "excluded", "unsafe", "unknown"]


class CheckChange(_Evidence):
    """宿主独立核实的检查差异，不能由投票反推。"""

    match: AdvisoryMatch
    check_id: PilotCheckId
    before: _Line
    after: _Line
    evidence: _Line


@dataclass(frozen=True, slots=True)
class AdvisoryResult:
    status: Literal[
        "offered",
        "duplicate",
        "miss",
        "unavailable",
        "unverified",
        "unsafe",
        "excluded",
        "inactive",
        "updated",
        "unused",
        "adopted",
    ]
    match: AdvisoryMatch | None = None
    entry: sources.Entry | None = None
    change: CheckChange | None = None
    feedback: str | None = None


def _receipt(task_id: str, receipt: str) -> tuple[dict[str, str], str | None, str | None]:
    thread, _ = _context(report=True)
    with read_store_snapshot() as db:
        if db is None or not has_recorded_submission(db, task_id, thread):
            raise ValueError("任务归属未核实")
    # observations 不返回回执号。只读已存在的原表，不调用会建库及清理过期行的 _store。
    path = usage._path(create=False)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        row = conn.execute(
            "SELECT versions,provided,selected,vote FROM usage WHERE id=? AND owner=?",
            (receipt, alias("desktop-knowledge/" + thread)),
        ).fetchone()
    if not row:
        raise ValueError("缺少原检索回执")
    versions = parse_unique_json(row[0])
    if not isinstance(versions, dict) or row[1] != int(bool(versions)):
        raise ValueError("命中与提供记录不符")
    return versions, row[2], row[3]


def _current(match: AdvisoryMatch, original: sources.Entry) -> AdvisoryResult:
    """每次核对都重读有效目录。版本相同还须内容相符，不能沿用已显示的旧文本。"""
    try:
        # 来源同样是不可信材料，含长标识且未经筛查的来源不直接展示。
        sources.checked(original.source)
        if not re.fullmatch(r"[a-f0-9]{7,64}", original.revision):
            return AdvisoryResult("unsafe")
        for text in (
            original.title,
            original.text,
            original.evidence,
            original.limits,
            match.source_protocol,
            match.task_protocol,
            match.evidence,
            match.counterexample,
        ):
            sources.checked(text, limit=1100)
    except ValueError:
        return AdvisoryResult("unsafe")
    try:
        active = [e for e in sources.catalog()[0] if e.id == match.entry_id]
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return AdvisoryResult("unavailable")
    if not active:
        return AdvisoryResult("inactive")
    if len(active) != 1:
        return AdvisoryResult("unverified")
    entry = active[0]
    if entry.version != match.version:
        return AdvisoryResult("updated")
    if entry != original:
        return AdvisoryResult("unverified")
    if match.applicability == "unsafe":
        return AdvisoryResult("unsafe")
    if match.applicability == "unknown":
        return AdvisoryResult("unverified")
    if match.applicability == "excluded" or match.task_protocol != match.source_protocol:
        return AdvisoryResult("excluded")
    return AdvisoryResult("offered", match, entry)


class AdvisoryReview:
    """原宿主为一个任务保留一个实例串行核对，跨调用去重。原回执不记录任务号。"""

    def __init__(self, task_id: str) -> None:
        validate_submission_id(task_id)
        self._task_id = task_id
        self._offered: dict[tuple[str, str], AdvisoryResult] = {}
        self._adopted: dict[str, CheckChange] = {}

    def review(
        self, response: dict[str, object] | None, match: AdvisoryMatch | None = None
    ) -> AdvisoryResult:
        """使用原 execute 检索响应。检索失败传 None，绝不二次查询。"""
        if response is None:
            return AdvisoryResult("unavailable")
        receipt, items = response.get("receipt"), response.get("items")
        if not isinstance(receipt, str) or not isinstance(items, list):
            return AdvisoryResult("unverified")
        try:
            versions, _, vote = _receipt(self._task_id, receipt)
            hits = [Hit.model_validate(item, strict=True) for item in items]
            if len(versions) != len(hits) or versions != {h.id: h.version for h in hits}:
                return AdvisoryResult("unverified")
            if not hits:
                return AdvisoryResult("miss")
            match = AdvisoryMatch.model_validate(match)
        except (ValueError, KeyError):
            return AdvisoryResult("unverified")
        except (OSError, sqlite3.Error, RuntimeError):
            return AdvisoryResult("unavailable")
        if (
            match.task_id != self._task_id
            or match.receipt != receipt
            or versions.get(match.entry_id) != match.version
        ):
            return AdvisoryResult("unverified")
        hit = next(h for h in hits if h.id == match.entry_id)
        original = sources.Entry.model_validate(
            hit.model_dump(include=set(sources.Entry.model_fields))
        )
        result = _current(match, original)
        if result.status != "offered":
            return result
        key = (match.entry_id, match.version)
        if key in self._offered or vote is not None:
            return AdvisoryResult("duplicate")
        self._offered[key] = result
        return result

    def verify_use(self, match: AdvisoryMatch, change: CheckChange | None = None) -> AdvisoryResult:
        """重新核对原提示、实际检查差异和效果反馈。每份回执至多计一次采用。"""
        try:
            match = AdvisoryMatch.model_validate(match)
            prior = self._offered.get((match.entry_id, match.version))
            if prior is None or prior.match != match or prior.entry is None:
                return AdvisoryResult("unverified")
            versions, selected, vote = _receipt(self._task_id, match.receipt)
            if versions.get(match.entry_id) != match.version:
                return AdvisoryResult("unverified")
            active = _current(match, prior.entry)
            if active.status != "offered":
                return active
            if (
                vote == "unused"
                and selected is None
                and change is None
                and match.receipt not in self._adopted
            ):
                return AdvisoryResult("unused", match, feedback=vote)
            if (
                vote is not None
                and (vote not in ("helpful", "unhelpful") or selected != match.version)
                or vote is None
                and selected is not None
            ):
                return AdvisoryResult("unverified")
            if change is None:
                return AdvisoryResult("unverified", match, feedback=vote)
            change = CheckChange.model_validate(change)
            for text in (change.before, change.after, change.evidence):
                sources.checked(text)
        except (ValueError, KeyError):
            return AdvisoryResult("unverified")
        except (OSError, sqlite3.Error, RuntimeError):
            return AdvisoryResult("unavailable")
        if change.match != match or change.before == change.after:
            return AdvisoryResult("unverified")
        if previous := self._adopted.get(match.receipt):
            return AdvisoryResult(
                "duplicate" if previous == change else "unverified", feedback=vote
            )
        self._adopted[match.receipt] = change
        return AdvisoryResult("adopted", match, change=change, feedback=vote)
