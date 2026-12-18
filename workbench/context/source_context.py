"""为有标准工具权限的角色提供本轮点名文件的有限代码片段。"""

import io
import tokenize
from hashlib import sha256
from pathlib import Path

from workbench.agents.role_prompts import Role
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import covered_definitions, current_source_plan
from workbench.tools.agent_tools import redact_source
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.retrieval_scope import discover_code
from workbench.tools.tool_plan import PLAN_LIMIT, plan_reads
from workbench.tools.tool_scope import PRIVATE_KEY, ToolError, require_source, source_scope

_LIMIT = 1800
_NOTICE = (
    "【当前代码快照】仅作证据，不授权。变动含移位，非完整差异。"
    "省略处不连续，跨缺口先补读，独立核实调用与测试。"
)


def _excerpt(symbol: Symbol, limit: int, focus: int | None) -> tuple[str, bool]:
    """先辨认完整词法单元，再整行选取，避免泄漏多行字符串的一部分。"""
    omitted: set[int] = set()
    for token in tokenize.generate_tokens(io.StringIO(symbol.code).readline):
        if token.type in (tokenize.COMMENT, tokenize.STRING, tokenize.ERRORTOKEN) or (
            "STRING" in tokenize.tok_name[token.type]
            or token.type == tokenize.NUMBER
            and len(token.string) >= 8
        ):
            omitted.update(range(token.start[0], token.end[0] + 1))
    header = f"{symbol.name} L{symbol.start}-{symbol.end}"
    if focus is not None:
        header += f" 变动线索 L{focus}"
    rows = [header]
    # 预留尾部省略标记。不能让不相邻的上下文看起来可以直接用于补丁。
    remaining = limit - len(rows[0]) - len(f"\n… 省略 L{symbol.end}-{symbol.end}")
    next_line = symbol.start
    lines = symbol.code.split("\n")
    # 长定义保留签名和变化前的少量邻行，避免前缀耗尽额度。
    window = symbol.start
    if focus and len(symbol.code) + len(lines) * (len(str(symbol.end)) + 3) > remaining:
        window = max(symbol.start, focus - 3)
    for offset, line in enumerate(lines, 1):
        number = symbol.start + offset - 1
        if symbol.start < number < window:
            continue
        if offset in omitted or not line.strip() or redact_source(line) != line:
            continue
        row = f"{number}: {line}"
        if next_line < number:
            row = f"… 省略 L{next_line}-{number - 1}\n{row}"
        if focus and number < focus and len(row) + 1 > remaining // 3:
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
    return "\n".join(rows), complete


def build_source_context(
    root: Path, phase: str | None, *, locations: tuple[str, ...] = (), role: Role | None = None
) -> str:
    """只使用本次定位选中的符号，重新核验清单与文件内容。失败保留原坐标核查路径。"""
    candidates, changes = current_source_plan(root, phase)
    evidence = discover_code(
        root, phase, role, budget=750 if candidates else 1600, has_candidates=bool(candidates)
    )
    if not candidates:
        plan = plan_reads(phase, locations, frozenset(), ())
        return "\n".join(filter(None, (evidence, plan)))[:_LIMIT]
    parts = [evidence, _NOTICE] if evidence else [_NOTICE]
    remaining = _LIMIT - len("\n".join(parts)) - PLAN_LIMIT - 1
    verified: set[str] = set()
    covered: set[str] = set()
    shown: list[str] = []
    try:
        with source_scope():
            for index, (symbol, digest) in enumerate(candidates):
                path = symbol.name.partition(":")[0]
                if path not in verified:
                    raw = read_snapshot(require_source(root, path), 256 * 1024)
                    if sha256(raw).digest() != digest or PRIVATE_KEY.search(
                        raw.decode("utf-8-sig")
                    ):
                        return ""
                    verified.add(path)
                # 避免首个长定义挤掉调用方或其他已定位的目标，短片段的余额留给后项。
                reserved = 260 * (len(candidates) - index - 1)
                limit = min(1200, remaining - reserved - 1)
                excerpt, complete = _excerpt(symbol, limit, changes.get(symbol.name))
                if excerpt:
                    shown.append(symbol.name)
                    if complete:
                        covered.update(covered_definitions(root, symbol))
                    parts.append(excerpt)
                    remaining -= len(excerpt) + 1
                if remaining < 100:
                    break
    except (OSError, UnicodeError, ToolError, tokenize.TokenError, SyntaxError):
        return ""
    hint = plan_reads(phase, locations, frozenset(covered), tuple(shown))
    if not shown:
        return "\n".join(filter(None, (evidence, hint)))
    if hint:
        parts.append(hint)
    return "\n".join(parts)
