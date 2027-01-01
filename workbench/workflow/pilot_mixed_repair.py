"""原宿主核实混合初审后的返修依据。只解析已签收的原件，不修改审查状态。"""

import ast
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

from pydantic import Field, StrictBool, TypeAdapter

from workbench.agents.pilot_scenarios import Digest, PilotAssertion
from workbench.agents.pilot_tester import PilotTestResult
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.check_tools import is_test_target

from . import pilot_developer as developer
from .confirm_delivery import _git_commit
from .pilot_acceptance import _bindings
from .pilot_review import (
    PilotAuditDefect,
    PilotReviewRun,
    _get_review,
    _verify_candidate,
    mixed_review_defect,
    review_supplements,
)
from .pilot_review_detail import ReviewBlockDetail
from .pilot_scenarios import _FRONTEND_TEST, _hash, _read_plan
from .pilot_submissions import requires_scenarios
from .pilot_supplement import CoverageReview, _Record, coverage_assertions
from .pilot_test_checks import _stored_check_manifest, verify_result_budget
from .pilot_tester import _DIFF, _RESULTS, _TREE, PilotTesterSnapshot, _read_progress
from .task_store import TaskConflictError


class MixedVerification(_Record):
    """宿主确认的整份混合结论和每个缺测场景，同号调用另由返修登记绑定。"""

    originals_verified: StrictBool
    detail: ReviewBlockDetail
    coverage: CoverageReview
    # 与 coverage.gaps 同序。无此字段的原件只可回查，不能用于新签收。
    pins: tuple[Digest, ...] = Field(default=(), max_length=32, exclude_if=lambda v: not v)


class PilotMixedRepair(_Record):
    verification: MixedVerification
    assertions: tuple[PilotAssertion, ...] = Field(min_length=1, max_length=32)
    matrix_digest: Digest
    check_manifest: Digest
    budget_digest: Digest

    @property
    def has_pins(self) -> bool:
        return len(self.verification.pins) == len(self.assertions)

    @property
    def defect_ids(self) -> tuple[str, ...]:
        count = sum(item.path is not None for item in self.verification.detail.mixed)
        return tuple(f"D{i + 1}" for i in range(count))

    @property
    def code_paths(self) -> frozenset[str]:
        return frozenset(i.path for i in self.verification.detail.mixed if i.path)

    @property
    def test_paths(self) -> frozenset[str]:
        return frozenset(a.test.partition("::")[0] for a in self.assertions)

    def obligations(self) -> dict[str, object]:
        """同一定位涉及多项时逐条编号，缺测按场景保留，不发送宿主引用或摘要。"""
        return {
            "defects": [
                {
                    "defect_id": key,
                    "criterion": item.criterion,
                    "path": item.path,
                    "summary": item.summary,
                }
                for key, item in zip(
                    self.defect_ids,
                    (i for i in self.verification.detail.mixed if i.path),
                    strict=True,
                )
            ],
            "missing_tests": [
                {
                    "criterion": gap.criterion,
                    "scenario": gap.scenario,
                    "check_id": assertion.check_id,
                    "test": assertion.test,
                }
                for gap, assertion in zip(
                    self.verification.coverage.gaps, self.assertions, strict=True
                )
            ],
        }


def read_mixed_repair(payload: str | None) -> PilotMixedRepair | None:
    if payload is None:
        return None
    parse_unique_json(payload)
    return PilotMixedRepair.model_validate_json(payload)


def bind_mixed_repair(
    db: sqlite3.Connection,
    test: PilotTesterSnapshot,
    audit: PilotReviewRun,
    verification: MixedVerification,
    reported: str,
    allowed: str,
    *,
    archived: bool = False,
) -> tuple[PilotAuditDefect, PilotMixedRepair]:
    """认领前核对当前候选，认领后只核对归档、对应原审查与原独测进度。"""
    from .pilot_codex import is_codex_candidate

    run = test.run
    task = run.task_id
    verification = MixedVerification.model_validate(verification)
    if not verification.originals_verified:
        raise PermissionError("须由原宿主逐项核实混合审查原件")
    latest = _get_review(db, task, test_call_id=run.call_id if archived else None)
    if (
        not latest
        or latest.run != audit
        or latest.state != "blocked"
        or latest.retry_of
        or latest.block_detail != verification.detail
        or audit.developer_call_id != run.developer_call_id
        or audit.test_call_id != run.call_id
        or audit.candidate_tree != run.candidate_tree
        or test.state != "passed"
        or not test.results
        or not requires_scenarios(db, task)
        or is_codex_candidate(db, task)
    ):
        raise TaskConflictError("须核实同候选上仍受阻的混合初审和原独测")
    review_supplements(db, audit)
    mapping = _bindings(db, task, run.check_ids)
    paths = developer._PATHS.validate_json(reported, strict=True)
    defect = mixed_review_defect(verification.detail, tuple(mapping), paths)
    items = verification.detail.mixed
    missing = {i.criterion for i in items if i.reason == "missing_test"}
    gaps = verification.coverage.gaps
    if (
        any(i.reason not in ("failed", "passed", "missing_test") for i in items)
        or {g.criterion for g in gaps} != missing
        or len({(g.criterion, g.scenario) for g in gaps}) != len(gaps)
        or any(g.action != "change_test" for g in gaps)
    ):
        raise TaskConflictError("除已定位缺陷外只允许逐项核实的纯缺测")
    matrix, _, targets = _read_plan(db, task)
    assertions = coverage_assertions(db, task, gaps)
    manifest = _stored_check_manifest(db, task)
    progress: tuple[bytes, tuple[PilotTestResult, ...] | None] | None
    if archived:
        row = db.execute(
            "SELECT budget,results FROM pilot_test_progress WHERE task_id=? "
            "AND developer_call_id=? AND call_id=? AND candidate_tree=?",
            (task, run.developer_call_id, run.call_id, run.candidate_tree),
        ).fetchone()
        progress = (row[0], _RESULTS.validate_json(row[1], strict=True)) if row and row[1] else None
        verify_result_budget(db, run, test.results, progress)
    else:
        _verify_candidate(db, audit)
        progress = _read_progress(db, run)
    if (
        not matrix
        or not manifest
        or not progress
        or progress[1] != test.results
        or any(a.check_id not in mapping[a.criterion] for a in assertions)
    ):
        raise TaskConflictError("无法核对混合审查的原场景、清单和逐项证据")
    plan = PilotMixedRepair(
        verification=verification,
        assertions=assertions,
        matrix_digest=matrix.hex(),
        check_manifest=manifest[0].hex(),
        budget_digest=progress[0].hex(),
    )
    allowed_paths = developer._PATHS.validate_json(allowed, strict=True)
    tests = {a.test.partition("::")[0] for target in targets for a in target.checks}
    if (
        plan.code_paths & tests
        or any(is_test_target(p) or _FRONTEND_TEST.fullmatch(p) for p in plan.code_paths)
        or not (plan.test_paths | plan.code_paths) <= set(allowed_paths)
    ):
        raise TaskConflictError("须分别定位原授权内的缺陷和获批测试文件")
    if not archived:
        developer._checked_launch_paths(tuple(plan.test_paths))
    return defect, plan


def _test_overrides(body: list[ast.stmt]) -> set[str]:
    """只认普通测试。保留显式赋值的定位，不执行收集开关、标记或构造器。"""
    names: set[str] = set()
    for item in body:
        if isinstance(item, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            # 解包和链式赋值也会改写收集开关。只取写入目标，不把右侧读取当作赋值。
            names.update(
                ast.unparse(node)
                for node in ast.walk(item)
                if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Store)
            )
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in (
            "__init__",
            "__new__",
        ):
            names.add(item.name)
    return names


def _python_assertions(source: str, selector: str) -> set[str]:
    """仅认 pytest 实际选择的测试体内的直接断言。消息和源码位置不参与比较。"""
    module = ast.parse(source)
    result: set[str] = set()
    overrides = _test_overrides(module.body)

    def collect(body: list[ast.stmt], assigned: set[str], prefix: str = "") -> None:
        if assigned & {"__test__", "pytestmark"} or (prefix and assigned & {"__init__", "__new__"}):
            return
        names: set[str] = set()
        for item in body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(item, ast.ClassDef):
                if prefix or not item.name.startswith("Test"):
                    continue
            elif not item.name.startswith("test"):
                continue
            if item.name in names:
                raise TaskConflictError("同名测试覆盖，无法核实场景断言")
            names.add(item.name)
            qualified = (prefix + item.name).replace("::", ".")
            if item.decorator_list or any(
                item.name + suffix in assigned or qualified + suffix in overrides
                for suffix in ("", ".__test__", ".pytestmark")
            ):
                continue
            if isinstance(item, ast.ClassDef):
                if not item.bases and not item.keywords:
                    collect(item.body, _test_overrides(item.body), item.name + "::")
            elif not selector or selector in (prefix + item.name, prefix.removesuffix("::")):
                for statement in item.body:
                    if isinstance(statement, (ast.Return, ast.Raise)):
                        break
                    if isinstance(statement, ast.Assert):
                        result.add(_hash(ast.dump(statement.test)))

    collect(module.body, overrides)
    return result


# 与 retrieval/typescript.py 使用同一宿主编译器。索引只返回符号，签收需要断言参数。
_NODE_ASSERTIONS = """
const ts = require(process.argv[1])
const source = ts.createSourceFile('case.test.ts', require('node:fs').readFileSync(0, 'utf8'),
  ts.ScriptTarget.Latest, true)
if (source.parseDiagnostics.length) process.exit(1)
const printer = ts.createPrinter({removeComments: true})
const args = new Map([['ok', 1], ['equal', 2], ['notEqual', 2], ['strictEqual', 2],
  ['notStrictEqual', 2], ['deepEqual', 2], ['deepStrictEqual', 2], ['match', 2]])
const result = []
function render(expr) {
  while (ts.isParenthesizedExpression(expr)) expr = expr.expression
  return printer.printNode(ts.EmitHint.Expression, expr, source)
}
for (const stmt of source.statements) {
  if (!ts.isExpressionStatement(stmt) || !ts.isCallExpression(stmt.expression)) continue
  const call = stmt.expression
  if (call.expression.getText() !== 'test' || call.arguments.length !== 2) continue
  const fn = call.arguments[1]
  if (!(ts.isArrowFunction(fn) || ts.isFunctionExpression(fn)) || !ts.isBlock(fn.body)) continue
  for (const line of fn.body.statements) {
    if (ts.isReturnStatement(line) || ts.isThrowStatement(line)) break
    if (!ts.isExpressionStatement(line) || !ts.isCallExpression(line.expression)) continue
    const expr = line.expression
    if (!ts.isPropertyAccessExpression(expr.expression)) continue
    const {expression: owner, name} = expr.expression
    const count = args.get(name.text)
    if (owner.getText() === 'assert' && count && expr.arguments.length >= count) {
      result.push(JSON.stringify([name.text, ...expr.arguments.slice(0, count).map(render)]))
    }
  }
}
process.stdout.write(JSON.stringify(result))
"""
_STRINGS = TypeAdapter(list[str])


def _node_assertions(source: str) -> set[str]:
    """仅在宿主内存源码上做语法分析，不加载或执行候选文件。"""
    root = Path(__file__).resolve().parents[2]
    compiler = root / "workbench/monitor/frontend/node_modules/typescript/lib/typescript.js"
    node = shutil.which("node")
    if not node or compiler.resolve(strict=True) != compiler:
        raise TaskConflictError("缺少可核实的场景断言解析器")
    executable = Path(node).resolve(strict=True)
    if executable.is_relative_to(root) or executable.is_relative_to(developer._ROOT):
        raise TaskConflictError("场景断言不使用工作区内的 Node")
    result = subprocess.run(
        [str(executable), "--input-type=commonjs", "-e", _NODE_ASSERTIONS, str(compiler)],
        input=source.encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=compiler.parent,
        env={k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ},
        timeout=12,
        check=True,
    )
    return {_hash(value) for value in _STRINGS.validate_json(result.stdout, strict=True)}


def _test_source(tree: str, path: str) -> str:
    """只读已核实 Git 树。区分新建文件与读取失败，禁止从工作目录推测内容。"""
    root = developer._ROOT
    tree = _TREE.validate_python(tree)
    listing = _git_commit("--literal-pathspecs", "ls-tree", "-z", tree, "--", path, root=root)
    if listing.returncode:
        raise TaskConflictError("无法核对场景断言文件")
    if not listing.stdout:
        return ""
    if not listing.stdout.startswith((b"100644 blob ", b"100755 blob ")):
        raise TaskConflictError("场景断言须来自普通测试文件")
    blob = _git_commit("cat-file", "blob", f"{tree}:{path}", root=root)
    if blob.returncode:
        raise TaskConflictError("无法读取场景断言原件")
    return blob.stdout.decode("utf-8-sig")


def _assertion_hashes(source: str, test: str) -> set[str]:
    path, _, selector = test.partition("::")
    try:
        if _FRONTEND_TEST.fullmatch(path):
            return _node_assertions(source)
        return _python_assertions(source, selector)
    except (SyntaxError, ValueError, RecursionError, OSError, subprocess.SubprocessError):
        raise TaskConflictError("测试源码无法解析，不能核实场景断言") from None


def pin_mixed_assertions(
    plan: PilotMixedRepair, tree: str, expected: dict[tuple[str, str], str]
) -> PilotMixedRepair:
    """在询问 Pilot 前按原场景冻结宿主认可的可执行断言，原文不入库。"""
    gaps = plan.verification.coverage.gaps
    keys = [(g.criterion, g.scenario) for g in gaps]
    if not isinstance(expected, dict) or set(expected) != set(keys):
        raise TaskConflictError("须按原验收项和缺测场景逐项提供场景断言")
    previous: dict[str, set[str]] = {}
    pins: list[str] = []
    for key, target in zip(keys, plan.assertions, strict=True):
        path = target.test.partition("::")[0]
        statement = expected[key]
        if not isinstance(statement, str) or not statement.strip() or len(statement) > 4096:
            raise TaskConflictError("缺少有效的场景断言")
        if _FRONTEND_TEST.fullmatch(path):
            approved = _assertion_hashes("test('pin', () => {\n" + statement + "\n})", path)
            if len(approved) != 1:
                raise TaskConflictError("每项缺测须核准一个场景断言")
            pin = approved.pop()
        else:
            try:
                body = ast.parse(statement.strip()).body
            except (SyntaxError, ValueError, RecursionError):
                raise TaskConflictError("场景断言无法解析") from None
            if (
                len(body) != 1
                or not isinstance(body[0], ast.Assert)
                or isinstance(body[0].test, ast.Constant)
            ):
                raise TaskConflictError("每项缺测须核准一个场景断言")
            pin = _hash(ast.dump(body[0].test))
        if path not in previous:
            previous[path] = _assertion_hashes(_test_source(tree, path), path)
        if pin in previous[path]:
            raise TaskConflictError("不能复用同文件已有或重复的场景断言")
        previous[path].add(pin)
        pins.append(pin)
    verification = plan.verification.model_copy(update={"pins": tuple(pins)})
    return plan.model_copy(update={"verification": verification})


def verify_mixed_changes(
    plan: PilotMixedRepair, before: str, after: str, changed: frozenset[str]
) -> None:
    """按受审树核实每个定位文件的内容变化。断言语义由独测与复审判断。"""
    required = plan.code_paths | plan.test_paths
    if not required <= changed:
        raise TaskConflictError("混合返修须同时修订全部缺陷和对应的测试文件")
    diff = _git_commit(
        "--literal-pathspecs",
        *_DIFF,
        "--diff-filter=AM",
        "--numstat",
        "-z",
        _TREE.validate_python(before),
        _TREE.validate_python(after),
        "--",
        *sorted(required),
        root=developer._ROOT,
    )
    if diff.returncode:
        raise TaskConflictError("无法核实混合返修内容")
    touched = set()
    for raw in diff.stdout.split(b"\0"):
        if not raw:
            continue
        added, removed, path = raw.decode().split("\t", 2)
        file = developer._ROOT / path
        if (
            added.isdigit()
            and removed.isdigit()
            and (int(added) or path in plan.code_paths and int(removed))
            and file.is_file()
            and file.stat().st_size
        ):
            touched.add(path)
    if touched != required:
        raise TaskConflictError("不能以删测、空文件或仅权限变化代替修复和补测")
    # 原树已在登记时排除旧断言，摘要和受审树均由同一份返修登记保护。
    observed: dict[str, set[str]] = {}
    pins = plan.verification.pins
    if not plan.has_pins:
        raise TaskConflictError("缺少逐项核准的场景断言")
    for target, pin in zip(plan.assertions, pins, strict=True):
        if target.test not in observed:
            path = target.test.partition("::")[0]
            observed[target.test] = _assertion_hashes(_test_source(after, path), target.test)
            original = _assertion_hashes(_test_source(before, path), target.test)
            if not original <= observed[target.test]:
                raise TaskConflictError("补测不能移除获批测试目标已有的场景断言")
        if pin not in observed[target.test]:
            raise TaskConflictError("未在获批测试目标中补齐核准的场景断言")
