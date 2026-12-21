"""从项目内固定题库提取真实 Python 定义，标准答案只由评分端使用。"""

import os
import re
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.retrieval.code_index import Symbol as Symbol
from workbench.retrieval.code_index import parse_symbols
from workbench.retrieval.project_ranking import _bm25, _words
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.tool_scope import ToolError, require_repository

_ROOT = Path(__file__).resolve().parents[2]
BANKS = ("monitor", "workflow", "backend")
_BACKEND_COMMIT = "5c461c7a2f3ec4bc795d7a5297549d14d0bdfd8f"
# 题库内容不能扩大历史读取范围。
_BACKEND_PATHS = frozenset(
    {
        "backend/database/qdrant_store.py",
        "backend/embedding/bge_embeddings.py",
        "backend/job_parser/job_parser.py",
        "backend/job_parser/job_sections.py",
        "backend/jobs/job_availability.py",
        "backend/jobs/job_history.py",
        "backend/jobs/job_split.py",
        "backend/jobs/job_store.py",
        "backend/jobs/job_transaction.py",
        "backend/parser/html_parser.py",
        "backend/parser/json_ld.py",
        "backend/retrieval/job_retriever.py",
    }
)


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", hide_input_in_errors=True, str_min_length=1
    )
    id: str = Field(pattern=r"^[A-Z0-9]{2,8}$")
    question: str
    reason: str


class Search(_Record):
    expected: list[str] = Field(max_length=3)


class Reading(_Record):
    symbols: list[str] = Field(min_length=1, max_length=2)
    options: list[str] = Field(min_length=4, max_length=4)
    answer: Literal["A", "B", "C", "D"]


class Bank(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    symbols: list[str] = Field(min_length=4, max_length=40)
    cases: list[Search] = Field(min_length=1)
    reading: list[Reading] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_bank(self) -> Self:
        keys = set(self.symbols)
        items: list[Search | Reading] = [*self.cases, *self.reading]
        if len(keys) != len(self.symbols) or len({c.id for c in items}) != len(items):
            raise ValueError("候选符号或题号重复")
        for item in items:
            refs = item.expected if isinstance(item, Search) else item.symbols
            if len(refs) != len(set(refs)) or not set(refs) <= keys:
                raise ValueError("题目引用重复或不在候选范围")
            if isinstance(item, Reading) and len(set(item.options)) != 4:
                raise ValueError("阅读题选项重复")
        return self


def _read_backend_source(path: str) -> str:
    if path not in _BACKEND_PATHS:
        raise ValueError("超出业务后端题库的历史源码范围")
    try:
        require_repository(_ROOT)
        git = shutil.which("git")
        if not git or Path(git).resolve().is_relative_to(_ROOT):
            raise OSError
        raw = subprocess.run(
            [
                git,
                "--git-dir=.git",
                "--no-lazy-fetch",
                "--no-replace-objects",
                "cat-file",
                "blob",
                f"{_BACKEND_COMMIT}:{path}",
            ],
            cwd=_ROOT,
            env={k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=True,
        ).stdout
        if len(raw) > 1024**2:
            raise OSError
        return raw.decode("utf-8-sig")
    except (OSError, ToolError, subprocess.SubprocessError, UnicodeError):
        raise ValueError(f"业务后端题库需要本仓 Git 历史 {_BACKEND_COMMIT}") from None


def _source_index(path: str, *, is_backend_bank: bool = False) -> dict[str, Symbol]:
    if not re.fullmatch(r"(?:workbench|backend)/(?:\w+/)*\w+\.py", path, re.ASCII):
        raise ValueError("仅限仓库内指定的 Python 源码")
    source = (
        _read_backend_source(path)
        if is_backend_bank
        else read_snapshot(_ROOT / path, 1024**2).decode("utf-8-sig")
    )
    return parse_symbols(path, source)


def load_bank(name: str) -> tuple[Bank, list[Symbol]]:
    if name not in BANKS:
        raise ValueError("未知代码题库")
    bank = Bank.model_validate_json(
        read_snapshot(Path(__file__).with_name(f"code-{name}.json"), 128 * 1024)
    )
    # 候选顺序与出题顺序、标准答案无关。拒绝范围相叠的整类与内部方法。
    keys = sorted(bank.symbols, key=lambda key: sha256(key.encode()).digest())
    index = {}
    for path in sorted({key.partition(":")[0] for key in keys}):
        index.update(_source_index(path, is_backend_bank=name == "backend"))
    if any(k not in index or any(k.startswith(p + ".") for p in keys) for k in keys):
        raise ValueError(f"{name} 题库符号不存在、重复定义或范围重叠")
    return bank, [index[key] for key in keys]


def lexical_search(query: str, symbols: list[Symbol], *, cards: bool) -> list[int]:
    terms = _words(query)
    if not terms:
        return []
    rows = [_words(s.card if cards else s.name + "\n" + s.code) for s in symbols]
    scores = _bm25(terms, rows)
    return [i + 1 for i in sorted(scores, key=lambda i: (-scores[i], i))[:3]]
