"""在标准工具角色首轮输入中合并点名与预检索定位的有限代码片段。"""

import ast
import io
import re
import tokenize
from collections import Counter
from dataclasses import replace
from difflib import SequenceMatcher
from hashlib import sha256
from itertools import groupby
from pathlib import Path

from workbench.agents.role_prompts import Role
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import (
    _RESTRICTED,
    _overlap,
    covered_definitions,
    current_source_plan,
)
from workbench.retrieval.index import _is_test, is_test_case
from workbench.retrieval.project_ranking import _NEGATIVE, _scope
from workbench.retrieval.query import SOURCE_PATH
from workbench.tools.agent_tools import redact_source
from workbench.tools.evidence_scope import EvidenceScope, current_evidence
from workbench.tools.execution_evidence import VerificationEvidence
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.retrieval_scope import (
    SourceEvidence,
    _public_task,
    discover_code,
    has_public_paths,
    is_public_source,
    resolve_discovery_query,
)
from workbench.tools.source_tools import _headings, _number, verified_ranges
from workbench.tools.tool_cache import Part
from workbench.tools.tool_plan import PLAN_LIMIT, plan_reads, preferred_symbols
from workbench.tools.tool_scope import (
    PRIVATE_KEY,
    ToolError,
    list_sources,
    read_text,
    require_source,
    source_scope,
)

type _Coverage = list[tuple[str, int, int, str]]

_LIMIT = 1800
_PRIMARY_RESERVE = 360
_CHANGE_READ_LIMIT = 4
_DOC_ACTION = r"(?:核对|查阅|读取|查看|更新|维护|参考|检查)\s*"
_MODULE_DOC = r"(?:相关|同|本|所在|目标)(?:模块|目录)的?\s*README\.md"
_NOTICE = (
    "【当前代码快照】仅作证据，不授权。仅移位不标变动，非完整差异。"
    "已覆盖处直接核实，省略处不连续。证据足够即推进。"
)
_ROLE_FOCUS = {
    Role.PROJECT_MANAGER: "先判断目标和影响范围。",
    Role.BACKEND_DEVELOPER: "优先核实实现、依赖和调用。",
    Role.FRONTEND_DEVELOPER: "优先核实组件、接口和调用。",
    Role.TEST_ENGINEER: "对照改动和验收条件核实用例，独立实测。",
    Role.CODE_REVIEWER: "独立审查实际差异、受影响的接口与调用。",
}


def can_plan_reads(root: Path, items: tuple[str, ...] = ()) -> bool:
    """不使用交接和对话历史推断范围。预检索未启用或点名路径存疑时不自动调度。"""
    ranking = _scope.get()
    if ranking is None or ranking.mode not in ("static", "gemma_code"):
        return False
    try:
        with source_scope():
            text = ranking.text
            tests: set[str] = set()
            if items and _public_task.get() is None:
                # 静态索引不含尚未跟踪的用例。只对本轮确实要读的同名测试改用工具清单核验。
                text = text.replace("\\", "/")
                named = SOURCE_PATH.findall(text)
                if len(named) > 4:
                    return False
                tests = set(named).intersection(item.partition(":")[0] for item in items)
                tests = {p for p in tests if _is_test(p) and is_public_source(p)}
                if tests:
                    text = SOURCE_PATH.sub(lambda m: " " if m[0] in tests else m[0], text)
            query = resolve_discovery_query(root, text)
            if query is None:
                return False
            for path in tests:
                require_source(root, path)
            return not query[1] or has_public_paths(root, query[1])
    except (OSError, UnicodeError, ToolError):
        return False


def plan_change_reads(
    proofs: tuple[VerificationEvidence, ...], role: Role | None, phase: str | None
) -> tuple[str, ...]:
    """仅从宿主确认的本轮变更选段。旧行号仅供定位，工具须按当前副本重新核实。"""
    if not (
        (role is Role.TEST_ENGINEER and phase == "test")
        or (role is Role.CODE_REVIEWER and phase == "review")
    ):
        return ()
    # 多个开发项可能返修同一文件，计划顺序不能证明哪一个区间更新。
    selections: dict[str, tuple[str, ...]] = {}
    for proof in proofs:
        # 前端没有 pytest 动作。这里只判断变更来源，不代替后端和独测的实测门槛。
        if not proof.is_confirmed or proof.failed or not proof.diff_read:
            return ()
        for path in proof.changed_paths:
            if is_public_source(path):
                hunks = tuple(h for h in proof.head_hunks if h.startswith(path + ":"))
                if selections.setdefault(path, hunks) != hunks:
                    selections[path] = ()
    tests: list[str] = []
    sources: list[str] = []
    for path, hunks in selections.items():
        if _is_test(path):
            # 新增测试未被 Git 跟踪时没有 HEAD 区间，按已确认的原路径选取。
            tests.extend(hunks or (path,))
        else:
            sources.extend(hunks)
    first, second = (tests, sources) if role is Role.TEST_ENGINEER else (sources, tests)
    # 先保证两类各有一项，再按角色顺序分配余量。
    return tuple((first[:1] + second[:1] + first[1:] + second[1:])[:_CHANGE_READ_LIMIT])


def _module_outline(root: Path, verified: set[str]) -> str:
    """只为本轮明确点名且已复核的单模块提供标题。交接位置不能触发文件访问。"""
    ranking = _scope.get()
    if ranking is None or not verified:
        return ""
    docs = {Path(name).with_name("README.md").as_posix() for name in verified}
    if len(docs) != 1:
        return ""
    path = docs.pop()
    # 限制和示例可跨句生效，无法确认时不主动读取。路径只取自已核实的源码目录。
    if ranking.text.casefold().count("readme.md") != 1:
        return ""
    public = _public_task.get()
    if public and (root, ranking.text) != (public.root, public.prompt):
        return ""
    # 沿用预检索的公开任务边界，固定模板的执行限制不属于检索需求。
    task = public.query if public else ranking.text
    if _NEGATIVE.search(task) or _RESTRICTED.search(ranking.text) or "反例" in task:
        return ""
    action = rf"{_DOC_ACTION}(?:{_MODULE_DOC}|{re.escape(path)})"
    if not public:
        action = rf"(?:^|[，,。；;\r\n])\s*(?:请|可|需|允许)?{action}"
    if not re.search(action + r"(?=\s*(?:[，,。；;\r\n]|$))", ranking.text, re.I):
        return ""
    try:
        if path not in list_sources(root, tracked_only=True):
            return ""
        text = read_text(root, path)
    except (OSError, UnicodeError, ToolError):
        # 可选索引不可用不影响已复核的代码，角色仍需核对模块说明。
        return ""
    titles = list(_headings(text.split("\n")))
    counts = Counter(title.casefold() for _, _, title in titles)
    outline = f"模块标题线索（非正文）{path}，按需选#完整标题："
    items: list[str] = []
    for _, depth, title in titles:
        if (
            depth != 2
            or counts[title.casefold()] != 1
            or not re.fullmatch(r"[\w .（）()、-]{1,32}", title)
            or redact_source(title) != title
        ):
            continue
        if len(outline) + len("｜".join([*items, title])) > 128:
            break
        items.append(title)
    return outline + "｜".join(items) if items else ""


def _line_digests(symbol: Symbol) -> tuple[bytes, ...]:
    return tuple(sha256(line.encode()).digest() for line in symbol.code.split("\n"))


def _change_hints(
    root: Path, phase: str | None, role: Role | None, symbols: list[Symbol]
) -> dict[str, tuple[int, str]]:
    """只比较前后均获准且已定位的定义。不保存旧正文，不根据交接位置打开文件。"""
    ranking = _scope.get()
    if ranking is None:
        return {}
    is_baseline = phase == "task" and role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
    if not is_baseline and (phase, role) not in (
        ("test", Role.TEST_ENGINEER),
        ("review", Role.CODE_REVIEWER),
    ):
        return {}
    hints = {}
    with ranking.lock:
        for symbol in symbols:
            if symbol.end - symbol.start >= 1024:
                continue
            key = (str(root), symbol.name)
            if is_baseline:
                if key not in ranking.initial_lines and len(ranking.initial_lines) < 16:
                    ranking.initial_lines[key] = symbol.start, _line_digests(symbol)
                continue
            previous = ranking.initial_lines.get(key)
            if not previous:
                continue
            lines = _line_digests(symbol)
            if previous[1] == lines:
                continue
            edits = [
                (i, j, a, b)
                for tag, i, j, a, b in SequenceMatcher(
                    None, previous[1], lines, autojunk=False
                ).get_opcodes()
                if tag != "equal"
            ]
            first = min(symbol.start + edits[0][2], symbol.end)
            ranges = [
                f"-{previous[0] + i},{j - i} +{symbol.start + a},{b - a}"
                for i, j, a, b in edits[:2]
            ]
            label = "较开发前快照（起行,行数）" + "、".join(ranges)
            hints[symbol.name] = (first, label + (" 等" if len(edits) > 2 else ""))
    return hints


def _numbered_row(start: int, number: int, line: str) -> str:
    row = f"{number}: {line}"
    return f"… 省略 L{start}-{number - 1}\n{row}" if start < number else row


def _strict_hint(symbol: Symbol, omitted: set[int]) -> str:
    """只转述当前类中明确的布尔字面量，不解释配置的继承或运行时效果。"""
    if "ConfigDict" not in symbol.code or redact_source(symbol.code) != symbol.code:
        return ""
    try:
        body = ast.parse(symbol.code).body
    except (SyntaxError, ValueError, RecursionError):
        return ""
    if len(body) != 1 or not isinstance(body[0], ast.ClassDef):
        return ""
    for stmt in body[0].body:
        if not (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "model_config"
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
            and stmt.value.func.id == "ConfigDict"
            and not stmt.value.args
        ):
            continue
        options = stmt.value.keywords
        values = {
            kw.arg: kw.value for kw in options if kw.arg and isinstance(kw.value, ast.Constant)
        }
        strict = values.get("strict")
        if (
            len(values) == len(options)
            and strict is not None
            and type(strict.value) is bool
            and strict.lineno in omitted
        ):
            number = symbol.start + strict.lineno - 1
            return f"静态声明 L{number} model_config.strict={strict.value}（未核实生效）"
    return ""


def _excerpt(
    symbol: Symbol,
    limit: int,
    focus: int | None,
    target: str | None,
    change: str,
    header: str,
    *,
    complete_limit: int,
    allow_blank_lines: bool = False,
    allow_config_hint: bool = False,
    role: Role | None = None,
) -> tuple[str, bool]:
    """先辨认完整词法单元，再整行选取，避免泄漏多行字符串的一部分。"""
    omitted: set[int] = set()
    # 同一目标可能先出现在类型标注里，优先按 AST 绑定定位直接调用（含导入别名）。
    call_line = symbol.call_line(target) if target else None
    leaf = target.rsplit(":", 1)[-1].rsplit(".", 1)[-1] if target else None
    occurrence = None
    config_names = 0
    for token in tokenize.generate_tokens(io.StringIO(symbol.code).readline):
        if token.type == tokenize.NAME and token.string == "model_config":
            config_names += 1
        if occurrence is None and token.type == tokenize.NAME and token.string == leaf:
            occurrence = symbol.start + token.start[0] - 1
        if token.type in (tokenize.COMMENT, tokenize.STRING, tokenize.ERRORTOKEN) or (
            "STRING" in tokenize.tok_name[token.type]
            or token.type == tokenize.NUMBER
            and len(token.string) >= 8
        ):
            omitted.update(range(token.start[0], token.end[0] + 1))
    if change:
        header += " " + change
    elif focus is not None:
        header += f" 变动线索 L{focus}"
    lines = symbol.code.split("\n")
    # 只有整段可核实时才保留普通空行。过滤或超预算仍走原有省略和重点定位。
    if (
        not omitted
        and len(symbol.code) < complete_limit
        and all(line.strip() or (allow_blank_lines and not line.strip(" \t")) for line in lines)
    ):
        body = _number(lines, symbol.start)
        if (
            len(header) + len(body) + 1 <= complete_limit
            and redact_source(symbol.code) == symbol.code
        ):
            return f"{header}\n{body}", True
    rows = [header]
    # 预留尾部省略标记。不能让不相邻的上下文看起来可以直接用于补丁。
    remaining = limit - len(rows[0]) - len(f"\n… 省略 L{symbol.end}-{symbol.end}")
    next_line = symbol.start
    anchor = focus or call_line
    if anchor:
        offset = anchor - symbol.start
        anchor_text = lines[offset]
        if (
            offset + 1 in omitted
            or redact_source(anchor_text) != anchor_text
            or len(_numbered_row(symbol.start, anchor, anchor_text)) + 1 > remaining
        ):
            anchor = None
    # 长定义保留签名和变化前的少量邻行，避免前缀耗尽额度。
    window = symbol.start
    assertions: set[int] = set()
    if len(symbol.code) + len(lines) * (len(str(symbol.end)) + 3) > remaining:
        if focus:
            window = max(symbol.start, focus - 3)
        elif anchor:
            # 审查时带上调用前的条件。用例可能先断言再直接调用，也可能在调用后才断言。
            window = anchor
            if role is Role.CODE_REVIEWER or (
                role is Role.BACKEND_DEVELOPER
                and anchor > symbol.start
                and lines[anchor - symbol.start - 1].lstrip().startswith(("if ", "elif ", "else:"))
            ):
                window -= 1
            if (
                role in (Role.TEST_ENGINEER, Role.BACKEND_DEVELOPER)
                and _is_test(symbol.name.partition(":")[0])
                and is_test_case(symbol)
            ):
                assertions = {
                    symbol.start + i - 1
                    for i, row_text in enumerate(lines, 1)
                    if i not in omitted
                    and row_text.lstrip().startswith("assert ")
                    and redact_source(row_text) == row_text
                }
                if role is Role.BACKEND_DEVELOPER:
                    # 避免无关的前置断言占满预算，只留调用两侧最近的可见断言。
                    assertions = {
                        max((n for n in assertions if n < anchor), default=0),
                        min((n for n in assertions if n > anchor), default=0),
                    } - {0}
        elif occurrence:
            window = occurrence
    last_assertion = max(assertions, default=0)
    for offset, line in enumerate(lines, 1):
        number = symbol.start + offset - 1
        if symbol.start < number < window and number not in assertions:
            continue
        if anchor and anchor < number < last_assertion and number not in assertions:
            continue
        if offset in omitted or not line.strip() or redact_source(line) != line:
            continue
        row = _numbered_row(next_line, number, line)
        if focus and number < focus and len(row) + 1 > remaining // 3:
            continue
        if anchor and number < anchor:
            # 签名和邻行不能挤掉可展示的变动或调用行。
            anchor_row = _numbered_row(number + 1, anchor, anchor_text)
            if len(row) + len(anchor_row) + 2 > remaining:
                continue
        if len(row) + 1 > remaining:
            break
        rows.append(row)
        remaining -= len(row) + 1
        next_line = number + 1
    if len(rows) == 1:
        return "", False
    complete = len(rows) - 1 == symbol.end - symbol.start + 1
    if next_line <= symbol.end:
        rows.append(f"… 省略 L{next_line}-{symbol.end}")
    text = "\n".join(rows)
    # 只补已展示类的省略行。重复绑定或其他引用可能改变配置，保守跳过。
    if (
        allow_config_hint
        and not complete
        and omitted
        and config_names == 1
        and rows[1].startswith(f"{symbol.start}: class ")
        and (hint := _strict_hint(symbol, omitted))
        and len(text) + 1 + len(hint) <= limit
    ):
        text += "\n" + hint
    return text, complete


def _visible_rows(excerpt: str) -> set[str]:
    """仅比较宿主编号的非空源码行，忽略标题、空行和省略提示。"""
    return {row for row in excerpt.split("\n")[1:] if row.partition(": ")[2].strip()}


def _change_rows(
    root: Path, parts: tuple[Part, ...], snapshots: dict[str, str]
) -> dict[str, dict[str, int]]:
    """只索引本轮同版、当前变动消息中可逐字回查的行。保留原批次序号。"""
    result: dict[str, dict[str, int]] = {}
    for index, part in enumerate(parts, 1):
        path, marker, _ = part.selector
        if snapshots.get(path) != part.digest:
            continue
        if not marker:
            numbered = _number(part.text.removesuffix("\n").split("\n"), 1)
        elif verified_ranges(root, [part]):
            numbered = part.text
        else:
            continue
        rows = result.setdefault(path, {})
        for line in numbered.split("\n"):
            rows.setdefault(line, index)
    return result


def _reference_change_rows(excerpt: str, rows: dict[str, int]) -> str:
    """只折叠连续相同的宿主编号行。标题、原有省略标记和独有行原样保留。"""
    header, *lines = excerpt.split("\n")
    result = [header]
    for index, group in groupby(lines, key=rows.get):
        if index is None:
            result.extend(group)
            continue
        block = list(group)
        first, last = block[0].partition(":")[0], block[-1].partition(":")[0]
        span = first if first == last else f"{first}-{last}"
        ref = f"… L{span} 见变动[{index}]"
        if len(ref) < len("\n".join(block)):
            result.append(ref)
        else:
            result.extend(block)
    return "\n".join(result)


def _field_block(symbol: Symbol, heading: str, limit: int) -> str:
    """只取 AST 确认的字段前缀。沿用完整片段过滤，方法等后续内容保留缺口。"""
    end = symbol.fields_end
    if end is None or not symbol.start <= end < symbol.end:
        return ""
    missing = f"\n… 省略 L{end + 1}-{symbol.end}"
    code = "\n".join(symbol.code.split("\n", end - symbol.start + 1)[:-1])
    if len(code) + len(missing) + len(heading) > limit:
        return ""
    fields = replace(symbol, code=code, end=end)
    try:
        text, complete = _excerpt(
            fields,
            0,
            None,
            None,
            "",
            heading,
            complete_limit=limit - len(missing),
            allow_blank_lines=True,
        )
    except (tokenize.TokenError, SyntaxError):
        return ""
    return text + missing if complete else ""


def _body_reserve(
    symbol: Symbol, role: Role, primary: str, hints: dict[str, tuple[int, str]]
) -> int:
    """按带行号的正文长度预留空间，短定义用实际长度，长定义只留重点窗口。"""
    path = symbol.name.partition(":")[0]
    is_case = (
        role in (Role.TEST_ENGINEER, Role.BACKEND_DEVELOPER)
        and _is_test(path)
        and is_test_case(symbol)
    )
    has_focus = symbol.name in hints or symbol.call_line(primary) is not None
    ceiling = 470 if is_case else 360 if has_focus else 300
    if len(symbol.code) < ceiling:
        length = len(_number(symbol.code.split("\n"), symbol.start)) + 1
        if symbol.name in hints:
            length += 1 + len(hints[symbol.name][1])
        if length <= ceiling:
            return length
    return 260 if is_case or has_focus else 180


def _role_context(
    root: Path,
    phase: str | None,
    role: Role,
    limit: int,
    change_parts: tuple[Part, ...],
    scope: EvidenceScope,
    locations: tuple[str, ...],
    coverage: _Coverage | None,
) -> str:
    from .role_evidence import role_sources

    evidence = role_sources(root, role, scope, locations)
    selected = list(evidence.excerpts)
    if not selected or tuple(s.name for s in selected[: len(scope.primary)]) != scope.primary:
        return ""
    primary_count = max(1, len(scope.primary))
    hints = _change_hints(root, phase, role, selected)
    with source_scope():
        rows = _change_rows(root, change_parts, evidence.snapshots)
        outline = _module_outline(
            root, {s.name.partition(":")[0] for s in selected[:primary_count]}
        )
    text = render_role_evidence(
        evidence,
        phase,
        role,
        hints=hints,
        rows=rows,
        primary_count=primary_count,
        outline=outline,
        limit=limit,
        coverage=coverage,
    )
    if text:
        scope.known = frozenset(s.name for s in selected)
    return text


def render_role_evidence(
    evidence: SourceEvidence,
    phase: str | None,
    role: Role,
    *,
    hints: dict[str, tuple[int, str]],
    rows: dict[str, dict[str, int]],
    primary_count: int = 1,
    outline: str = "",
    limit: int = _LIMIT,
    coverage: _Coverage | None = None,
) -> str:
    """工作台和离线诊断共用同一份带行号的角色摘录，不在此处授予补读权限。"""
    limit = min(limit, _LIMIT)
    selected = evidence.excerpts
    if not 1 <= primary_count <= len(selected):
        return ""
    primary = selected[0].name
    notice = evidence.summary + _NOTICE + _ROLE_FOCUS[role]
    names = tuple(s.name for s in selected)
    headings = [f"代码{i} {s.name} L{s.start}-{s.end}" for i, s in enumerate(selected, 1)]
    remaining = limit - len("\n".join([notice, *headings]))
    primary_budget = _PRIMARY_RESERVE * primary_count
    if outline and remaining > len(outline) + max(900, primary_budget):
        notice += "\n" + outline
        remaining -= len(outline) + 1
    parts = [notice]
    covered: set[str] = set()
    pending: _Coverage = []
    # 多个主定义的调用方可能只绑定后一个。沿用已选顺序，先看直接调用，再看成员操作。
    targets = [primary] * len(selected)
    if primary_count > 1 and role is Role.BACKEND_DEVELOPER:
        for i, symbol in enumerate(selected[primary_count:], primary_count):
            targets[i] = next(
                (
                    name
                    for sites in (symbol.call_lines, symbol.member_lines)
                    for name, _ in sites
                    if name in names[:primary_count]
                ),
                primary,
            )
    reserves = [_PRIMARY_RESERVE] * primary_count
    reserves.extend(
        _body_reserve(s, role, targets[i], hints)
        for i, s in enumerate(selected[primary_count:], primary_count)
    )
    # 优先保证主定义正文。小预算宁可省掉补读建议，也不能挤掉必要证据。
    plan_size = len(plan_reads(phase, (), frozenset(), names, exclusive=True)) + 1
    if remaining <= plan_size + primary_budget:
        plan_size = 0
    for i, (symbol, heading) in enumerate(zip(selected, headings, strict=True)):
        # 保持 Gemma 的顺序。未用完的额度留给后项，避免首个长类挤掉短用例。
        reserve = sum(reserves[i + 1 :])
        room = max(0, remaining - plan_size)
        available = min(room, max(room - reserve, reserves[i]))
        # 预算不够每个主定义的预留量时平分，短定义省下的空间顺延。
        required = i < primary_count
        if required:
            available = min(available, room // (primary_count - i))
        focus, change = hints.get(symbol.name, (None, ""))
        # 主定义首行过长时可借用辅助正文的份额，仍保留所有已选坐标。
        for size in (available, remaining) if required and available < remaining else (available,):
            cap = size + len(heading)
            excerpt, complete = _excerpt(
                symbol,
                cap,
                focus,
                None if required else targets[i],
                change,
                heading,
                complete_limit=cap,
                allow_blank_lines=True,
                allow_config_hint=True,
                role=role,
            )
            if excerpt:
                if size > room:
                    plan_size = 0
                break
        if required and not excerpt:
            return ""
        if complete:
            covered.add(symbol.name)
        if coverage is not None:
            state = "full" if complete else "partial" if excerpt else "coordinate"
            pending.append((symbol.name, symbol.start, symbol.end, state))
        if excerpt and (duplicates := rows.get(symbol.name.partition(":")[0])):
            excerpt = _reference_change_rows(excerpt, duplicates)
        parts.append(excerpt or heading)
        remaining -= len(parts[-1]) - len(heading)
    if remaining < 0:
        return ""
    # 后面的短主定义用不完平分额度时，允许先前的类补齐字段。不得挤掉补读提示或变动依据。
    if role is Role.BACKEND_DEVELOPER and remaining > plan_size:
        for i, symbol in enumerate(selected[: primary_count - 1]):
            if (
                symbol.fields_end is None
                or symbol.name in covered
                or symbol.name in hints
                or symbol.name.partition(":")[0] in rows
            ):
                continue
            original = parts[i + 1]
            cap = len(original) + remaining - plan_size
            block = _field_block(symbol, headings[i], cap)
            if block and _visible_rows(original) < _visible_rows(block):
                parts[i + 1] = block
                remaining -= len(block) - len(original)
    if coverage is not None:
        coverage.extend(pending)
    plan = plan_reads(phase, (), frozenset(covered), names, exclusive=True)
    if plan and len("\n".join(parts)) + len(plan) + 1 <= limit:
        parts.append(plan)
    return "\n".join(parts)


def build_source_context(
    root: Path,
    phase: str | None,
    *,
    locations: tuple[str, ...] = (),
    role: Role | None = None,
    limit: int = _LIMIT,
    change_parts: tuple[Part, ...] = (),
    coverage: _Coverage | None = None,
) -> str:
    """只使用本次定位选中的符号，重新核验清单与文件内容。失败保留原坐标核查路径。"""
    limit = min(_LIMIT, limit)
    if scope := current_evidence():
        from workbench.workflow.intent.task_state import (
            MonitoringInterruptedError,
            TaskPersistenceError,
        )

        from .context_compression import ContextCompressionError

        scope.known = frozenset()
        if limit <= 0:
            return ""
        if role is None:
            raise ContextCompressionError("独占定位缺少角色")
        try:
            visible = locations if phase in ("task", "repair", "test", "review") else ()
            return _role_context(root, phase, role, limit, change_parts, scope, visible, coverage)
        except (MonitoringInterruptedError, TaskPersistenceError):
            raise
        except (OSError, RuntimeError, ValueError, ToolError, tokenize.TokenError, SyntaxError):
            raise ContextCompressionError("无法验证 Gemma 选材或当前源码快照") from None
    if limit <= 0:
        return ""
    candidates, changes = current_source_plan(root, phase)
    preferred = (
        preferred_symbols(locations)
        if phase in ("task", "repair", "test", "review")
        else frozenset()
    )
    discovery = discover_code(
        root,
        phase,
        role,
        budget=min(limit, 750 if candidates else 1600),
        has_candidates=bool(candidates),
        preferred=preferred,
    )
    discovered = discovery.excerpts
    evidence = discovery.render()
    if coverage is not None:
        coverage.extend((m.name, m.line, m.end, "coordinate") for m in discovery.rows)
    # 保留直接点名和变动线索。分派位置只在已核准的候选中优先，不据此打开新文件。
    selected = [s for s, _ in candidates if s.name in changes]
    pool = list(discovered)
    if not discovery.has_role_selection:
        selected = selected or [s for s, _ in candidates[:1]]
        pool.extend(s for s, _ in candidates)
        if preferred:
            pool.sort(key=lambda item: item.name not in preferred)
    for candidate in pool:
        if len(selected) >= (3 if discovered else 4):
            break
        if not any(_overlap(candidate, other) for other in selected):
            selected.append(candidate)
    if not selected:
        plan = plan_reads(phase, locations, frozenset(), ())
        combined = "\n".join(filter(None, (evidence, plan)))
        if len(combined) <= limit:
            return combined
        return evidence if len(evidence) <= limit else ""
    notice = _NOTICE + (_ROLE_FOCUS.get(role, "") if role else "")
    parts = [evidence, notice] if evidence else [notice]
    remaining = limit - len("\n".join(parts)) - PLAN_LIMIT - 1
    if remaining <= 0:
        return evidence if len(evidence) <= limit else ""
    field_block: tuple[int, str] | None = None
    verified: set[str] = set()
    covered: set[str] = set()
    shown: list[str] = []
    focus_ranges: dict[str, tuple[int, int]] = {}
    snapshots = discovery.snapshots
    try:
        with source_scope():
            for symbol, digest in candidates:
                path = symbol.name.partition(":")[0]
                if path not in verified:
                    raw = read_snapshot(require_source(root, path), 256 * 1024)
                    source = raw.decode("utf-8-sig")
                    if sha256(raw).digest() != digest or PRIVATE_KEY.search(source):
                        return ""
                    if change_parts:
                        normalized = source.replace("\r\n", "\n").replace("\r", "\n")
                        stamp = sha256(normalized.encode()).hexdigest()
                        if snapshots.setdefault(path, stamp) != stamp:
                            snapshots.pop(path)
                    verified.add(path)
            changes_by_path = _change_rows(root, change_parts, snapshots)
            outline = _module_outline(root, verified)
            if outline and remaining - len(outline) > 600:
                parts.append(outline)
                remaining -= len(outline) + 1
            hints = _change_hints(root, phase, role, selected)
            if hints:
                selected.sort(key=lambda item: item.name not in hints)
            target = discovered[0].name if discovered else selected[0].name
            is_planning = role is Role.PROJECT_MANAGER and phase == "document"
            is_planning_or_development = is_planning or (
                phase in ("task", "repair")
                and role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
            )
            primary_count = len(selected)
            case = discovery.extra_case
            if (
                case
                and any(item.name == target for item in selected)
                and not any(_overlap(case, item) for item in selected)
            ):
                selected.append(case)
            for index, symbol in enumerate(selected):
                # 避免首个长定义挤掉调用方或其他已定位的目标，短片段的余额留给后项。
                pending = selected[index + 1 : primary_count]
                reserved = (200 if evidence else 260) * len(pending)
                if any(other.call_line(target) for other in pending):
                    reserved += 160
                cap = 1200
                if index == primary_count:
                    cap = 360
                elif role is Role.PROJECT_MANAGER:
                    cap = 300
                elif role is Role.TEST_ENGINEER and not symbol.name.startswith("tests/"):
                    cap = 470
                elif role is Role.CODE_REVIEWER and index == 0:
                    cap = 680
                match = discovery.find_match(symbol)
                coordinate = f"{symbol.name} L{symbol.start}-{symbol.end}"
                heading = discovery.rows[match] if match else coordinate
                # 片段成功展示时将坐标移到片段前，仅扣除新增字符。
                credit = len(heading) + 1 if match else 0
                available = remaining - reserved - 1 + credit
                extra = len(heading) - len(coordinate)
                # 直接调用须有 AST 绑定的行号。成员操作、推断引用和测试不放宽。
                is_direct_caller = (
                    is_planning
                    and not _is_test(symbol.name.partition(":")[0])
                    and any(name == target for name, _ in symbol.call_lines)
                )
                full_cap = (
                    560
                    if role is Role.PROJECT_MANAGER and (index == 0 or is_direct_caller)
                    else cap
                )
                focus, change = hints.get(symbol.name, (changes.get(symbol.name), ""))
                excerpt, complete = _excerpt(
                    symbol,
                    min(cap + extra, available),
                    focus,
                    target if symbol.name != target else None,
                    change,
                    heading,
                    complete_limit=min(full_cap + extra, available),
                    allow_blank_lines=is_planning_or_development,
                    allow_config_hint=is_planning_or_development,
                    role=role if role is Role.BACKEND_DEVELOPER else None,
                )
                if not complete and symbol.end - symbol.start >= 40:
                    center = focus or symbol.call_line(target)
                    if center is not None:
                        focus_ranges[symbol.name] = (
                            max(symbol.start, center - 3),
                            min(symbol.end, center + 10),
                        )
                # 附加用例只占用剩余额度，残缺或经脱敏省略的用例仍只提供坐标。
                if excerpt and (index < primary_count or complete):
                    if match:
                        del discovery.rows[match]
                    shown.append(symbol.name)
                    if coverage is not None:
                        if match:
                            coverage.remove((match.name, match.line, match.end, "coordinate"))
                        coverage.append(
                            (
                                symbol.name,
                                symbol.start,
                                symbol.end,
                                "full" if complete else "partial",
                            )
                        )
                    if complete:
                        covered.update(covered_definitions(root, symbol))
                    elif is_planning and index == 0 and symbol.name == target:
                        block = _field_block(symbol, heading, full_cap + extra)
                        if block and _visible_rows(excerpt) < _visible_rows(block):
                            field_block = len(parts), block
                    # 沿用原选材配额，避免省出的字符在后续片段中重新填满。
                    remaining -= len(excerpt) + 1 - credit
                    if duplicate_rows := changes_by_path.get(symbol.name.partition(":")[0]):
                        excerpt = _reference_change_rows(excerpt, duplicate_rows)
                    parts.append(excerpt)
                if remaining < 100:
                    break
    except (OSError, UnicodeError, ToolError, tokenize.TokenError, SyntaxError):
        return ""
    hint = plan_reads(phase, locations, frozenset(covered), tuple(shown), focus_ranges=focus_ranges)
    if not shown:
        return "\n".join(filter(None, (evidence, hint)))
    if evidence:
        parts[0] = discovery.render()
    if hint:
        parts.append(hint)
    # 其他候选与补查提示已落位，字段只使用实际剩余的空间。
    if field_block:
        position, block = field_block
        if len("\n".join(parts)) - len(parts[position]) + len(block) <= limit:
            parts[position] = block
    return "\n".join(parts)
