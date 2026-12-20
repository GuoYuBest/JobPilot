"""只处理宿主已核实的工具回执。Gemma 选择原文序号，不能改写证据。"""

import io
import re
import tokenize
from collections.abc import Callable, Iterator
from itertools import groupby, islice
from pathlib import Path
from typing import Any, Literal

from workbench.capture import decisions
from workbench.logger.swe_tools import estimate_output_tokens
from workbench.models import material_selection

from . import source_tools
from .check_tools import iter_check_targets
from .execution_evidence import _test_outcome
from .read_delivery import encode_read
from .tool_reply import ToolBody, decode_reply
from .tool_scope import ToolError, redact_source

type Material = Literal["read", "diff", "test"]
KINDS: dict[str, Material] = {
    "read_batch": "read",
    "inspect_code": "read",
    "git_diff": "diff",
    "run_tests": "test",
}
_CODE = (".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".css", ".html", ".sql", ".vue")
_LABEL = re.compile(r"^\[[0-9]+")
_NOTICE = "… [truncated] Gemma 省略{}行，必要时用相同参数重查当前原文"
_MIN_READ_SAVINGS = 32
_CONTROL = re.compile(
    r"\b(?:if|elif|else|match|case|switch|default|try|except|catch|finally|raise|throw|"
    r"assert|return|yield|break|continue|while|for|with|def|class|function)\b"
)


def _protected_lines(code: list[str], *, is_python: bool) -> set[int]:
    """分支、退出和相邻原文不能由选材结果删除。Python 按逻辑行保留跨行条件。"""
    protected = {0, len(code) - 1}
    if is_python:
        try:
            tokens = tokenize.generate_tokens(io.StringIO("\n".join(code)).readline)
            ends = [token.end[0] for token in tokens if token.type == tokenize.NEWLINE]
        except (SyntaxError, tokenize.TokenError):
            return set(range(len(code)))
    else:
        ends = list(range(1, len(code) + 1))
    start = 0
    for end in ends:
        if any(_CONTROL.search(row) for row in code[start:end]):
            protected.update(range(start - 1, end + 1))
        start = end
    return protected


def _read_spans(
    root: Path, name: str, items: object, text: str, rows: list[str]
) -> Iterator[range]:
    """整文件可能自带类似标签。段数、顺序或引用有歧义时保留整份回执。"""
    offset = int(name == "inspect_code")
    if (
        not isinstance(items, list)
        or not 1 <= len(items) <= 8 - offset
        or any(not isinstance(item, str) or item.startswith("@more-") for item in items)
        or re.search(r"(?m)^L\d+-\d+ 见\[\d+\]$", text)
    ):
        return
    bounds = [i for i, row in enumerate(rows) if _LABEL.match(row)]
    labels = [rows[i] for i in bounds]
    if (
        not text.startswith("[1 ")
        or len(labels) != len(items) + offset
        or any(label not in (f"[{i} ok]", f"[{i} empty]") for i, label in enumerate(labels, 1))
    ):
        return
    bounds.append(len(rows))
    for index, item in enumerate(items, offset):
        try:
            path, marker, selector = source_tools._split_item(root, item)
        except ToolError:
            continue
        if not path.endswith(_CODE) or marker == "#" or labels[index].endswith("empty]"):
            continue
        # 保留段标签、定位提示和首尾原文。显式行号、符号由沙箱编号，整文件不解析行号。
        start = bounds[index] + 1 + int(marker == ":" and "@" in selector)
        end = bounds[index + 1]
        if rows[end - 1] == "":
            end -= 1
        if marker and any(not re.match(r"^[1-9][0-9]*: ", row) for row in rows[start:end]):
            continue
        code = [row.partition(": ")[2] if marker else row for row in rows[start:end]]
        protected = _protected_lines(code, is_python=path.endswith((".py", ".pyi")))
        first = start
        size = 0
        for i in range(start, end):
            if i - start in protected:
                if first < i:
                    yield range(first, i)
                first, size = i + 1, 0
                continue
            size += len(rows[i]) + 1
            if size >= 360:
                yield range(first, i + 1)
                first, size = i + 1, 0


def _diff_spans(rows: list[str]) -> Iterator[range]:
    """只取 Git 差异块中的连续上下文。状态清单、文件头和增删行永不参与。"""
    is_hunk = False
    for is_context, group in groupby(enumerate(rows), lambda pair: pair[1].startswith(" ")):
        if not is_context:
            for _, row in group:
                if row.startswith("diff --git "):
                    is_hunk = False
                elif re.match(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", row):
                    is_hunk = True
        elif is_hunk:
            indices = [i for i, _ in group]
            yield range(indices[0], indices[-1] + 1)


def _shorten_tests(
    root: Path, args: dict[str, Any], body: ToolBody, guard: Callable[[], None]
) -> str:
    # 成功计数已由沙箱核对。只引用本次请求中原样出现的目标，禁止重排、归一化或去重歧义。
    paths = args.get("path")
    if not isinstance(paths, list) or len(paths) < 2:
        return body.text
    try:
        targets = list(iter_check_targets(root, paths, is_test=True))
        _test_outcome("run_tests", targets, body)
    except (ToolError, ValueError):
        return body.text
    if paths != targets:
        return body.text
    count = body.text.rpartition(": ")[2]
    keep = material_selection.select_material("test", targets, guard)
    shown = [target if i in keep else f"#{i}" for i, target in enumerate(targets, 1)]
    return f"按本次 path 序号（从1起） {', '.join(shown)}: {count}"


def _select_rows(
    rows: list[str], spans: Iterator[range], kind: Material, guard: Callable[[], None]
) -> str:
    choices = (
        (span, part)
        for span in spans
        if len(part := "\n".join(rows[span.start : span.stop])) > len(_NOTICE.format(len(span)))
    )
    candidates = list(islice(choices, 24))
    if not candidates:
        return "\n".join(rows)
    keep = material_selection.select_material(kind, [part for _, part in candidates], guard)
    gaps: list[range] = []
    for i, (span, _) in enumerate(candidates, 1):
        if i not in keep:
            if gaps and gaps[-1].stop == span.start:
                span = range(gaps.pop().start, span.stop)
            gaps.append(span)
    # 先从末尾回填，保证前面的行号和段标签仍对应原始位置。
    for gap in reversed(gaps):
        if kind == "read":
            label = next(i for i in range(gap.start - 1, -1, -1) if _LABEL.match(rows[i]))
            rows[label] = rows[label].replace(" ok]", " truncated]")
        rows[gap.start : gap.stop] = [_NOTICE.format(len(gap))]
    return "\n".join(rows)


def compact_reply(
    root: Path,
    name: str,
    args: object,
    reply: dict[str, Any],
    guard: Callable[[], None],
) -> dict[str, Any]:
    """仅生成交付副本。原来有缺口、遮盖、错误或一次性续读编号时不再删减。"""
    kind = KINDS.get(name)
    if kind is None or not isinstance(args, dict):
        decisions.skip("g", "ineligible")
        return reply
    body = decode_reply(name, reply)
    text = body.text
    if (
        body.status != "ok"
        or body.truncated
        or body.next_reads
        or "[redacted]" in text
        or redact_source(text) != text
    ):
        decisions.skip("g", "protected")
        return reply
    previous = decisions.latest("g")
    if kind == "test":
        rendered = _shorten_tests(root, args, body, guard)
    else:
        rows = text.split("\n")
        spans = (
            _diff_spans(rows)
            if kind == "diff"
            else _read_spans(root, name, args.get("items"), text, rows)
        )
        rendered = _select_rows(rows, spans, kind, guard)
    key = decisions.latest("g")
    if len(rendered) >= len(text):
        if key == previous:
            decisions.skip("g", decisions.NO_OPTIONS)
        else:
            decisions.mark(key, "unused")
        return reply
    filtered = body.model_copy(update={"text": rendered, "truncated": kind != "test"})
    result: dict[str, Any] = encode_read(filtered, [], [])
    decode_reply(name, result)
    if kind == "read":
        # 按实际交给 CLI 的 JSON 文本估算，包含省略提示、段号和转义开销。
        before = estimate_output_tokens(reply["contentItems"][0]["text"])
        after = estimate_output_tokens(result["contentItems"][0]["text"])
        if before - after < _MIN_READ_SAVINGS:
            if key != previous:
                decisions.mark(key, "unused", before=before, after=after)
            return reply
    if key != previous:
        decisions.mark(key, "prepared")
    return result
