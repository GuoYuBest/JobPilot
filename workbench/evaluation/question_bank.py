"""只读本地题库快照。浏览器不能指定路径、来源或导入操作。"""

from datetime import timedelta
from pathlib import Path
from typing import Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from workbench.tools.file_snapshot import read_snapshot

SHARE_ID = "452ccafc-18e1-4314-885b-edd735f17b9d"
DATASET_NAME = "LangChain Docs Q&A"
SOURCE_URL = f"https://smith.langchain.com/public/{SHARE_ID}/d"
MAX_BANK_BYTES = 8 * 1024 * 1024


class Question(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    id: UUID
    question: str = Field(pattern=r"\S")
    answer: str | None


class QuestionBank(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str
    source_url: str
    imported_at: AwareDatetime
    questions: list[Question]

    @model_validator(mode="after")
    def _validate_bank(self) -> Self:
        if self.name != DATASET_NAME or self.source_url != SOURCE_URL:
            raise ValueError("题库来源不符")
        if self.imported_at.utcoffset() != timedelta(0):
            raise ValueError("导入时间必须使用 UTC")
        if len({row.id for row in self.questions}) != len(self.questions):
            raise ValueError("题目编号重复")
        return self


def get_question_path(directory: Path) -> Path:
    path = directory.absolute() / "langchain-docs-qa.json"
    if path.resolve() != path:
        raise OSError("题库路径不能经过链接")
    return path


def read_question_bank(directory: Path) -> QuestionBank:
    return QuestionBank.model_validate_json(
        read_snapshot(get_question_path(directory), MAX_BANK_BYTES)
    )
