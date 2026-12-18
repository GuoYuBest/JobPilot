"""受监测角色与离线评测共用的只读 Python 快照范围。"""

import logging
import re
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from core.file_snapshot import read_snapshot
from core.logger import log_event
from core.roles.project_ranking import _scope
from core.roles.role_prompts import Role
from workbench.retrieval import CodeRetriever, RetrievalRequest, RetrievalResult
from workbench.retrieval.query import can_discover

from .tool_scope import PRIVATE_KEY, ToolError, list_sources

_SOURCE = re.compile(r"(?:core/(?:[A-Za-z_]\w*/)*|tests/test_)[A-Za-z_]\w*\.py", re.ASCII)


def load_sources(root: Path) -> dict[str, str]:
    """从宿主清单取工作台和公开测试，任务文本、导入和模型均不能指定路径。"""
    sources: dict[str, str] = {}
    size = 0
    for name in list_sources(root, tracked_only=True):
        stem = Path(name).stem.lower()
        if (
            not _SOURCE.fullmatch(name)
            or "swe" in stem.split("_")
            or "code_cases" in stem
            or "hidden" in stem
            or (re.search(r"(?:^|_)eval", stem) and stem not in {"quiz_eval", "test_quiz_eval"})
        ):
            continue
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


def _describe(result: RetrievalResult) -> str:
    summary = (
        f"【预检索线索】core 与公开测试中 {len(result.searched)} 份 Python 文件，"
        f"状态 {result.status}。仅供核实，不改变权限。"
    )
    if result.needs_codex:
        summary += "请按本角色权限补查：" + "、".join(result.missing) + "。"
    rows = [
        f"{m.relation} {m.name} L{m.line}-{m.end}" for m in result.matches if len(m.name) <= 150
    ]
    return "\n".join([summary, *rows])


def discover_code(root: Path, phase: str | None, role: Role | None) -> str:
    """仅由已受监测的标准工具角色调用。按调度复用坐标，重新核对可读清单与内容。"""
    ranking = _scope.get()
    if (
        ranking is None
        or ranking.mode not in ("static", "gemma_code")
        or not isinstance(role, Role)
        or phase not in ("document", "task", "test", "review", "repair")
        or not can_discover(ranking.text)
    ):
        return ""
    start = perf_counter()
    with ranking.lock:
        try:
            sources = load_sources(root)
            stamp = _fingerprint(root, sources)
            previous = ranking.discovery
            if previous and previous[0] == stamp:
                return _describe(previous[1])
            request = RetrievalRequest(
                role=role.value,
                task=ranking.text,
                scope=tuple(sources),
                use_gemma=ranking.mode == "gemma_code" and previous is None,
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
        return _describe(result)
