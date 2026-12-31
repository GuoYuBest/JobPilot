"""只读核对宿主已验证的 Python 调用观察。静态关联永远只供补查。"""

import ast
import dis
import json
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath
from types import CodeType
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .code_index import Definition
from .index import SourceIndex

_EVIDENCE = ConfigDict(
    strict=True,
    frozen=True,
    extra="forbid",
    hide_input_in_errors=True,
    revalidate_instances="always",
)
_Text = Annotated[str, Field(pattern=r"\S")]
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


class Site(BaseModel):
    """待核实的目标、使用方和分支。嵌套函数以 outer.inner 表示。"""

    model_config = _EVIDENCE
    consumer: _Text
    line: int = Field(ge=1)
    column: int | None = Field(default=None, ge=0, description="调用起点的 UTF-8 字节列号")
    target: _Text
    branch: _Text


class Observation(BaseModel):
    """仅由可信宿主依据独立原件提供。未观察或观察冲突时 actual 留空。"""

    model_config = _EVIDENCE
    revision: _Text
    site: Site
    actual: _Text | None
    reference: _Text


@dataclass(frozen=True)
class Assessment:
    status: Literal["confirmed", "excluded", "unknown"]
    reason: str


def _definitions(body: list[ast.stmt]) -> Iterator[Definition]:
    """只找同级定义，表达式在哪一层求值另由编译器确定。"""
    pending: list[ast.AST] = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, _DEFINITIONS):
            yield node
        elif not isinstance(node, ast.expr):
            pending.extend(ast.iter_child_nodes(node))


def _nested_code(module: CodeType) -> Iterator[CodeType]:
    for item in module.co_consts:
        if isinstance(item, CodeType):
            yield item
            yield from _nested_code(item)


def _has_unique_call(module: CodeType, consumer: Definition, site: Site) -> bool:
    # 只编译，不执行。嵌套定义的默认值和生成器的首个迭代源常在外层求值。
    name = site.consumer.partition(":")[2]
    scopes = [
        code for code in _nested_code(module) if code.co_qualname.replace(".<locals>.", ".") == name
    ]
    if len(scopes) != 1:
        return False
    # AST 只选择显式调用。限定代码对象和完整范围可排除内层函数体和隐式指令。
    spans = {
        (node.lineno, node.col_offset, node.end_lineno, node.end_col_offset)
        for node in ast.walk(consumer)
        if isinstance(node, ast.Call)
        and node.lineno == site.line
        and (site.column is None or node.col_offset == site.column)
    }
    calls = set()
    for instruction in dis.get_instructions(scopes[0]):
        if instruction.opname not in {"CALL", "CALL_KW", "CALL_FUNCTION_EX"}:
            continue
        pos = instruction.positions
        if pos is None or pos.lineno != site.line:
            continue
        span = (pos.lineno, pos.col_offset, pos.end_lineno, pos.end_col_offset)
        if span in spans:
            calls.add(span)
    return len(calls) == 1


class ImpactIndex:
    """只接收宿主已经核准的内存快照，不加载模块，不签发授权。"""

    def __init__(self, sources: dict[str, str]) -> None:
        self._sources = sources.copy()
        if len({path.casefold() for path in self._sources}) != len(self._sources):
            raise ValueError("同一快照的路径不能仅大小写不同")
        for path in self._sources:
            key = PurePosixPath(path)
            if (
                key.suffix != ".py"
                or key.is_absolute()
                or key.as_posix() != path
                or ".." in key.parts
                or ":" in path
                or "\\" in path
            ):
                raise ValueError("仅接受项目内 Python 文件的相对路径")
        self._revision = sha256(json.dumps(self._sources, sort_keys=True).encode()).hexdigest()
        self._index = SourceIndex(self._sources)
        self._trees: dict[str, ast.Module] = {}
        self._compiled: dict[str, CodeType] = {}

    @property
    def revision(self) -> str:
        return self._revision

    def leads(self, target: str, limit: int) -> tuple[tuple[str, str], ...]:
        """限量列出关联限定名及线索类型。空结果也不说明没有影响。"""
        symbol = self._index.local_python.get(target)
        if symbol is None:
            return ()
        return tuple((s.name, kind) for s, kind in self._index.related([symbol], limit))

    def _find(self, key: str) -> Definition | None:
        path, _, name = key.partition(":")
        if path + ":" + name.partition(".")[0] not in self._index.local_python:
            return None
        # SourceIndex 不保留语法树，且不索引函数内定义。仅对待核实文件补查。
        if path not in self._trees:
            try:
                tree = ast.parse(self._sources[path])
                self._compiled[path] = compile(tree, path, "exec", dont_inherit=True, optimize=0)
            except (SyntaxError, ValueError, OverflowError, RecursionError):
                return None
            self._trees[path] = tree
        scope: ast.Module | Definition = self._trees[path]
        for part in name.split("."):
            matches = [n for n in _definitions(scope.body) if n.name == part]
            if len(matches) != 1:
                return None
            scope = matches[0]
        return scope if not isinstance(scope, ast.Module) else None

    def assess(self, site: Site, observation: Observation | None) -> Assessment:
        """核实这一次分派，既不推断其他分支，也不把调用等同于下游效果。"""
        if observation is None:
            return Assessment("unknown", "缺少独立观察，需核实该分支的实际分派")
        if observation.revision != self.revision:
            return Assessment("unknown", "快照版本不符，需按当前版本重新核实")
        if observation.site != site:
            return Assessment("unknown", "目标、使用位置或分支不符，需核对同一调用原件")
        if observation.actual is None:
            return Assessment("unknown", "实际目标未核实，需补同一分支的分派记录")
        consumer = self._find(site.consumer)
        if (
            consumer is None
            or self._find(site.target) is None
            or self._find(observation.actual) is None
        ):
            return Assessment("unknown", "快照内无法唯一定位定义，需核对授权范围、语法和限定名")
        if not _has_unique_call(self._compiled[site.consumer.partition(":")[0]], consumer, site):
            return Assessment("unknown", "无法唯一定位调用，需核对作用域、行号和 UTF-8 字节列号")
        return Assessment(
            "confirmed" if observation.actual == site.target else "excluded",
            f"同版同分支观察 {observation.reference} 的实际调用为 {observation.actual}",
        )
