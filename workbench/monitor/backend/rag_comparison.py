"""按实际发送的提示与成对请求复算桌面 B 定位结果。只交付受限汇总。"""

import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from statistics import fmean
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from workbench.logger.event_labels import is_model_label
from workbench.tools.file_snapshot import read_snapshot

from .gemma_reports import _MAX_ENTRIES, _MAX_REPORTS, _REPORT_BYTES
from .json_body import parse_unique_json

COMPARISON_PATH = "/api/rag/comparison"
_ROUND = re.compile(r"gemma-rag-([0-9]{8}-[0-9]{6})")
_SCOPE = "isolated desktop B, temporary simulated approvals, live localhost inference, no training"
type _Kind = Literal["primary", "rewrite", "reverse"]
# 桌面 B 历史协议有八张候选卡，每次最多选择三个编号。
type _Picks = Annotated[list[Annotated[int, Field(ge=1, le=8)]], Field(max_length=3)]
type _Count = Annotated[int, Field(ge=0, le=2**32 - 1)]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, hide_input_in_errors=True)


class _Step(_Record):
    test: str
    ref: str | None
    model: str
    http: int
    matched_capture: bool
    picks: _Picks
    elapsed_ms: _Count
    tokens: _Count | None
    pair_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class _Checks(_Record):
    removed: bool
    excludes_same_request: bool
    unrelated_excluded: bool
    distant_paraphrase_excluded: bool
    no_enhancement_negatives: list[bool] | None = None


class _Case(_Record):
    source: str = Field(pattern=r"^[0-9a-f]{10}$")
    target: _Picks
    ref: Literal["R1", "R3"]
    steps: list[_Step]
    reverse_target: _Picks | None = None
    reverse: list[_Step] | None = None
    checks: _Checks
    temp_removed: bool


class _Archive(_Record):
    version: str = Field(pattern=r"^[0-9a-f]{7,40}(\+working-tree)?$")
    local_model: str
    model_digest_prefix: str = Field(pattern=r"^[0-9a-f]{12}$")
    scope: str
    cases: dict[Annotated[str, Field(pattern=r"^[0-9a-f]{8}$")], _Case] = Field(
        min_length=1, max_length=128
    )


class _Score(BaseModel):
    cases: int
    hits: int
    required: int
    selected: int
    exact: int
    delivered: int
    mean_ms: float
    known_tokens: int
    unknown_usage: int


class _Group(BaseModel):
    kind: _Kind
    cohort: str
    families: int
    baseline: _Score
    assisted: _Score


class _Run(BaseModel):
    id: str
    version: str
    model: str
    digest: str
    groups: list[_Group]


class RagComparison(BaseModel):
    runs: list[_Run] = Field(default_factory=list)
    skipped: int = 0
    limited: bool = False


class _Pair(NamedTuple):
    source: str
    target: set[int]
    before: _Step
    after: _Step


def _score(pairs: list[_Pair], *, assisted: bool) -> _Score:
    steps = [row.after if assisted else row.before for row in pairs]
    hits = exact = 0
    for pair, step in zip(pairs, steps, strict=True):
        picks = set(step.picks)
        hits += len(pair.target & picks)
        exact += pair.target == picks
    return _Score(
        cases=len(pairs),
        hits=hits,
        required=sum(len(row.target) for row in pairs),
        selected=sum(len(step.picks) for step in steps),
        exact=exact,
        delivered=sum(step.ref is not None for step in steps),
        mean_ms=fmean(step.elapsed_ms for step in steps),
        known_tokens=sum(step.tokens or 0 for step in steps),
        unknown_usage=sum(step.tokens is None for step in steps),
    )


def _group(archive: _Archive, kind: _Kind, pairs: list[_Pair]) -> _Group:
    # 排除耗时等运行噪声。不同的目标集、模型、请求或基线选择不能共用一列基准。
    conditions = sorted(
        (
            row.source,
            row.before.pair_hash,
            sorted(row.target),
            sorted(row.before.picks),
            row.after.ref,
        )
        for row in pairs
    )
    key = json.dumps([archive.local_model, archive.model_digest_prefix, kind, conditions])
    return _Group(
        kind=kind,
        cohort=hashlib.sha256(key.encode()).hexdigest(),
        families=len(archive.cases),
        baseline=_score(pairs, assisted=False),
        assisted=_score(pairs, assisted=True),
    )


def _collect(archive: _Archive, *, legacy: bool) -> list[_Group]:
    groups: dict[_Kind, list[_Pair]] = {"primary": [], "rewrite": [], "reverse": []}
    seen: set[str] = set()
    count = 2 if legacy else 3
    for key, case in archive.cases.items():
        if (
            len(case.steps) != 2 * count + 1
            or not case.temp_removed
            or not case.target
            or len(set(case.target)) != len(case.target)
            or not case.checks.removed
            or not case.checks.excludes_same_request
            or not case.checks.unrelated_excluded
            or not case.checks.distant_paraphrase_excluded
        ):
            raise ValueError
        tags: dict[str, str | None] = {f"pending-{i}": None for i in range(1, count + 1)}
        tags.update({f"approved-{i}": case.ref for i in range(1, count + 1)})
        tags["revoked-1"] = None
        if legacy:
            if (
                case.reverse is not None
                or case.reverse_target is not None
                or case.checks.no_enhancement_negatives is not None
            ):
                raise ValueError
        else:
            if (
                not case.reverse
                or len(case.reverse) != 2
                or case.checks.no_enhancement_negatives != [True] * 6
                or sorted(case.reverse_target or []) != sorted(9 - i for i in case.target)
            ):
                raise ValueError
            tags.update({"reverse-base": None, "reverse-cue": case.ref})
        steps = dict(zip(tags, [*case.steps, *(case.reverse or [])], strict=True))
        for tag, step in steps.items():
            if (
                step.test != key + "-" + tag
                or tags[tag] != step.ref
                or step.http != 200
                or not step.matched_capture
                or step.model != archive.local_model
                or len(set(step.picks)) != len(step.picks)
            ):
                raise ValueError
        if steps["revoked-1"].pair_hash != steps["pending-1"].pair_hash:
            raise ValueError
        for i in range(1, count + 1):
            kind: _Kind = "primary" if i <= 2 else "rewrite"
            groups[kind].append(
                _Pair(
                    key + case.source,
                    set(case.target),
                    steps[f"pending-{i}"],
                    steps[f"approved-{i}"],
                )
            )
        if case.reverse_target:
            groups["reverse"].append(
                _Pair(
                    key + case.source,
                    set(case.reverse_target),
                    steps["reverse-base"],
                    steps["reverse-cue"],
                )
            )
    for pairs in groups.values():
        for row in pairs:
            digest = row.before.pair_hash
            if digest in seen or digest != row.after.pair_hash:
                raise ValueError
            seen.add(digest)
    return [_group(archive, kind, pairs) for kind, pairs in groups.items() if pairs]


def _read_run(folder: Path) -> _Run:
    datetime.strptime(folder.name.removeprefix("gemma-rag-"), "%Y%m%d-%H%M%S")
    if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
        raise OSError
    path = folder / "delivery.json"
    try:
        path.lstat()
        legacy = False
    except FileNotFoundError:
        path = folder / "observations.json"
        legacy = True
    modified = path.lstat().st_mtime_ns
    raw = read_snapshot(path, _REPORT_BYTES)
    archive = _Archive.model_validate(parse_unique_json(raw.decode("utf-8-sig")))
    base = archive.local_model
    if ":" in base:
        base = re.sub(r"-qlora-v[0-9]{1,3}\Z", "", base)
    if (
        archive.scope != _SCOPE
        or not is_model_label("gemma.requested", base, "requested")
        or (legacy and "+" in archive.version)
        or path.lstat().st_mtime_ns != modified
    ):
        raise ValueError
    return _Run(
        id=folder.name,
        version=archive.version,
        model=archive.local_model,
        digest=archive.model_digest_prefix,
        groups=_collect(archive, legacy=legacy),
    )


def read_rag_comparison(directory: Path) -> RagComparison:
    """仅枚举固定归档目录，缺目录视为空，其他读取故障交由接口区分。"""
    result = RagComparison()
    if directory.resolve() != directory.absolute():
        raise OSError
    try:
        listing = os.scandir(directory)
    except FileNotFoundError:
        return result
    folders = []
    with listing:
        for index, entry in enumerate(listing):
            if index >= _MAX_ENTRIES:
                result.limited = True
                break
            if _ROUND.fullmatch(entry.name):
                folders.append(directory / entry.name)
    result.limited |= len(folders) > _MAX_REPORTS
    for folder in sorted(folders, reverse=True)[:_MAX_REPORTS]:
        try:
            result.runs.append(_read_run(folder))
        except (ValueError, OSError, RuntimeError, OverflowError):
            result.skipped += 1
    return result
