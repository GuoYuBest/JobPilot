"""逐条人工纠正与独立核验。只存审核，不复制原始采集或改写反馈。"""

import hashlib
import json
import unicodedata
from dataclasses import asdict, dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from workbench.monitor.backend.json_body import parse_unique_json

from .candidate_answers import validate_answer
from .candidate_records import Candidate, SourceRun
from .sample_store import ReviewSource

type State = Literal["pending", "approved", "rejected"]
type _Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type _Person = Annotated[_Text, Field(max_length=80)]


class ReviewConflictError(ValueError):
    """当前版本或审核状态不允许所请求的操作。"""


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    version: str = Field(pattern=r"^[a-f0-9]{64}$")


class Proposal(_Input):
    action: Literal["propose"]
    author: _Person
    reason: _Text
    answer: str = Field(min_length=1)


class Verification(_Input):
    action: Literal["verify"]
    reviewer: _Person
    method: _Text
    evidence: _Text
    result: Literal["passed", "failed", "unknown"]
    independent: bool
    real_task: bool

    @model_validator(mode="after")
    def check_confirmation(self) -> "Verification":
        if self.result == "passed" and not (self.independent and self.real_task):
            raise ValueError("通过前必须确认独立复核与真实非评测来源")
        return self


class Rejection(_Input):
    action: Literal["reject"]
    reviewer: _Person
    reason: _Text


type Action = Annotated[Proposal | Verification | Rejection, Field(discriminator="action")]
_ACTION = TypeAdapter(Action)


def parse_action(action: str, text: str) -> Action:
    data = parse_unique_json(text)
    if not isinstance(data, dict) or "action" in data:
        raise ValueError("需要审核对象")
    return _ACTION.validate_python(dict(data, action=action))


def source_version(runs: list[SourceRun]) -> str:
    """恢复、取消、返修或源记录变化均使旧审核失效。"""
    digest = hashlib.sha256()
    for batch in runs:
        digest.update(json.dumps(asdict(batch), sort_keys=True).encode())
    return digest.hexdigest()


def _identity(name: str) -> str:
    return unicodedata.normalize("NFKC", name).strip().casefold()


@dataclass(repr=False)
class Review:
    item: Candidate
    source: str
    version: str
    state: State = "pending"
    proposal: Proposal | None = None
    verification: Verification | None = None

    def apply(self, action: Action) -> None:
        if action.version != self.version:
            raise ReviewConflictError("审核版本已变化")
        if isinstance(action, Rejection):
            if self.state == "rejected":
                raise ReviewConflictError("已经拒绝")
            self.state = "rejected"
        elif isinstance(action, Proposal):
            if self.state == "approved":
                raise ReviewConflictError("已通过的答复须先撤销")
            validate_answer(self.item, action.answer)
            self.proposal = action
            self.verification = None
            self.state = "pending"
        else:
            if not self.proposal or self.state != "pending":
                raise ReviewConflictError("没有待核验的纠正答复")
            if _identity(action.reviewer) == _identity(self.proposal.author):
                raise ValueError("提案人与核验人须不同")
            self.verification = action
            if action.result == "passed":
                self.state = "approved"
            elif action.result == "failed":
                self.state = "rejected"
        # 每次动作含旧版本，防止重复、回放或把核验结论用于另一份提案。
        self.version = hashlib.sha256(action.model_dump_json().encode()).hexdigest()

    def summary(self) -> dict[str, object]:
        return dict(
            **({"origin": "desktop"} if self.item.metadata["source"] == "desktop" else {}),
            id=self.item.key,
            stage=self.item.candidate["stage"],
            model=self.item.candidate["model"],
            kind=self.item.candidate.get("kind"),
            signals=self.item.signals,
            state=self.state,
            version=self.version,
            proposed=self.proposal is not None,
            validation=self.verification.result if self.verification else None,
        )

    def messages(self) -> dict[str, object]:
        if self.state != "approved" or not self.proposal:
            raise ValueError("样本尚未通过")
        validate_answer(self.item, self.proposal.answer)
        return {
            **(
                {"origin": "desktop", "request_id": self.item.request_id, "id": self.item.key}
                if self.item.metadata["source"] == "desktop"
                else {}
            ),
            "messages": [
                *self.item.result["messages"][:2],
                {"role": "assistant", "content": self.proposal.answer},
            ],
        }


def load_review(item: Candidate, source: str, snapshot: ReviewSource) -> Review:
    key = hashlib.sha256(f"{source}:{item.key}".encode()).hexdigest()
    review = Review(item, source, key)
    for fingerprint, raw in snapshot.history.get(item.key, []):
        if fingerprint == source:
            review.apply(_ACTION.validate_python(parse_unique_json(raw)))
    return review
