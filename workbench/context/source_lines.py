"""识别授权 Python 片段中的结构性字符串和可跳过的非代码行。"""

import ast
import io
import re
import tokenize

from workbench.retrieval.code_index import _local_names
from workbench.tools.tool_scope import SECRET_LINE


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _labels(node: ast.AST) -> list[ast.expr]:
    """只认可直接处于契约位置的常量，不能让嵌套调用继承外层参数的可见性。"""
    if isinstance(node, ast.Subscript) and _name(node.value) == "Literal":
        return node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
    if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Constant):
        if isinstance(node.annotation, ast.Subscript) and any(
            isinstance(value, ast.Constant) and value.value == node.value.value
            for value in _labels(node.annotation)
        ):
            return [node.value]
    if isinstance(node, ast.ClassDef) and any(
        _name(base) in {"StrEnum", "Enum"} for base in node.bases
    ):
        return [
            item.value
            for item in node.body
            if isinstance(item, ast.Assign)
            and len(item.targets) == 1
            and isinstance(item.targets[0], ast.Name)
            and item.lineno == item.end_lineno
        ]
    if isinstance(node, ast.Call):
        name = _name(node.func)
        if name == "ConfigDict":
            option, choices = "extra", {"allow", "forbid", "ignore"}
        elif name in {"field_validator", "model_validator", "validator", "field_serializer"}:
            option, choices = "mode", {"before", "after", "wrap", "plain"}
        else:
            return []
        result = [] if name in {"ConfigDict", "model_validator"} else list(node.args)
        result.extend(
            kw.value
            for kw in node.keywords
            if kw.arg == option and isinstance(kw.value, ast.Constant) and kw.value.value in choices
        )
        return result
    return []


def _fields(body: list[ast.stmt]) -> dict[str, tuple[int, int]]:
    """只标记当前类直接声明的唯一注解字段，保守排除条件分支等重绑定。"""
    if len(body) != 1 or not isinstance(body[0], ast.ClassDef):
        return {}
    statements = body[0].body
    bindings = _local_names([n for stmt in statements for n in ast.walk(stmt)])
    return {
        stmt.target.id: (stmt.lineno, stmt.end_lineno)
        for stmt in statements
        if isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and bindings[stmt.target.id] == 1
        and stmt.end_lineno is not None
    }


def inspect_lines(
    code: str, target: str | None
) -> tuple[set[int], int | None, set[int], dict[str, tuple[int, int]]]:
    """返回省略行、首次标识符位置、非代码行和唯一字段范围，行号从 1 开始。"""
    lines = code.split("\n")
    # 成员定义保留原缩进，不能去掉跨行字符串内部的空白。
    if code.startswith((" ", "\t")):
        tree = ast.increment_lineno(ast.parse("if True:\n" + code), -1)
        wrapper = tree.body[0]
        body = wrapper.body if isinstance(wrapper, ast.If) else []
    else:
        tree = ast.parse(code)
        body = tree.body
    labels: set[ast.expr] = set()
    docs: set[ast.expr] = set()
    for node in ast.walk(tree):
        labels.update(_labels(node))
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                isinstance(node.body[0], ast.Expr)
                and ast.get_docstring(node, clean=False) is not None
            ):
                docs.add(node.body[0].value)

    omitted: set[int] = set()
    ignored = {i for i, line in enumerate(lines, 1) if not line.strip()}
    occurrence = None
    statement = 1
    for token in tokenize.generate_tokens(io.StringIO(code).readline):
        line, col = token.start
        if token.type == tokenize.NEWLINE:
            # 声明和取值可能跨物理行，敏感声明不得单独展示续行的标签。
            if any(SECRET_LINE.search(row) for row in lines[statement - 1 : line]):
                omitted.update(range(statement, line + 1))
            statement = line + 1
        if occurrence is None and token.type == tokenize.NAME and token.string == target:
            occurrence = line
        if token.type == tokenize.COMMENT and not token.line[:col].strip():
            ignored.add(line)
        if (
            token.type in (tokenize.COMMENT, tokenize.ERRORTOKEN)
            or token.type == tokenize.NUMBER
            and len(token.string) >= 8
            or "STRING_" in tokenize.tok_name[token.type]
        ):
            omitted.update(range(line, token.end[0] + 1))

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            if (
                node in labels
                and node.lineno == node.end_lineno
                and isinstance(node.value, str)
                and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,31}", node.value)
                and not re.search(r"\d{8}", node.value)
            ):
                continue
        elif not isinstance(node, ast.JoinedStr):
            continue
        end = node.end_lineno or node.lineno
        span = range(node.lineno, end + 1)
        omitted.update(span)
        if node in docs:
            ignored.update(span)
            if lines[node.lineno - 1].encode()[: node.col_offset].strip():
                ignored.discard(node.lineno)
            if lines[end - 1].encode()[node.end_col_offset :].strip():
                ignored.discard(end)
        else:
            ignored.difference_update(span)
    return omitted, occurrence, ignored, _fields(body)
