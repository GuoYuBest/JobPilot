"""监测台全量检查。每个文件一个 Node 进程，仅交付核对过的计数。"""

import re
from pathlib import Path
from time import monotonic
from xml.etree import ElementTree

from .check_tools import _execute
from .tool_scope import ToolError

_TIMEOUT_SECONDS = 85


def _count_passes(output: str, target: Path) -> int:
    """Node 24 的 JUnit 报告以 XML 注释附上计数，须与逐项通过记录互证。"""
    if "<!DOCTYPE" in output or not output.rstrip().endswith("</testsuites>"):
        raise ToolError("internal_error")
    try:
        parser = ElementTree.XMLParser(target=ElementTree.TreeBuilder(insert_comments=True))
        report = ElementTree.fromstring(output, parser=parser)
    except (ElementTree.ParseError, ValueError, LookupError):
        raise ToolError("internal_error") from None
    if report.tag != "testsuites" or report.attrib or (report.text or "").strip():
        raise ToolError("internal_error")
    count = 0
    summary = []
    for item in report:
        if (item.tail or "").strip():
            raise ToolError("internal_error")
        # 解析器保留 XML 注释时，tag 也可能是 Comment 工厂本身。
        tag: object = item.tag
        if tag is ElementTree.Comment:
            summary.append((item.text or "").strip())
            continue
        if (
            summary
            or tag != "testcase"
            or (item.text or "").strip()
            or item.get("file") != str(target)
            or not item.get("name")
            or item.get("classname") != "test"
        ):
            raise ToolError("internal_error")
        # 空文件也可能生成同名的文件级“通过”记录，不能据此认定有测试。
        if len(item) or item.get("name") == str(target):
            raise ToolError("check_failed", "Node 测试未全部执行并通过", 1)
        if item.attrib.keys() != {"file", "name", "classname", "time"}:
            raise ToolError("internal_error")
        count += 1
    if (
        not count
        or summary[:-1]
        != [
            f"tests {count}",
            "suites 0",
            f"pass {count}",
            "fail 0",
            "cancelled 0",
            "skipped 0",
            "todo 0",
        ]
        or not re.fullmatch(r"duration_ms \d+(?:\.\d+)?", summary[-1])
    ):
        raise ToolError("internal_error")
    return count


def run_frontend_tests(frontend: Path, node: Path) -> str:
    """沙箱内由 Python 按文件隔离，避免 Node 自行启动带管道的子进程。"""
    deadline = monotonic() + _TIMEOUT_SECONDS
    targets = sorted((frontend / "src").glob("*.test.ts"))
    if not targets:
        raise ToolError("unavailable", "未找到前端测试")
    total = 0
    for number, target in enumerate(targets, 1):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ToolError("timeout")
        if not target.is_file() or target.is_symlink() or target.resolve() != target:
            raise ToolError("invalid_path")
        code, output = _execute(
            frontend,
            [
                str(node),
                "--experimental-strip-types",
                "--test",
                "--test-isolation=none",
                "--test-reporter=junit",
                str(target),
            ],
            git=False,
            timeout_seconds=remaining,
        )
        if code:
            raise ToolError("check_failed", f"Node 测试文件 {number}/{len(targets)} 未通过", code)
        total += _count_passes(output, target)
    return f"Node OK: {len(targets)} files, {total} passed"


def check_frontend_types(frontend: Path, node: Path) -> str:
    """沿用项目 tsconfig，核实严格检查实际覆盖前端源码及构建适配脚本。"""
    compiler = frontend / "node_modules/typescript/bin/tsc"
    if not compiler.is_file() or compiler.resolve() != compiler:
        raise ToolError("unavailable")
    sources = {path for path in (frontend / "src").rglob("*") if path.suffix in (".ts", ".tsx")}
    if not sources:
        raise ToolError("unavailable")
    code, output = _execute(
        frontend,
        [
            str(node),
            str(compiler),
            "--strict",
            "--noCheck",
            "false",
            "--noEmit",
            "--pretty",
            "false",
            "--listFiles",
        ],
        git=False,
        timeout_seconds=_TIMEOUT_SECONDS,
    )
    if code:
        raise ToolError("check_failed", "tsc 类型检查未通过", code)
    sources.add(frontend / "verify-build.ts")
    if not sources.issubset({Path(line) for line in output.splitlines()}):
        raise ToolError("internal_error", "tsc 检查覆盖不完整")
    return "tsc OK"
