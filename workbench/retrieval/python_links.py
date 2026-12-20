"""在已解析的 Python 快照内补齐显式包导出、实例调用与类型契约。"""

import ast
from collections import defaultdict
from dataclasses import replace

from workbench.retrieval.code_index import Symbol, _bindings, _local_names

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_BASES = {
    "pydantic.py:BaseModel",
    "pydantic/main.py:BaseModel",
    "typing.py:Protocol",
    "typing.py:TypedDict",
    "typing_extensions.py:Protocol",
    "typing_extensions.py:TypedDict",
}


def _binding(expr: ast.expr, bindings: dict[str, str]) -> str | None:
    """只接受显式绑定的名字或模块成员，不推断动态表达式。"""
    if isinstance(expr, ast.Name):
        return bindings.get(expr.id)
    if isinstance(expr, ast.Attribute):
        owner = _binding(expr.value, bindings)
        if owner:
            return owner + ("" if owner.endswith(":") else ".") + expr.attr
    return None


def _signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.expr | None]:
    args = fn.args
    params = (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg)
    return [fn.returns, *(arg.annotation for arg in params if arg is not None)]


def _instance_calls(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, bindings: dict[str, str]
) -> set[str]:
    """仅跟踪直接构造或在本函数顶层唯一赋值且先于调用的实例。"""
    local = _local_names(list(ast.walk(fn)))
    visible = {name: key for name, key in bindings.items() if name not in local}
    instances: dict[str, str] = {}
    calls: set[str] = set()
    for stmt in fn.body:
        todo: list[ast.AST] = [stmt]
        while todo:
            node = todo.pop()
            if isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
                continue
            todo.extend(ast.iter_child_nodes(node))
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            obj = node.func.value
            if isinstance(obj, ast.Call):
                owner = _binding(obj.func, visible)
            elif isinstance(obj, ast.Name):
                owner = instances.get(obj.id)
            else:
                continue
            if owner:
                calls.add(owner + "." + node.func.attr)
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
        elif isinstance(stmt, ast.AnnAssign):
            target = stmt.target
        else:
            continue
        if (
            isinstance(target, ast.Name)
            and local[target.id] == 1
            and isinstance(stmt.value, ast.Call)
            and (constructor := _binding(stmt.value.func, visible))
        ):
            instances[target.id] = constructor
    return calls


class PythonLinks:
    """仅保存逻辑键，所有候选均在 finish 时与当前可用定义取交集。"""

    def __init__(self) -> None:
        self.interfaces: set[str] = set()
        self.contracts: dict[str, set[str]] = {}
        self.direct_bases: dict[str, set[str]] = {}
        self._exports: dict[str, str] = {}
        self._bases: dict[str, set[str]] = {}
        self._annotations: dict[str, set[str]] = {}
        self._calls: dict[str, set[str]] = {}

    def collect(self, path: str, tree: ast.Module) -> None:
        bindings = _bindings(path, tree)
        if path.endswith("/__init__.py"):
            prefix = path.removesuffix("/__init__.py") + ".py:"
            for name, target in bindings.items():
                if "." not in name and not target.endswith(":"):
                    self._exports[prefix + name] = target

        def visit(body: list[ast.stmt], prefix: str) -> None:
            for node in body:
                annotations: list[ast.expr | None]
                if isinstance(node, ast.ClassDef):
                    key = prefix + node.name
                    bases = (b.value if isinstance(b, ast.Subscript) else b for b in node.bases)
                    self._bases[key] = {name for b in bases if (name := _binding(b, bindings))}
                    annotations = [s.annotation for s in node.body if isinstance(s, ast.AnnAssign)]
                elif isinstance(node, _FUNCTIONS):
                    key = prefix + node.name
                    annotations = _signature(node)
                    if calls := _instance_calls(node, bindings):
                        self._calls[key] = calls
                else:
                    continue
                types = {
                    name
                    for expr in annotations
                    if expr is not None
                    for item in ast.walk(expr)
                    if isinstance(item, ast.Name | ast.Attribute)
                    if (name := _binding(item, bindings))
                }
                if types:
                    self._annotations[key] = types
                visit(node.body, key + ".")

        visit(tree.body, path + ":")

    def _resolve(self, name: str) -> str:
        """显式导入链允许跨包，导出循环不产生额外目标。"""
        seen: set[str] = set()
        while True:
            path, _, qualified = name.partition(":")
            head, dot, suffix = qualified.partition(".")
            key = path + ":" + head
            if key not in self._exports or key in seen:
                return name
            seen.add(key)
            name = self._exports[key] + dot + suffix

    def finish(self, symbols: dict[str, Symbol]) -> None:
        classes = self._bases.keys() & symbols.keys()
        children: dict[str, set[str]] = defaultdict(set)
        for key in classes:
            path = key.partition(":")[0]
            is_schema = path.rpartition("/")[2] in {"schema.py", "schemas.py"}
            if is_schema or "schemas" in path.split("/"):
                self.interfaces.add(key)
            for base in self._bases[key]:
                target = self._resolve(base)
                children[target].add(key)
                if target in classes and target != key:
                    self.direct_bases.setdefault(key, set()).add(target)
        pending = list(_BASES | self.interfaces)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in self.interfaces:
                    self.interfaces.add(child)
                    pending.append(child)

        for key, item in symbols.items():
            if not key.partition(":")[0].endswith(".py"):
                continue
            types = {
                target
                for t in self._annotations.get(key, ())
                if (target := self._resolve(t)) in classes and target != key
            }
            if types:
                self.contracts[key] = types
            calls = {link for t in item.calls if (link := self._resolve(t)) in symbols}
            for member in self._calls.get(key, ()):
                target = self._resolve(member)
                if target in symbols and target.rpartition(".")[0] in classes:
                    calls.add(target)
            refs = {link for t in item.refs if (link := self._resolve(t)) in symbols}
            if not calls <= item.calls or not (refs | types) <= item.refs:
                symbols[key] = replace(
                    item, refs=item.refs.union(refs, calls, types), calls=item.calls.union(calls)
                )
