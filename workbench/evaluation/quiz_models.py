"""中文开发题库、题目快照和本机答题结果的共同契约。"""

import re
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

type Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
type Name = Annotated[str, Field(min_length=1, max_length=60)]
type Keyword = Annotated[str, Field(min_length=1, max_length=80)]


def normalized(value: str) -> str:
    """中英文混排时忽略空白、字母大小写和全半角差异。"""
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )


class Question(_Record):
    id: Identifier
    category: str = Field(min_length=1, max_length=32)
    question: str = Field(min_length=1, max_length=1000)
    answer: str = Field(min_length=1, max_length=2000)
    keywords: list[Keyword] = Field(default_factory=list, max_length=12)
    source: str = Field(default="", max_length=120)

    @field_validator("question", "answer")
    @classmethod
    def _chinese(cls, text: str) -> str:
        if not re.search(r"[\u3400-\u9fff]", text):
            raise ValueError("题目和标准答案必须包含中文")
        return text

    @field_validator("keywords")
    @classmethod
    def _groups(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        for group in values:
            if re.search(r"[;；\r\n]", group):
                raise ValueError("单组评分要点不能包含分号或换行")
            for alternative in group.split("|"):
                text = normalized(alternative)
                if not text or text in seen:
                    raise ValueError("评分要点不能空白或重复")
                seen.add(text)
        return values


class Dataset(_Record):
    id: Identifier
    name: Name
    questions: list[Question] = Field(max_length=200)

    @model_validator(mode="after")
    def _unique(self) -> Self:
        count = len(self.questions)
        if (
            len({q.id for q in self.questions}) != count
            or len({normalized(q.question) for q in self.questions}) != count
        ):
            raise ValueError("同一题库中题目编号和题面不能重复")
        return self


class Library(_Record):
    revision: int = Field(ge=1, le=2**53 - 1)
    banks: list[Dataset] = Field(max_length=20)

    @model_validator(mode="after")
    def _unique(self) -> Self:
        count = len(self.banks)
        if (
            len({b.id for b in self.banks}) != count
            or len({normalized(b.name) for b in self.banks}) != count
        ):
            raise ValueError("题库名称和编号不能重复")
        if sum(len(bank.questions) for bank in self.banks) > 500:
            raise ValueError("所有题库合计不得超过 500 题")
        return self


class Result(Question):
    actual: str = Field(min_length=1, max_length=12000)
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    passed: bool
    missing: list[Keyword] = Field(max_length=12)
    elapsed_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_score(self) -> Self:
        score, missing = score_answer(self, self.actual)
        if self.passed != (score == 1) or self.score != score or self.missing != missing:
            raise ValueError("答案得分与评分要点不一致")
        return self


class Comparison(_Record):
    """仅由本地对比程序指定，不接受网页参数。"""

    id: Identifier
    model: str = Field(min_length=1, max_length=160)


class JudgeGrade(_Record):
    """只给有要点的开放题评分。证据须能定位到原回答。"""

    id: Identifier
    score: float
    reason: str = Field(min_length=1, max_length=400)
    evidence: Annotated[
        str, StringConstraints(strip_whitespace=False, min_length=1, max_length=300, pattern=r"\S")
    ]

    @field_validator("score")
    @classmethod
    def _check_grade(cls, value: float) -> float:
        if value not in (0, 0.5, 1):
            raise ValueError("裁判分数无效")
        return value

    @field_validator("reason")
    @classmethod
    def _check_reason(cls, value: str) -> str:
        if not re.search(r"[\u3400-\u9fff]", value):
            raise ValueError("裁判理由须包含中文")
        return value


class JudgeReport(_Record):
    model: str = Field(min_length=1, max_length=160)
    version: int = Field(ge=1, le=2**53 - 1)
    started: str = Field(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|\+00:00)$"
    )
    elapsed_ms: int = Field(ge=0, le=2**53 - 1)
    results: list[JudgeGrade] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _check_report(self) -> Self:
        if datetime.fromisoformat(self.started).utcoffset() != timedelta(0):
            raise ValueError("裁判时间必须为 UTC")
        if len({row.id for row in self.results}) != len(self.results):
            raise ValueError("裁判题号重复")
        return self


class Run(_Record):
    id: Identifier
    comparison_id: Identifier | None = None
    bank_id: Identifier
    bank_name: Name
    revision: int = Field(ge=1)
    started: str
    model: str = Field(min_length=1, max_length=160)
    sdk_version: str = Field(min_length=1, max_length=40)
    prompt_version: int = Field(default=1, ge=1)
    elapsed_ms: int = Field(ge=0)
    results: list[Result] = Field(min_length=1, max_length=200)
    judge: JudgeReport | None = None

    @model_validator(mode="after")
    def _check_run(self) -> Self:
        if datetime.fromisoformat(self.started).utcoffset() != timedelta(0):
            raise ValueError("时间必须为 UTC")
        if len({row.id for row in self.results}) != len(self.results):
            raise ValueError("评测题目重复")
        if self.judge is not None:
            answers = {item.id: item.actual for item in self.results if item.keywords}
            if {row.id for row in self.judge.results} != answers.keys():
                raise ValueError("裁判结果必须覆盖且仅覆盖本次全部开放题")
            if any(row.evidence not in answers[row.id] for row in self.judge.results):
                raise ValueError("裁判证据与原回答不一致")
        return self


def score_answer(item: Question, actual: str) -> tuple[float, list[str]]:
    """按分组计算要点覆盖率。未设要点时要求与规范化后的标准答案相同。"""
    text = normalized(actual)
    if not item.keywords:
        return float(text == normalized(item.answer)), []
    missing = [
        group
        for group in item.keywords
        if not any(normalized(term) in text for term in group.split("|"))
    ]
    return (len(item.keywords) - len(missing)) / len(item.keywords), missing


def _load_banks(filename: str) -> list[Dataset]:
    return Library.model_validate_json(Path(__file__).with_name(filename).read_bytes()).banks


def task_datasets() -> list[Dataset]:
    """按试用优先级加载中文任务集。"""
    return _load_banks("p0-questions.json") + _load_banks("p1-questions.json")


def initial_library() -> Library:
    """仅在首次创建时初始化。保留开发复盘题作为单独的知识问答库。"""
    return Library(revision=1, banks=task_datasets() + _load_banks("development-questions.json"))
