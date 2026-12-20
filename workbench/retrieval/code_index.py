"""仅从调用方提供的 Python 源码提取定义和静态引用，不导入或打开被分析的模块。"""

import ast
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from importlib.util import resolve_name

_MODEL_OPERATIONS = {
    "model_validate_json",
    "model_validate",
    "model_validate_strings",
    "model_dump_json",
    "model_dump",
}
_PATH_OPERATIONS = {"read_text", "read_bytes", "write_text", "write_bytes"}


@dataclass(frozen=True)
class Symbol:
    name: str
    start: int
    end: int
    code: str
    card: str
    # 仅为逻辑键。调用方须与授权的实际定义取交集，不能据此读取文件。
    refs: frozenset[str] = frozenset()
    # 只标明调用表达式的目标，不将类型注解、赋值、回调传参当作调用。
    calls: frozenset[str] = frozenset()
    # 原始绑定的首次直接调用行。跨文件推断的关系没有可靠行号。
    call_lines: tuple[tuple[str, int], ...] = ()
    # 对象或类型的成员调用可定位序列化等操作，但不算作对类型的直接调用。
    member_lines: tuple[tuple[str, int], ...] = ()
    # 类体开头连续的带注解字段。只存原文件末行，不保存字段值。
    fields_end: int | None = None
    # 静态绑定的限定名及白名单成员调用。仅作选材线索，不推断数据流。
    member_operations: tuple[tuple[str, str], ...] = ()

    def call_line(self, target: str) -> int | None:
        """优先取直接调用，缺少直接调用时取已绑定的成员操作。"""
        for sites in (self.call_lines, self.member_lines):
            for name, line in sites:
                if name == target:
                    return line
        return None


type Definition = ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
_DEFINITIONS = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _bindings(path: str, module: ast.Module) -> dict[str, str]:
    """仅解析模块顶层的显式导入和定义。相对导入按逻辑包名计算。"""
    package = path.rpartition("/")[0].replace("/", ".")
    names: dict[str, str] = {}
    ambiguous: set[str] = set()

    def bind(name: str, target: str) -> None:
        if name in names and names[name] != target:
            ambiguous.add(name)
        names[name] = target

    for stmt in module.body:
        if isinstance(stmt, _DEFINITIONS):
            bind(stmt.name, path + ":" + stmt.name)
        elif isinstance(stmt, ast.Import):
            for item in stmt.names:
                bind(item.asname or item.name, item.name.replace(".", "/") + ".py:")
        elif isinstance(stmt, ast.ImportFrom):
            try:
                origin = resolve_name("." * stmt.level + (stmt.module or ""), package)
            except ImportError:
                continue
            prefix = origin.replace(".", "/")
            for item in stmt.names:
                if item.name != "*":
                    target = (
                        prefix + ".py:" + item.name
                        if stmt.module
                        else prefix + "/" + item.name + ".py:"
                    )
                    bind(item.asname or item.name, target)
        else:
            ambiguous.update(
                n.id
                for n in ast.walk(stmt)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store | ast.Del)
            )
    return {k: v for k, v in names.items() if k.partition(".")[0] not in ambiguous}


def _local_names(nodes: list[ast.AST]) -> Counter[str]:
    """保守排除所有局部绑定，包括推导式和内层作用域的同名变量。"""
    names: Counter[str] = Counter()
    for n in nodes:
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store | ast.Del):
            names[n.id] += 1
        elif isinstance(n, ast.arg):
            names[n.arg] += 1
        elif isinstance(n, _DEFINITIONS):
            names[n.name] += 1
        elif isinstance(n, ast.alias):
            names[n.asname or n.name.partition(".")[0]] += 1
        elif isinstance(n, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and n.name:
            names[n.name] += 1
        elif isinstance(n, ast.MatchMapping) and n.rest:
            names[n.rest] += 1
    return names


def _references(
    node: Definition, key: str, bindings: dict[str, str]
) -> tuple[set[str], dict[str, int]]:
    # 类的方法另行分析，避免一个方法的局部变量遮蔽其他方法引用的全局名称。
    roots = [
        child
        for child in ast.iter_child_nodes(node)
        if not isinstance(node, ast.ClassDef) or not isinstance(child, _DEFINITIONS)
    ]
    nodes = [n for child in roots for n in ast.walk(child)]
    local = _local_names(nodes)
    owners = {}
    if not isinstance(node, ast.ClassDef):
        args = [*node.args.posonlyargs, *node.args.args]
        owner, _, _ = key.rpartition(".")
        is_static = any(
            isinstance(d, ast.Name) and d.id == "staticmethod" for d in node.decorator_list
        )
        if not is_static and args and ":" in owner and args[0].arg in ("self", "cls"):
            owners[args[0].arg] = owner
        for arg in (*args, *node.args.kwonlyargs):
            if isinstance(arg.annotation, ast.Name) and arg.annotation.id in bindings:
                owners[arg.arg] = bindings[arg.annotation.id]

    callees = {n.func for n in nodes if isinstance(n, ast.Call)}
    refs: set[str] = set()
    calls: dict[str, int] = {}
    for n in nodes:
        if not isinstance(n, ast.Name | ast.Attribute) or not isinstance(n.ctx, ast.Load):
            continue
        attrs = []
        obj: ast.expr = n
        while isinstance(obj, ast.Attribute):
            attrs.append(obj.attr)
            obj = obj.value
        if not isinstance(obj, ast.Name):
            continue
        if obj.id in local:
            if local[obj.id] == 1 and obj.id in owners and len(attrs) == 1:
                target = owners[obj.id] + "." + attrs[0]
            else:
                continue
        else:
            name = obj.id
            while name not in bindings and attrs:
                name += "." + attrs.pop()
            if name not in bindings:
                continue
            target = bindings[name]
            if attrs:
                target += ("" if target.endswith(":") else ".") + ".".join(reversed(attrs))
            if target.endswith(":"):
                continue
        refs.add(target)
        if n in callees:
            calls[target] = min(n.lineno, calls.get(target, n.lineno))
    return refs, calls


def _leading_fields_end(node: ast.ClassDef) -> int | None:
    end = None
    for stmt in node.body:
        if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
            # 不能将同一行分号后的其他语句计入字段区。
            return None if stmt.lineno == end else end
        end = stmt.end_lineno
    return end


def parse_symbols(
    path: str,
    source: str,
    *,
    duplicates: set[str] | None = None,
    on_tree: Callable[[str, ast.Module], None] | None = None,
) -> dict[str, Symbol]:
    """按相对路径和限定名建索引。保留装饰器，排除重复定义及其成员。"""
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    lines = source.split("\n")
    tree = ast.parse(source)
    bindings = _bindings(path, tree)
    result: dict[str, Symbol] = {}

    def visit(nodes: list[ast.stmt], prefix: str) -> set[str]:
        unique = Counter(n.name for n in nodes if isinstance(n, _DEFINITIONS))
        if duplicates is not None:
            duplicates.update(prefix + name for name, count in unique.items() if count > 1)
        used: set[str] = set()
        for node in nodes:
            if not isinstance(node, _DEFINITIONS) or unique[node.name] != 1:
                continue
            key = prefix + node.name
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            end = node.end_lineno
            if end is None:
                raise ValueError("未取得符号范围")
            doc = " ".join((ast.get_docstring(node) or "").split())[:55]
            refs, calls = _references(node, key, bindings)
            if isinstance(node, ast.ClassDef):
                signature = "class"
                refs.update(visit(node.body, key + "."))
            else:
                args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
                signature = (
                    "(" + ",".join(a.arg for a in args if a.arg not in {"self", "cls"})[:65] + ")"
                )
            refs.discard(key)
            used.update(refs)
            members: dict[str, int] = {}
            operations: list[tuple[str, str]] = []
            for callee, line in calls.items():
                owner, _, method = callee.rpartition(".")
                if owner in refs:
                    members[owner] = min(line, members.get(owner, line))
                    allowed = _PATH_OPERATIONS if owner == "pathlib.py:Path" else _MODEL_OPERATIONS
                    if method in allowed:
                        operations.append((owner, method))
            result[key] = Symbol(
                key,
                start,
                end,
                "\n".join(lines[start - 1 : end]),
                f"{key} {signature} {doc}".strip(),
                frozenset(refs),
                frozenset(calls.keys() & refs),
                tuple((name, line) for name, line in calls.items() if name in refs),
                tuple(members.items()),
                _leading_fields_end(node) if isinstance(node, ast.ClassDef) else None,
                tuple(operations),
            )
        return used

    visit(tree.body, path + ":")
    for key, entry in result.items():
        refs = frozenset(
            ref for ref in entry.refs if not ref.startswith(path + ":") or ref in result
        )
        if refs != entry.refs:
            result[key] = replace(
                entry,
                refs=refs,
                calls=entry.calls & refs,
                call_lines=tuple(pair for pair in entry.call_lines if pair[0] in refs),
                member_lines=tuple(pair for pair in entry.member_lines if pair[0] in refs),
                member_operations=tuple(
                    pair for pair in entry.member_operations if pair[0] in refs
                ),
            )
    if on_tree is not None:
        on_tree(path, tree)
    return result
