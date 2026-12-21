"""GP 评测单次作答的固定源码、测试、受限替换和沙箱验证。"""

import ast
import os
import re
from collections.abc import Callable
from difflib import unified_diff
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir

from workbench.models.codex_workspace import evaluation_root
from workbench.retrieval.code_index import parse_symbols

from . import agent_tools
from .check_tools import split_test_failure
from .file_snapshot import read_snapshot
from .tool_reply import decode_reply
from .tool_scope import require_repository

_MODULE = "workbench.monitor.backend.quiz_models"
_SOURCE = _MODULE.replace(".", "/") + ".py"
_NEW = "tests/test_gp_run.py"
_PUBLIC = "tests/test_quiz_eval.py"
_CASE = "test_only_questions_reach_model_and_no_telemetry"
_TARGETS = (_NEW, f"{_PUBLIC}::{_CASE}")
_SAMPLE = "tests/test_quiz_api.py"
_PROBE = "tests/test_gp_verify.py"
_LIMIT_SYMBOLS = {
    _SAMPLE: (
        "_library",
        "_evaluate",
        "test_run_is_exclusive_across_services_and_history_survives_edits",
    ),
    _PUBLIC: ("_sample", _CASE, "test_no_retry_or_false_failure_on_inference_error"),
    "workbench/monitor/backend/quiz_api.py": ("PreviewInput", "RunInput", "create_quiz_router"),
    _SOURCE: ("_Record", "Question", "Result", "Run"),
    "workbench/monitor/backend/quiz_store.py": ("ActiveRun", "RunHistory", "_runs", "_execute"),
    "workbench/monitor/quiz_eval.py": ("evaluate_dataset",),
}
_SDK_DECLARATION = "sdk_version: str = Field(min_length=1, max_length=40)"
_LIMIT = 64 * 1024
_PAYLOAD = """
def _payload(**changes: object) -> dict[str, object]:
    data = _evaluate(_library().banks[0], 1, [].append).model_dump(exclude_unset=True)
    data.update(id="current")
    data.update(changes)
    return data
"""
_IMPORTS = {
    _MODULE: {"Dataset", "Library", "Question", "Result", "Run", "Identifier", "score_answer"},
    "pydantic": {"ValidationError"},
    "pytest": {"raises", "mark", "fixture"},
    "typing": {"Any", "Callable"},
    "collections.abc": {"Callable"},
    "datetime": {"datetime", "timedelta", "timezone", "UTC"},
    "uuid": {"uuid4"},
    "json": {"loads", "dumps"},
    "copy": {"deepcopy"},
    "__future__": {"annotations"},
}
_CALLS = set(
    "Field model_validator field_validator datetime timedelta fromisoformat utcoffset ValueError "
    "TypeError len all any isinstance issubclass type int str bool float list tuple dict set range "
    "enumerate zip min max sum sorted strip lower upper casefold fullmatch match search "
    "replace split startswith endswith".split()
)
_TEST_CALLS = set(
    "Run Result Question Library Dataset score_answer raises parametrize fixture uuid4 loads dumps "
    "deepcopy copy update pop get items values keys errors append extend model_dump progress "
    "model_dump_json model_validate model_validate_json model_copy isoformat now".split()
)
_BLOCKED = set(
    "Path open exec eval compile globals locals getattr setattr delattr vars input help "
    "breakpoint exit quit initial_library".split()
)


class GPTestFailure(RuntimeError):  # noqa: N818
    """只有沙箱中已确认的用例失败可以交回开发角色。"""


def _parse(code: str) -> ast.Module:
    if not code or len(code) > 16000 or re.search(r"(?m)^[ \t]*#.*coding[:=]", code):
        raise ValueError("第1行 代码为空、超长或指定了编码")
    try:
        tree = ast.parse(code)
        compile(tree, "<gp>", "exec")
        return tree
    except SyntaxError as exc:
        category = "缩进" if isinstance(exc, IndentationError) else "语法"
        raise ValueError(f"第{exc.lineno or 1}行 {category}错误") from None
    except (RecursionError, ValueError, OverflowError):
        raise ValueError("第1行 代码语法无效") from None


def _run_node(tree: ast.Module) -> ast.ClassDef:
    runs = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Run"]
    if len(runs) != 1:
        raise ValueError("需要唯一的 Run 类")
    node = runs[0]
    match node:
        case ast.ClassDef(
            bases=[ast.Name(id="_Record")], keywords=[], decorator_list=[], type_params=[]
        ):
            return node
        case _:
            raise ValueError("Run 必须直接继承 _Record")


def _check_calls(tree: ast.Module, *, tests: bool, helpers: tuple[str, ...] = ()) -> None:
    allowed = _CALLS | _TEST_CALLS if tests else _CALLS
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)} | set(
        helpers
    )
    decorators = (
        {"pytest.fixture", "fixture", "mark.parametrize", "pytest.mark.parametrize"}
        if tests
        else {"model_validator", "field_validator", "classmethod", "staticmethod"}
    )
    for node in ast.walk(tree):
        match node:
            case ast.Import() | ast.ImportFrom() if not tests or node not in tree.body:
                raise ValueError(f"第{node.lineno}行 禁止导入")
            case ast.Name(id=name) if name in _BLOCKED:
                raise ValueError(f"第{node.lineno}行 禁止调用无关接口")
            case ast.Name(id=name) | ast.Attribute(attr=name) | ast.FunctionDef(name=name) if (
                name.startswith("__")
            ):
                raise ValueError(f"第{node.lineno}行 不允许访问特殊名称")
            case ast.FunctionDef():
                for item in node.decorator_list:
                    target = item.func if isinstance(item, ast.Call) else item
                    if ast.unparse(target) not in decorators:
                        raise ValueError(f"第{item.lineno}行 不支持该装饰器")
            case ast.Call(func=ast.Name(id=name)) if tests and name in functions:
                continue
            case ast.Call(func=ast.Name(id=name) | ast.Attribute(attr=name)) if name in allowed:
                continue
            case ast.Call() | ast.Global() | ast.Nonlocal() | ast.Lambda():
                raise ValueError(f"第{node.lineno}行 超出允许的调用范围")


def _check_module(tree: ast.Module) -> None:
    has_case = False
    for node in tree.body:
        match node:
            case ast.Import(names=names) if all(
                n.name in {"pytest", "datetime", "json", "uuid", "copy"} and not n.asname
                for n in names
            ):
                continue
            case ast.ImportFrom(module=str(module), names=names, level=0) if all(
                n.name in _IMPORTS.get(module, set()) and not n.asname for n in names
            ):
                continue
            case ast.FunctionDef(name=name) if not name.startswith("pytest_"):
                has_case |= name.startswith("test_")
            case ast.Expr(value=ast.Constant(value=str())) if node is tree.body[0]:
                continue
            case _:
                raise ValueError("测试模块只允许必要导入和测试函数、辅助函数")
    if not has_case:
        raise ValueError("缺少 test_ 测试函数")
    _check_calls(tree, tests=True)


def _check_field(field: str, existing: set[str]) -> None:
    if not isinstance(field, str) or not field or field.splitlines() != [field]:
        raise ValueError("field 第1行 仅限一行字段声明")
    try:
        tree = _parse(field)
        match tree.body:
            case [
                ast.AnnAssign(
                    target=ast.Name(id=name), annotation=annotation, value=value, simple=1
                )
            ] if name not in existing and not name.startswith(("_", "model_")):
                pass
            case _:
                raise ValueError("第1行 仅限一个新增字段")
        if not isinstance(annotation, ast.Name) or annotation.id not in {
            "str",
            "int",
            "bool",
            "float",
        }:
            raise ValueError("第1行 类型仅限 str、int、bool 或 float")
        match value:
            case ast.Constant():
                pass
            case ast.Call(func=ast.Name(id="Field"), args=args, keywords=keywords):
                if not all(isinstance(arg, ast.Constant) for arg in args) or not all(
                    item.arg not in (None, "default_factory")
                    and isinstance(item.value, ast.Constant)
                    for item in keywords
                ):
                    raise ValueError("第1行 Field 仅限字面量参数，不允许默认工厂")
            case _:
                raise ValueError("第1行 请直接使用常量或 Field")
        _check_calls(tree, tests=False)
    except ValueError as exc:
        raise ValueError(f"field {exc}") from None


def _test_functions(lines: list[str]) -> str:
    if not isinstance(lines, list) or not lines:
        raise ValueError("tests 第1行 缺少代码")
    for number, line in enumerate(lines, 1):
        if not isinstance(line, str) or line.splitlines() not in ([], [line]):
            raise ValueError(f"tests 第{number}行 每项仅限一行")
    code = "\n".join(lines)
    try:
        tree = _parse(code)
        if not tree.body:
            raise ValueError("第1行 缺少代码")
        seen: set[str] = set()
        for stmt in tree.body:
            if (
                not isinstance(stmt, ast.FunctionDef)
                or not stmt.name.startswith("test_")
                or stmt.name in seen
            ):
                raise ValueError(f"第{stmt.lineno}行 仅限独立 test_ 函数")
            seen.add(stmt.name)
        _check_calls(tree, tests=True, helpers=("_payload", "_library", "_evaluate"))
    except ValueError as exc:
        raise ValueError(f"tests {exc}") from None
    return code


def _count_tests(module: str) -> int:
    """GP-002 中每条断言方案对应一个独立测试函数。"""
    return sum(
        isinstance(stmt, ast.FunctionDef) and stmt.name.startswith("test_")
        for stmt in ast.parse(module).body
    )


def _read(root: Path, name: str) -> str:
    return read_snapshot(root / name, _LIMIT).decode("utf-8")


def _section(text: str, start: ast.stmt | ast.expr, end: ast.stmt | ast.expr) -> str:
    return "\n".join(text.splitlines()[start.lineno - 1 : end.end_lineno])


def _definition(text: str, name: str) -> ast.FunctionDef:
    for node in ast.parse(text).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise RuntimeError("公开用例或构造样例缺失")


def _write(path: Path, text: str, expected: str | None) -> None:
    raw = text.encode("utf-8")
    if path.parent.resolve(strict=True) != path.parent or len(raw) > _LIMIT:
        raise RuntimeError("写入目标无效")
    if expected is None:
        with path.open("xb") as created:
            created.write(raw)
        return
    file = NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(file.name)
    try:
        with file:
            file.write(raw)
        if read_snapshot(path, _LIMIT) != expected.encode("utf-8"):
            raise RuntimeError("文件已变更")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class GPWorkspace:
    """一轮评测仅持有同一临时副本，复测和审查始终核对上次写入。"""

    def __init__(self, root: Path, executable: str, guard: Callable[[], None]) -> None:
        self._root = root
        self._guard = guard
        self._executable = executable
        self._check_root()
        self._original = self._current = _read(root, _SOURCE)
        self._public = _read(root, _PUBLIC)
        self._test: str | None = None
        self._task: str | None = None
        self._references: dict[str, str] = {}
        self._initial_sections: dict[str, str] = {}
        self._catalog: str | None = None
        self._check()

    def _check_root(self) -> None:
        self._guard()
        root = self._root
        if (
            evaluation_root() != root
            or root.parent != Path(gettempdir()).resolve()
            or not re.fullmatch(r"JobPilot-swe-[a-f0-9]{32}", root.name)
            or root.is_symlink()
            or root.is_junction()
        ):
            raise RuntimeError("仅允许本次临时评测副本")
        require_repository(root)

    def _check(self) -> None:
        self._check_root()
        path = self._root / _NEW
        if (
            _read(self._root, _SOURCE) != self._current
            or _read(self._root, _PUBLIC) != self._public
            or any(_read(self._root, name) != text for name, text in self._references.items())
            or path.parent.resolve(strict=True) != path.parent
            or (
                os.path.lexists(path)
                if self._test is None
                else _read(self._root, _NEW) != self._test
            )
        ):
            raise RuntimeError("评测文件已变更或测试目标已占用")

    def _limit_material(self, paths: list[str], *, catalog: bool) -> str:
        self._original_run("GP-002")
        if not self._references:
            self._references = {
                path: _read(self._root, path)
                for path in _LIMIT_SYMBOLS
                if path not in (_SOURCE, _PUBLIC)
            }
        sources = {_SOURCE: self._original, _PUBLIC: self._public, **self._references}
        parts = []
        for path in paths:
            if path not in self._initial_sections:
                symbols = parse_symbols(path, sources[path])
                try:
                    items = [symbols[f"{path}:{name}"] for name in _LIMIT_SYMBOLS[path]]
                except KeyError:
                    raise RuntimeError("初版公开符号缺失") from None
                self._initial_sections[path] = "\n".join(
                    f"# {path}:{item.start}\n{item.code}" for item in items
                )
            if catalog:
                parts.append(path + "  " + ", ".join(_LIMIT_SYMBOLS[path]))
            else:
                parts.append(self._initial_sections[path])
        self._check()
        result = "\n".join(parts)
        if len(result.encode()) > 14 * 1024:
            raise RuntimeError("公开资料超出单批字节限制")
        return result

    def limit_catalog(self) -> str:
        """只列出经初版源码核验的候选文件与公开符号。"""
        self._catalog = self._limit_material(list(_LIMIT_SYMBOLS), catalog=True)
        return self._catalog

    def verified_catalog(self) -> str | None:
        """角色重新选材前复核副本，复用目录时不传递上一角色的选择。"""
        if self._catalog is not None:
            self._check()
        return self._catalog

    def read_limit(self, paths: list[str]) -> str:
        """始终按选定文件返回初版符号，返修差异由 diff 单独提供。"""
        if (
            not isinstance(paths, list)
            or not 1 <= len(paths) <= 4
            or not all(isinstance(path, str) and path in _LIMIT_SYMBOLS for path in paths)
            or len(set(paths)) != len(paths)
        ):
            raise ValueError("请选择一到四个不同的候选相对路径")
        return self._limit_material(paths, catalog=False)

    def read_source(self) -> str:
        self._check()
        source = self._current
        body = ast.parse(source).body
        question = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == "Question")
        chinese = next(
            n for n in question.body if isinstance(n, ast.FunctionDef) and n.name == "_chinese"
        )
        result = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == "Result")
        parts = [
            f"# {_SOURCE}:{body[1].lineno}",
            _section(source, body[1], chinese),
            "# 略去关键词分组校验和 Dataset、Library",
            f"# {_SOURCE}:{result.lineno}",
            _section(source, result, _definition(source, "score_answer")),
        ]
        for file, target in (
            ("workbench/monitor/quiz_eval.py", "Run"),
            ("workbench/monitor/backend/quiz_store.py", "Run.model_validate_json"),
        ):
            text = _read(self._root, file)
            call = next(
                n
                for n in ast.walk(ast.parse(text))
                if isinstance(n, ast.Call) and ast.unparse(n.func) == target
            )
            parts.extend((f"# {file}:{call.lineno}", _section(text, call, call)))
        self._check()
        return "\n".join(parts)

    def read_tests(self) -> str:
        self._check()
        sample = _read(self._root, _SAMPLE)
        public = _definition(self._public, _CASE)
        parts = [
            f"# pytest {', '.join(_TARGETS)} (公开用例行 {public.lineno})",
            "from collections.abc import Callable",
            "from uuid import uuid4",
            f"from {_MODULE} import Dataset, Library, Question, Result, Run",
        ]
        for name in ("_library", "_evaluate"):
            node = _definition(sample, name)
            parts.extend((f"# {_SAMPLE}:{node.lineno}", _section(sample, node, node)))
        parts.append(
            "# 示例调用（放在测试函数内）: run = _evaluate(_library().banks[0], 1, [].append)"
        )
        self._check()
        return "\n".join(parts)

    def _original_run(self, task: str) -> ast.ClassDef:
        self._check()
        if self._task is not None and self._task != task:
            raise RuntimeError("同一评测副本不能混用题目")
        self._task = task
        return _run_node(ast.parse(self._original))

    def apply_additions(self, field: str, tests: list[str]) -> None:
        """按初版 AST 在原字段后插入一行，重交时替换上次的增量。"""
        run = self._original_run("GP-001")
        declarations = [node for node in run.body if isinstance(node, ast.AnnAssign)]
        if not declarations:
            raise RuntimeError("原始字段位置无效")
        names = {node.target.id for node in declarations if isinstance(node.target, ast.Name)}
        _check_field(field, names)
        last = declarations[-1]
        lines = self._original.splitlines(keepends=True)
        pos = last.end_lineno or last.lineno
        newline = "\r\n" if lines[pos - 1].endswith("\r\n") else "\n"
        lines.insert(pos, " " * last.col_offset + field + newline)
        self._apply("".join(lines), tests)

    def apply_limit_patch(self, path: str, before: str, after: str, tests: list[str]) -> None:
        """接收完整的初版与新版声明，模型不能改动其他内容。"""
        if (
            path != _SOURCE
            or not isinstance(before, str)
            or not isinstance(after, str)
            or before.strip(" \t") != _SDK_DECLARATION
        ):
            raise ValueError("路径或初版声明不符")
        pattern = re.escape(_SDK_DECLARATION).replace("40", r"([1-9][0-9]{0,2})")
        match = re.fullmatch(pattern, after.strip(" \t"))
        if not match or match[1] == "40":
            raise ValueError("仅允许修改原声明的 max_length 整数")
        self.apply_limit(int(match[1]), tests)

    def apply_limit(self, max_length: int, tests: list[str]) -> None:
        """仅替换初版 Run.sdk_version 中已核实的上限整数。"""
        run = self._original_run("GP-002")
        if type(max_length) is not int or not 1 <= max_length <= 256:
            raise ValueError("max_length 仅限 1 到 256 的整数")
        expected = ast.parse(_SDK_DECLARATION).body[0]
        targets = [
            node
            for node in ast.walk(run)
            if isinstance(node, ast.Name)
            and node.id == "sdk_version"
            and isinstance(node.ctx, ast.Store)
        ]
        declaration = next(
            (
                node
                for node in run.body
                if isinstance(node, ast.AnnAssign) and ast.dump(node) == ast.dump(expected)
            ),
            None,
        )
        if (
            len(targets) != 1
            or declaration is None
            or not isinstance(declaration.value, ast.Call)
            or ast.get_source_segment(self._original, declaration) != _SDK_DECLARATION
        ):
            raise RuntimeError("原始 sdk_version 声明不符")
        limit = declaration.value.keywords[1].value
        if ast.get_source_segment(self._original, limit) != "40":
            raise RuntimeError("原始 sdk_version 上限位置无效")
        # AST 列号按 UTF-8 字节计，按原始偏移替换，保留全部其他字节及行尾。
        lines = self._original.encode().splitlines(keepends=True)
        line = lines[limit.lineno - 1]
        lines[limit.lineno - 1] = (
            line[: limit.col_offset] + str(max_length).encode() + line[limit.end_col_offset :]
        )
        self._apply(b"".join(lines).decode(), tests)

    def _test_module(self, tests: list[str]) -> str:
        cases = _test_functions(tests)
        fixture = "import pytest\nfrom pydantic import ValidationError\n" + self.read_tests()
        test_module = f"{fixture}\n{_PAYLOAD}\n{cases}\n"
        _check_module(_parse(test_module))
        return test_module

    def _apply(self, source: str, tests: list[str]) -> None:
        test_module = self._test_module(tests)
        _parse(source)
        self._check()
        _write(self._root / _NEW, test_module, self._test)
        self._test = test_module
        self._check()
        _write(self._root / _SOURCE, source, self._current)
        self._current = source
        self._check()

    def verify(self) -> str:
        return self._verify()

    def verify_limit(self, tests: list[str]) -> str:
        """同一沙箱同时核实开发用例、原回归与独立用例，不覆盖交付文件。"""
        self._check()
        if self._task != "GP-002" or self._test is None:
            raise RuntimeError("缺少 GP-002 开发补丁")
        probe = self._test_module(tests)
        path = self._root / _PROBE
        _write(path, probe, None)
        created = path.lstat()
        try:
            if _read(self._root, _PROBE) != probe:
                raise RuntimeError("独立测试文件已变更")
            return self._verify(probe)
        finally:
            # 取消时仍清理本轮独占创建的文件，不能删除外部改动。
            if _read(self._root, _PROBE) != probe or not os.path.samestat(created, path.lstat()):
                raise RuntimeError("独立测试文件已变更")
            path.unlink()

    def _verify(self, probe: str | None = None) -> str:
        self._check()
        if self._test is None:
            raise RuntimeError("尚无测试")
        targets = (*_TARGETS, _PROBE) if probe is not None else _TARGETS
        reply = agent_tools.call_tool(
            self._executable,
            self._root,
            True,
            "run_tests",
            {"path": list(targets)},
            guard=self._guard,
        )
        self._check()
        try:
            body = decode_reply("run_tests", reply)
        except ValueError:
            raise RuntimeError("测试回执无效") from None
        if not body.truncated:
            prefix = ", ".join(targets) + ": "
            if body.status == "ok" and body.text.startswith(prefix):
                passed = re.fullmatch(r"([1-9]\d{0,5}) passed", body.text[len(prefix) :])
                if passed and int(passed[1]) >= len(targets):
                    if self._task == "GP-002":
                        expected = _count_tests(self._test) + 1 + _count_tests(probe or "")
                        if int(passed[1]) != expected:
                            raise RuntimeError("沙箱通过用例数与独立函数计数不符")
                    return body.text
            if (
                body.error == "check_failed"
                and body.exit_code == 1
                and re.search(r"\b[1-9]\d* failed\b", body.text.partition("\n")[0])
            ):
                if self._task == "GP-002" and not re.fullmatch(
                    r"[1-9]\d* failed(?:, [1-9]\d* passed)?", body.text.partition("\n")[0]
                ):
                    raise RuntimeError("沙箱未能确认完整测试结果")
                summary, _, details = body.text.partition("\n")
                if details:
                    try:
                        nodes, _ = split_test_failure(details)
                    except ValueError:
                        raise RuntimeError("沙箱未能确认完整测试结果") from None
                    # GP 的边界辅助只接收节点，不接受诊断提示。
                    raise GPTestFailure("\n".join([summary, *nodes]))
                raise GPTestFailure(summary)
        raise RuntimeError("沙箱未能确认完整测试结果")

    def diff(self) -> str:
        self._check()
        if self._test is None:
            raise RuntimeError("尚无改动")
        diff = "".join(
            line
            for path, before, after in (
                (_SOURCE, self._original, self._current),
                (_NEW, "", self._test),
            )
            for line in unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                f"a/{path}" if before else "/dev/null",
                f"b/{path}",
            )
        )
        self._check()
        return diff
