"""从标准工具的已跟踪源码清单提取工作台前后端快照。"""

import logging
import re
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from workbench.agents.role_prompts import Role
from workbench.logger import log_event
from workbench.retrieval import CodeRetriever, RetrievalRequest, RetrievalResult
from workbench.retrieval.code_search import _SOURCE as _ROLE_SOURCE
from workbench.retrieval.project_ranking import _scope
from workbench.retrieval.query import SOURCE_PATH, can_discover
from workbench.tools.file_snapshot import read_snapshot

from .tool_scope import PRIVATE_KEY, ToolError, list_sources, source_scope

_SOURCE = re.compile(
    r"(?:(?:core|workbench)/(?:[A-Za-z_]\w*/)*|tests/test_)[A-Za-z_]\w*\.py", re.ASCII
)
_FRONTEND = re.compile(
    r"(?:core|workbench)/monitor/frontend/src/(?:[\w-]+/)*[\w.-]+\.tsx?", re.ASCII
)
_GAPS = {
    "caller": "直接调用方",
    "definition": "目标定义",
    "test": "相关测试用例",
    "interface": "接口或参数类型",
    "unique_definition": "同名或多处定义",
    "http_method": "HTTP 方法或路径歧义",
    "typescript": "前端索引不可用或文件解析失败",
    "unparsed": "未解析文件",
    "index": "索引异常",
    "truncated": "候选超出预算",
}


def _catalog(root: Path, include_frontend: bool) -> list[str]:
    approved = []
    for name in list_sources(root, tracked_only=True):
        stem = Path(name).stem.lower()
        if (
            "hidden" in name.lower()
            or "code_cases" in stem
            or re.search(r"(?:^|[._-])swe(?:[._-]|$)", stem)
        ):
            continue
        if include_frontend and _FRONTEND.fullmatch(name):
            approved.append(name)
        elif _SOURCE.fullmatch(name) and (
            name.startswith("workbench/evaluation/")
            or not re.search(r"(?:^|_)eval", stem)
            or stem in {"quiz_eval", "test_quiz_eval"}
        ):
            approved.append(name)
    return approved


def load_sources(root: Path, *, include_frontend: bool = True) -> dict[str, str]:
    """文件只来自经工具范围、Git 状态与文件身份核实后的清单。"""
    sources: dict[str, str] = {}
    size = 0
    for name in _catalog(root, include_frontend):
        raw = read_snapshot(root / name, 256 * 1024)
        size += len(raw)
        if size > 8 * 1024 * 1024 or len(sources) >= 512:
            raise ToolError("scan_limit")
        source = raw.decode("utf-8-sig")
        if not PRIVATE_KEY.search(source) and "\0" not in source:
            sources[name] = source
    return sources


def _fingerprint(root: Path, sources: dict[str, str]) -> bytes:
    digest = sha256(str(root).encode())
    for path, source in sorted(sources.items()):
        digest.update(b"\0" + path.encode() + b"\0" + sha256(source.encode()).digest())
    return digest.digest()


def _describe(result: RetrievalResult, budget: int) -> str:
    frontend = sum(p.endswith((".ts", ".tsx")) for p in result.searched)
    summary = (
        f"【预检索线索】工作台与公开测试，Python {len(result.searched) - frontend} 份，"
        f"TS/TSX {frontend} 份，"
        f"状态 {result.status}。仅供核实，不改变权限。"
    )
    if result.needs_codex:
        summary += "请按本角色权限补查：" + "、".join(_GAPS[k] for k in result.missing) + "。"
    notice = "部分坐标或接口已省略，请按权限补查。"
    rows = [summary]
    remaining = budget - len(summary) - len(notice) - 1
    omitted = False
    for match in result.matches:
        row = f"{match.relation} {match.name} L{match.line}-{match.end}"
        if match.is_interface:
            row += " [接口]"
        if len(row) + 1 > remaining:
            omitted = True
            continue
        remaining -= len(row) + 1
        rows.append(row)
        for endpoint in match.endpoints:
            if len(endpoint) + 1 <= remaining:
                rows[-1] += " " + endpoint
                remaining -= len(endpoint) + 1
            else:
                omitted = True
    if omitted:
        rows.append(notice)
    return "\n".join(rows)


def discover_code(
    root: Path,
    phase: str | None,
    role: Role | None,
    *,
    budget: int = 1600,
    has_candidates: bool = False,
) -> str:
    """仅由已受监测的标准工具角色调用。按调度复用坐标，重新核对可读清单与内容。"""
    ranking = _scope.get()
    if (
        ranking is None
        or ranking.mode not in ("static", "gemma_code")
        or not isinstance(role, Role)
        or phase not in ("document", "task", "test", "review", "repair")
    ):
        return ""
    paths = SOURCE_PATH.findall(ranking.text.replace("\\", "/"))
    if paths:
        if not has_candidates and not all(
            _ROLE_SOURCE.fullmatch(p) or p.endswith((".ts", ".tsx")) for p in paths
        ):
            return ""
        if not can_discover(ranking.text.replace("\\", "/"), with_paths=True):
            return ""
    elif not can_discover(ranking.text):
        return ""
    start = perf_counter()
    with ranking.lock:
        try:
            with source_scope():
                if paths:
                    approved = set(_catalog(root, True))
                    filenames = {p.rpartition("/")[2] for p in approved}
                    if any(path not in approved and path not in filenames for path in paths):
                        return "点名文件未通过工作台预检索范围核验，请按原权限核实。"
                sources = load_sources(root)
                if paths and any(
                    not any(name == p or name.endswith("/" + p) for name in sources) for p in paths
                ):
                    return "点名文件无法取得可读快照，请按原权限核实。"
            stamp = _fingerprint(root, sources)
            previous = ranking.discovery
            if previous and previous[0] == stamp:
                return _describe(previous[1], budget)
            request = RetrievalRequest(
                role=role.value,
                task=ranking.text,
                scope=tuple(sources),
                use_gemma=(
                    ranking.mode == "gemma_code"
                    and previous is None
                    and ranking.code_selection is None
                ),
            )
            result = CodeRetriever(sources).retrieve(request)
            if _fingerprint(root, load_sources(root)) != stamp:
                raise ToolError("snapshot_changed")
            ranking.discovery = stamp, result
        except (OSError, ToolError, ValueError, RuntimeError):
            log_event(
                "retrieval.static_failed",
                "静态定位不可用，按原范围核实",
                level=logging.WARNING,
                elapsed_ms=(perf_counter() - start) * 1000,
            )
            return "预检索未能核实当前代码，请在原权限内自行补查。"
        if result.model_failures:
            log_event(
                "retrieval.code_failed",
                "本机定位不可用，沿用静态检索",
                level=logging.WARNING,
                elapsed_ms=result.elapsed_ms,
            )
        elapsed = (perf_counter() - start) * 1000
        if result.status == "failed":
            log_event(
                "retrieval.static_failed",
                "静态定位不可用，按原范围核实",
                level=logging.WARNING,
                elapsed_ms=elapsed,
            )
        elif not result.matches:
            log_event("retrieval.no_match", "预检索未定位，需角色补查", elapsed_ms=elapsed)
        else:
            assisted = result.model_calls and not result.model_failures
            log_event(
                "retrieval.code_selected" if assisted else "retrieval.static",
                "已提供代码坐标",
                elapsed_ms=elapsed,
            )
        return _describe(result, budget)
