"""在已授权 AST 上关联 FastAPI 声明、请求路径和测试，不加载应用。"""

import ast
import re
from collections import Counter, defaultdict
from dataclasses import replace

from starlette.routing import PARAM_REGEX, compile_path

from workbench.retrieval.code_index import Symbol, _bindings, _references

_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD", "TRACE")
_PATH = r"[a-zA-Z0-9_~./{}:-]+"
_MENTION = re.compile(
    rf"(?<![\w./:-])(?:(?:({'|'.join(_METHODS)})\s+)(?=/)|(?=/api(?:/|\b)))({_PATH})",
    re.ASCII | re.I,
)
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
type Handler = ast.FunctionDef | ast.AsyncFunctionDef


def route_mentions(task: str) -> list[tuple[str, str]]:
    """仅识别 API 路径或带动词的站内路径，不从任意文件名提取。"""
    return [(verb.upper() or "?", path.rstrip(".")) for verb, path in _MENTION.findall(task)]


def strip_routes(task: str) -> str:
    """原话中的其他路径和排除条件必须保留给宿主判断。"""

    def remove_route(match: re.Match[str]) -> str:
        path = match[2].rstrip(".")
        if ".." in path or "//" in path or "." in path:
            return match[0]
        return " "

    return _MENTION.sub(remove_route, task)


def matches_request(task: str, requests: list[tuple[str, str]]) -> bool:
    """服务端路由缺失时，仍可保留路径与方法吻合的前端请求线索。"""
    return any(
        (verb == "?" or method in ("?", verb)) and PARAM_REGEX.sub("{}", path) == pattern
        for verb, path in route_mentions(task)
        for method, pattern in requests
    )


def _value(node: ast.expr | None, names: dict[str, str], *, template: bool = False) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if template and isinstance(node, ast.JoinedStr):
        return "".join(_value(item, names) or "{}" for item in node.values)
    return None


def _option(call: ast.Call, name: str) -> ast.expr | None:
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def _prefix(call: ast.Call, names: dict[str, str]) -> str | None:
    node = _option(call, "prefix")
    return "" if node is None else _value(node, names)


def _assigned(body: list[ast.stmt]) -> dict[str, ast.expr]:
    values = {}
    for stmt in body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        if isinstance(target, ast.Name):
            values[target.id] = value
    return values


def _methods(call: ast.Call, method: str) -> list[str]:
    if method.upper() in _METHODS:
        return [method.upper()]
    if method != "api_route":
        return []
    methods = _option(call, "methods")
    if methods is None:
        return ["GET"]
    if not isinstance(methods, ast.List | ast.Tuple | ast.Set):
        return []
    return [v.upper() for item in methods.elts if (v := _value(item, {})) and v.upper() in _METHODS]


class RouteIndex:
    """路由声明先按文件登记，待全部模块就绪后再拼接跨文件挂载前缀。"""

    def __init__(self) -> None:
        self.endpoints: dict[str, tuple[str, ...]] = {}
        self.duplicates: set[str] = set()
        self._prefixes: dict[str, str | None] = {}
        self._parents: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
        self._declarations: list[tuple[str, str, str, str]] = []
        self._nested: dict[str, tuple[Handler, dict[str, str]]] = {}
        self._tests: dict[str, list[tuple[str, str]]] = defaultdict(list)
        self._patterns: list[tuple[str, str, re.Pattern[str], str]] = []

    def collect(self, path: str, tree: ast.Module) -> None:
        """供 parse_symbols 在同一份快照上调用。"""
        prefix = path + ":"
        names = {
            name: value
            for name, node in _assigned(tree.body).items()
            if (value := _value(node, {})) is not None
        }
        if "tests" in path.split("/") or path.rpartition("/")[2].startswith("test_"):
            for stmt in tree.body:
                if isinstance(stmt, _FUNCTION):
                    self._collect_test(prefix + stmt.name, stmt, names)
                elif isinstance(stmt, ast.ClassDef):
                    for method in stmt.body:
                        if isinstance(method, _FUNCTION):
                            key = prefix + stmt.name + "." + method.name
                            self._collect_test(key, method, names)
            return
        bindings = _bindings(path, tree)
        self._scan(prefix, tree.body, names, bindings)

    def _scan(
        self,
        scope: str,
        body: list[ast.stmt],
        outer: dict[str, str],
        bindings: dict[str, str],
    ) -> None:
        local = _assigned(body)
        names = {
            **outer,
            **{k: v for k, expr in local.items() if (v := _value(expr, outer)) is not None},
        }
        owners = bindings.copy()
        returns = {
            n.value.id for n in body if isinstance(n, ast.Return) and isinstance(n.value, ast.Name)
        }
        for key, expr in local.items():
            if not isinstance(expr, ast.Call):
                continue
            constructor = expr.func
            kind = constructor.id if isinstance(constructor, ast.Name) else ""
            if isinstance(constructor, ast.Attribute):
                kind = constructor.attr
            if kind not in ("FastAPI", "APIRouter"):
                continue
            # 工厂返回的路由器使用工厂限定名，允许其他模块通过导入别名挂载。
            owner = scope.rstrip(".") if key in returns else scope + key
            owners[key] = owner
            self._prefixes[owner] = _prefix(expr, names)
        counts = Counter(n.name for n in body if isinstance(n, _FUNCTION))
        for node in body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                call = node.value
                if (
                    isinstance(call.func, ast.Attribute)
                    and call.func.attr == "include_router"
                    and isinstance(call.func.value, ast.Name)
                ):
                    parent = owners.get(call.func.value.id)
                    child = call.args[0] if call.args else _option(call, "router")
                    if isinstance(child, ast.Call):
                        child = child.func
                    if parent and isinstance(child, ast.Name) and child.id in owners:
                        self._parents[owners[child.id]].append((parent, _prefix(call, names)))
            if not isinstance(node, _FUNCTION):
                continue
            key = scope + node.name
            if scope.endswith(":") and counts[node.name] == 1:
                self._scan(key + ".", node.body, names, owners)
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                obj = dec.func.value
                if not isinstance(obj, ast.Name) or obj.id not in owners:
                    continue
                path = _value(dec.args[0] if dec.args else _option(dec, "path"), names)
                if path is None:
                    continue
                for verb in _methods(dec, dec.func.attr):
                    if counts[node.name] > 1:
                        self.duplicates.add(key)
                        continue
                    self._declarations.append((key, owners[obj.id], verb, path))
                    if scope.endswith("."):
                        self._nested[key] = node, bindings

    def _collect_test(self, key: str, node: Handler, outer: dict[str, str]) -> None:
        names = outer.copy()
        for name, expr in _assigned(node.body).items():
            if (value := _value(expr, names, template=True)) is not None:
                names[name] = value
        for call in ast.walk(node):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            receiver = call.func.value
            if isinstance(receiver, ast.Name):
                client = receiver.id
            elif isinstance(receiver, ast.Attribute):
                client = receiver.attr
            elif isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name):
                client = receiver.func.id
            else:
                continue
            if client not in ("httpx", "requests", "api") and not client.lower().endswith(
                ("client", "session")
            ):
                continue
            verb = call.func.attr.upper()
            arg = call.args[0] if call.args else _option(call, "url")
            if verb == "REQUEST":
                method = call.args[0] if call.args else _option(call, "method")
                verb = (_value(method, names) or "").upper()
                arg = call.args[1] if len(call.args) > 1 else _option(call, "url")
            if verb not in _METHODS:
                continue
            path = _value(arg, names, template=True)
            if path and path.startswith("/"):
                self._tests[key].append((verb, path))

    def _mounts(self, owner: str) -> list[str]:
        # 限制循环挂载、多次挂载和组合展开的总代价。
        pending = [(owner, "")]
        seen: set[tuple[str, str]] = set()
        mounts: dict[str, None] = {}
        while pending:
            current, suffix = pending.pop()
            prefix = self._prefixes.get(current)
            if prefix is None or len(prefix) + len(suffix) > 180:
                continue
            state = current, suffix
            if state in seen:
                continue
            seen.add(state)
            if current not in self._parents:
                mounts[prefix + suffix] = None
            for parent, extra in self._parents.get(current, ()):
                if len(pending) + len(seen) >= 128:
                    return []
                if extra is not None:
                    pending.append((parent, extra + prefix + suffix))
        return list(mounts)

    def finish(self, symbols: dict[str, Symbol]) -> None:
        """加入工厂内的处理函数，保留原始行号。只链接快照内已确认的路由。"""
        for key, owner, verb, suffix in self._declarations:
            for base in self._mounts(owner):
                path = base + suffix
                if not path.startswith("/") or len(path) > 180 or not re.fullmatch(_PATH, path):
                    continue
                if any(
                    ("{" in part or "}" in part) and not PARAM_REGEX.fullmatch(part)
                    for part in path.split("/")
                ):
                    continue
                try:
                    pattern, _, _ = compile_path(path)
                except (AssertionError, ValueError, KeyError, re.error):
                    continue
                if key not in symbols and key in self._nested:
                    node, bindings = self._nested[key]
                    factory = symbols.get(key.rsplit(".", 1)[0])
                    if not factory or not node.end_lineno:
                        continue
                    start = min(d.lineno for d in node.decorator_list)
                    lines = factory.code.split("\n")
                    code = lines[start - factory.start : node.end_lineno - factory.start + 1]
                    refs, calls = _references(node, key, bindings)
                    symbols[key] = Symbol(
                        key,
                        start,
                        node.end_lineno,
                        "\n".join(code),
                        f"{key} ()",
                        frozenset(refs),
                        frozenset(calls),
                    )
                if key in symbols:
                    self._patterns.append((verb, path, pattern, key))
                    self.endpoints[key] = (*self.endpoints.get(key, ()), f"{verb} {path}")
        for key, probes in self._tests.items():
            if key not in symbols:
                continue
            links: set[str] = set()
            direct: set[str] = set()
            for method, url in probes:
                matches = self.resolve(method, url)
                links.update(matches)
                if len(matches) == 1:
                    direct.update(matches)
            if links:
                symbol = symbols[key]
                symbols[key] = replace(
                    symbol, refs=symbol.refs | links, calls=symbol.calls | direct
                )
        self._nested.clear()

    def resolve(self, method: str, path: str) -> list[str]:
        """优先静态路径。动态模板按占位段匹配，未指定方法时保留同路径的不同处理器。"""
        path = path.partition("?")[0].partition("#")[0]
        template = PARAM_REGEX.sub("{}", path)
        matches: dict[str, int] = {}
        for verb, route, pattern, key in self._patterns:
            if method.upper() not in ("?", verb):
                continue
            if "{}" in template:
                if PARAM_REGEX.sub("{}", route) != template:
                    continue
            elif not pattern.fullmatch(path):
                continue
            matches[key] = min(matches.get(key, 999), len(PARAM_REGEX.findall(route)))
        best = min(matches.values(), default=0)
        return [key for key, count in matches.items() if count == best]

    def from_task(self, task: str) -> tuple[list[str], bool]:
        mentions = route_mentions(task)
        keys = dict.fromkeys(k for method, path in mentions for k in self.resolve(method, path))
        return list(keys), bool(mentions)
