"""开发错误案例的本机复盘与按需转换。产物受当前来源和审核版本约束。"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import AfterValidator, Field, RootModel, StringConstraints, model_validator

from backend.config import get_development_settings
from workbench.monitor.backend.json_body import parse_unique_json

from .candidate_review import Review, ReviewConflictError, _identity, source_version
from .candidate_sources import _row
from .candidates import CandidateId, CandidateNotFoundError, InvalidReviewError, _reviews
from .case_events import Incident, Row, collect_events, draft_failure, repair_assessment
from .desktop_source import DesktopError, _Hash, _Input, check_text
from .sample_store import ReviewSource, SampleStore, open_samples

type _Line = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=500), AfterValidator(check_text)
]
type _Required = Annotated[_Line, Field(min_length=1)]
type _Person = Annotated[_Required, Field(max_length=80)]
type _Id = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class CaseDetail(_Input):
    id: _Id


class Draft(_Input):
    author: _Person
    symptom: _Required
    cause: _Line
    fix: _Line
    evidence: _Line
    limits: _Line
    rag: bool
    sample_id: CandidateId | None
    real_task: bool

    @model_validator(mode="after")
    def check_evidence(self) -> "Draft":
        if (self.rag or self.sample_id) and not all(
            (self.cause, self.fix, self.evidence, self.limits, self.real_task)
        ):
            raise ValueError("转换需要已核实的日常任务和完整依据")
        return self


class _Save(CaseDetail):
    version: _Hash
    action: Literal["save"]
    draft: Draft


class _Dismiss(CaseDetail):
    version: _Hash
    action: Literal["dismiss"]
    reviewer: _Person
    verification: _Required


class _Approve(CaseDetail):
    version: _Hash
    action: Literal["approve"]
    reviewer: _Person
    verification: _Required
    independent: bool
    real_task: bool


type Action = Annotated[_Save | _Approve | _Dismiss, Field(discriminator="action")]


class CaseAction(RootModel[Action]):
    pass


class _Decision(_Input):
    basis: _Hash
    nonce: _Id
    draft: Draft | None
    decision: _Approve | _Dismiss | None

    @model_validator(mode="after")
    def check_decision(self) -> "_Decision":
        if isinstance(self.decision, _Approve):
            a = self.decision
            if (
                not self.draft
                or not (self.draft.rag or self.draft.sample_id)
                or not a.independent
                or not a.real_task
                or _identity(a.reviewer) == _identity(self.draft.author)
            ):
                raise ValueError("需独立复核")
        return self


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _eligible(review: Review) -> bool:
    return bool(
        review.state == "approved"
        and review.proposal
        and review.proposal.answer != review.item.original
    )


@dataclass
class _Case:
    snapshot: ReviewSource
    reviews: dict[str, Review]
    events: list[Incident]
    basis: str
    saved: _Decision | None

    @property
    def version(self) -> str:
        return _digest((self.basis, self.snapshot.case_review))

    @property
    def status(self) -> str:
        if not self.saved:
            return "pending"
        if self.saved.decision:
            return "ready" if isinstance(self.saved.decision, _Approve) else "dismissed"
        draft = self.saved.draft
        return "review" if draft and (draft.rag or draft.sample_id) else "observing"

    def check_link(self, saved: _Decision) -> None:
        if saved.decision and saved.decision.id != self.snapshot.runs[0].run:
            raise ValueError("核验与案例不符")
        if saved.draft and (key := saved.draft.sample_id):
            if key not in self.reviews or not _eligible(self.reviews[key]):
                raise ValueError("需要本请求已核验的纠正答复")
            self.reviews[key].messages()

    def apply(self, store: SampleStore, days: int, action: Action) -> None:
        if (
            action.version != self.version
            or (isinstance(action, _Approve) and self.status != "review")
            or (isinstance(action, _Dismiss) and self.status == "dismissed")
        ):
            raise ReviewConflictError
        draft = self.saved.draft if self.saved else None
        try:
            saved = _Decision(
                basis=self.basis,
                nonce=uuid4().hex,
                draft=action.draft if isinstance(action, _Save) else draft,
                decision=None if isinstance(action, _Save) else action,
            )
            self.check_link(saved)
        except ValueError as exc:
            raise InvalidReviewError from exc
        raw = saved.model_dump_json()
        try:
            store.save_case(self.snapshot, days, archive=self.snapshot.archive, review=raw)
        except ValueError as exc:
            raise ReviewConflictError from exc
        self.snapshot = replace(self.snapshot, case_review=raw)
        self.saved = saved
        self.events = [e for e in self.events if e.event != "case.stale"]

    def render(self, *, detail: bool) -> Row:
        first = self.snapshot.runs[0]
        meta = _row(first.metadata)
        draft = self.saved.draft if self.saved else None
        decision = self.saved.decision if self.saved else None
        primary = next((e for e in self.events if e.event == "codex.timeout"), self.events[0])
        active = self.status != "dismissed"
        row: Row = dict(
            id=first.run,
            version=self.version,
            request_id=meta["request_id"],
            origin="desktop" if meta["source"].startswith("desktop") else "workbench",
            time=datetime.fromtimestamp(self.snapshot.started_at, UTC).isoformat(),
            title="桌面开发错误报告" if primary.event == "desktop.reported" else primary.message,
            stage=primary.stage or "unknown",
            status=self.status,
            rag=bool(active and draft and draft.rag),
            gemma=bool(active and draft and draft.sample_id),
            event_count=len(self.events),
        )
        if not detail:
            return row
        document = training = None
        if draft and self.status == "ready" and decision:
            if draft.rag:
                document = "\n".join(
                    (
                        f"现象　{draft.symptom}",
                        f"原因　{draft.cause}",
                        f"处理　{draft.fix}",
                        f"验证证据　{draft.evidence}",
                        f"适用边界　{draft.limits}",
                        f"独立核验　{decision.verification}",
                        f"来源　{meta['request_id']} / {first.run}",
                        f"代码版本　{meta.get('revision') or '版本未知'}",
                        f"案例版本　{self.version}",
                    )
                )
            if draft.sample_id:
                training = json.dumps(self.reviews[draft.sample_id].messages(), ensure_ascii=False)
        outcome = _row(self.snapshot.runs[-1].outcome or "")
        auto_draft = draft_failure(self.events, outcome)
        if active and row["origin"] == "workbench" and auto_draft is not None:
            assessment = repair_assessment(outcome)
            if assessment is not None:
                row["repair_assessment"] = assessment
        return dict(
            **row,
            revision=meta.get("revision"),
            build=meta.get("build"),
            outcome=outcome["status"],
            events=[asdict(e) for e in self.events],
            samples=[
                dict(
                    id=r.item.key,
                    stage=r.item.candidate["stage"],
                    model=r.item.candidate["model"],
                    state=r.state,
                    eligible=_eligible(r),
                )
                for r in self.reviews.values()
            ],
            draft=draft.model_dump() if draft else None,
            auto_draft=auto_draft,
            reviewer=decision.reviewer if decision else None,
            verification=decision.verification if decision else None,
            rag_document=document,
            training_json=training,
        )


def _load_case(store: SampleStore, snapshot: ReviewSource, days: int) -> _Case | None:
    meta = _row(snapshot.runs[0].metadata)
    if meta["version"] == 1:
        return None
    for key, pattern in (("revision", "(?:[a-f0-9]{40}|[a-f0-9]{64})"), ("build", "[a-f0-9]{16}")):
        if meta.get(key) is not None and not re.fullmatch(pattern, meta[key]):
            raise ValueError("来源版本无效")
    reviews = {review.item.key: review for review in _reviews(snapshot)}
    snapshot, events = collect_events(store, snapshot, list(reviews.values()), days)
    if not events:
        return None
    basis = _digest(
        (
            source_version(snapshot.runs),
            [r.version for r in reviews.values()],
            [asdict(e) for e in events],
        )
    )
    case = _Case(snapshot, reviews, events, basis, None)
    if snapshot.case_review:
        saved = _Decision.model_validate(parse_unique_json(snapshot.case_review))
        if saved.basis == basis:
            case.check_link(saved)
            case.saved = saved
        else:
            events.append(Incident("case.stale", "来源或样本审核已变化，原转换失效，需重新分析"))
    return case


def desktop_categories(meta: Row, outcome: Row) -> set[str]:
    """只采用已核实的桌面报告类别，不解析错误说明。"""
    data = meta if meta["source"] == "desktop_report" else outcome
    return {
        category
        for error in data.get("errors", [])
        if (category := DesktopError.model_validate(error).category)
    }


def list_cases(*, include_events: bool = False) -> Row:
    days = get_development_settings().capture.retention_days
    items = []
    invalid = 0
    with open_samples() as store:
        for snapshot in store.review_sources(days):
            try:
                if case := _load_case(store, snapshot, days):
                    row = case.render(detail=False)
                    if include_events:
                        row["events"] = [asdict(event) for event in case.events]
                        if row["origin"] == "desktop":
                            row["categories"] = sorted(
                                {
                                    key
                                    for run in snapshot.runs
                                    for key in desktop_categories(
                                        _row(run.metadata), _row(run.outcome or "{}")
                                    )
                                }
                            )
                    items.append(row)
            except ReviewConflictError:
                raise
            except (ValueError, TypeError, LookupError, RecursionError, OverflowError):
                invalid += 1
    items.sort(key=lambda row: row["time"], reverse=True)
    return {"items": items, "invalid": invalid}


def process_case(body: CaseDetail | CaseAction) -> Row:
    days = get_development_settings().capture.retention_days
    command = body.root if isinstance(body, CaseAction) else body
    with open_samples() as store:
        for snapshot in store.review_sources(days, command.id):
            if snapshot.runs[0].run != command.id:
                break
            case = _load_case(store, snapshot, days)
            if case:
                if isinstance(body, CaseAction):
                    case.apply(store, days, body.root)
                return case.render(detail=True)
    raise CandidateNotFoundError
