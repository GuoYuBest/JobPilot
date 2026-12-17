"""从项目内固定题库提取真实 Python 定义，标准答案只由评分端使用。"""

import ast
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.roles.project_ranking import _bm25, _words

from .backend.json_snapshot import read_snapshot

_ROOT = Path(__file__).resolve().parents[2]
BANKS = ("monitor", "workflow", "backend")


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


@dataclass(frozen=True)
class Symbol:
    name: str
    start: int
    end: int
    code: str
    card: str


def _source_index(path: str) -> dict[str, Symbol]:
    if not re.fullmatch(r"(?:core|backend)/(?:\w+/)*\w+\.py", path, re.ASCII):
        raise ValueError("仅限仓库内指定的 Python 源码")
    source = read_snapshot(_ROOT / path, 1024**2).decode("utf-8-sig").replace("\r\n", "\n")
    lines = source.split("\n")
    result: dict[str, Symbol] = {}
    repeated: set[str] = set()

    def visit(nodes: list[ast.stmt], prefix: str) -> None:
        for node in nodes:
            if not isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            key = prefix + node.name
            if key in result:
                repeated.add(key)
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            end = node.end_lineno
            if end is None:
                raise ValueError("未取得符号范围")
            doc = " ".join((ast.get_docstring(node) or "").split())[:55]
            if isinstance(node, ast.ClassDef):
                signature = "class"
                visit(node.body, key + ".")
            else:
                args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
                signature = (
                    "(" + ",".join(a.arg for a in args if a.arg not in {"self", "cls"})[:65] + ")"
                )
            result[key] = Symbol(
                key,
                start,
                end,
                "\n".join(lines[start - 1 : end]),
                f"{key} {signature} {doc}".strip(),
            )

    visit(ast.parse(source).body, path + ":")
    return {k: v for k, v in result.items() if k not in repeated}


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
        index.update(_source_index(path))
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
