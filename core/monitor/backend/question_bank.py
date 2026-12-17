"""只读本地题库快照。浏览器不能指定路径、来源或导入操作。"""

import os
import stat
from datetime import timedelta
from pathlib import Path
from typing import Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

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
    path = get_question_path(directory)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BANK_BYTES:
        raise OSError("题库文件不可用")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise OSError("题库文件已更换")
        raw = stream.read(info.st_size + 1)
        if len(raw) != info.st_size:
            raise OSError("读取期间题库文件已更改")
    return QuestionBank.model_validate_json(raw)
