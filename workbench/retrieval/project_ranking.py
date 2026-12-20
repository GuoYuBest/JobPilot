"""开发请求内复用检索线索。只对调用方已授权的原文打分。"""

import logging
import re
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock
from time import perf_counter
from typing import TYPE_CHECKING

from langchain_text_splitters import RecursiveCharacterTextSplitter

from backend.config.settings import GemmaStages
from workbench.capture import decisions
from workbench.logger import log_event
from workbench.logger.retrieval_metrics import SkipReason
from workbench.models.query_features import extract_features

if TYPE_CHECKING:
    from workbench.retrieval.models import RetrievalResult
    from workbench.tools.retrieval_scope import RoleSelection

    from .code_index import Symbol
    from .semantic_rank import SemanticRanker


def capture_skip(stage: decisions.Stage, reason: SkipReason) -> None:
    """沿用检索日志的判断，只将固定类别写入采集库。"""
    match reason.rpartition("_")[2]:
        case "reuse":
            decisions.skip(stage, "cache")
        case "limit" | "batch":
            decisions.skip(stage, "limit")
        case "scope" | "changed":
            decisions.skip(stage, "scope")
        case "few" | "empty":
            decisions.skip(stage, decisions.NO_OPTIONS)
        case "private" | "gap" | "all":
            decisions.skip(stage, "protected")
        case _:
            decisions.skip(stage, "ineligible")


# 高频环境、交付和格式词不能单独决定主题。
_NOISE = set(
    "jobpilot workbench monitor backend frontend py ts md readme tests test uv venv "
    "api json http "
    "utf fastapi pydantic run code model models store body file 实际 完成 以下 后端 前端 代码 "
    "修改 独立 副本 操作 允许 文件 仅限 新增 更新 目录 依赖 配置 其他 源码 执行 本地 离线 "
    "线验 使用 同步 启动 服务 访问 工作 历史 调用 提交 推送 交付 补丁 模型 记录 已有 时间 "
    "检查 保留 兼容 字段 解析 支持 新增 请求 输出 输入 校验 验证 开发 测试 任务 项目".split()
)
_WORD = re.compile(r"[a-z][a-z0-9]+|(?=([\u3400-\u9fff]{2}))")
_FILENAME = re.compile(r"\b([a-z][a-z0-9_]*)\.(?:py|ts|tsx|js)\b", re.ASCII)
_TEST_LINK = re.compile(r"\[([^\]\r\n]+?)测试\]\([^)]*\)")
_WORKBENCH = re.compile(r"(?<![a-z0-9_./])workbench/monitor/(?:backend|frontend)/")
_MIXED = re.compile(
    r"(?<![a-z0-9_])(?:backend|frontend)(?![a-z0-9_])|"
    r"业务|简历|求职|招聘|职位|岗位|投递|问候|根目录.{0,6}(?:后端|前端)"
)
_NEGATIVE = re.compile(
    r"排除|除外|以外|之外|不|禁止|无需|忽略|跳过|避免|勿|别|\b(?:no|not|exclude|except|skip)\b"
)
_TARGET = re.compile(
    r"修改|只改|调整|修复|优化|检查|核对|限于|限定|只看|仅改|仅在|\b(?:fix|edit|update)\b"
)
# 质量表 Q01–05、Q07、Q09 的独立主题可能只出现在验收原文中，测试短说明无法覆盖。
_QUALITY_SCOPE = re.compile(
    r"归档|实时窗口|连续刷新|保存统计|工具参数|多轮|计时|缓存|token|复测|返工|退回|"
    r"首轮|分派|质量|跨源|请求明细|评测实验|项目待办|基准|参数分支|"
    r"交付确认|重复确认|任务明细|看板|本地实验|历史版本|更换预期|退步场景|"
    r"验收(?:清单|表|文档)|全量|全套|"
    r"(?:全部|所有|逐条|逐项|完整|任何|每|省略|遗漏|删减|裁剪|精简|跳过)"
    r"[^，。；\n]*?(?:验收|用例|场景|测试)|"
    r"(?:验收|测试|场景|用例)[^，。；\n]*?(?:全部|所有|完整|省略|遗漏|删减|裁剪|精简|跳过)",
    re.I,
)
# 子任务行首的通过标准只约束本项。用户原话和“运行全部用例”等范围指令仍须完整核对。
_TASK_CRITERION = re.compile(r"^(?:独立验证)?全部(?:用例通过|验收条件)", re.M)
# 只用于主题冲突判断，仍参与原始章节排序。
_GENERAL_CHECKS = {"版本", "核对", "类型", "状态", "通过", "失败", "重复", "全部", "成功", "python"}
_SPLITTER = RecursiveCharacterTextSplitter(chunk_size=300, chunk_overlap=35)
_scope: ContextVar["_Ranking | None"] = ContextVar("project_ranking", default=None)


def _words(text: str) -> set[str]:
    return {m[1] or m[0] for m in _WORD.finditer(text.casefold())} - _NOISE


def _bm25(query: set[str], rows: list[set[str]]) -> dict[int, float]:
    # FTS 查询仅由分词器产生的字母数字或汉字组成，不接受原始查询语法。
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE corpus USING fts5(terms)")
        db.executemany(
            "INSERT INTO corpus(rowid, terms) VALUES(?, ?)",
            ((i, " ".join(sorted(row))) for i, row in enumerate(rows)),
        )
        expression = " OR ".join(f'"{term}"' for term in sorted(query))
        return dict(
            db.execute(
                "SELECT rowid, -bm25(corpus) FROM corpus WHERE corpus MATCH ?", (expression,)
            )
        )


@dataclass
class _SourceSnapshot:
    digest: bytes
    symbols: dict[str, "Symbol"]
    duplicates: set[str]
    updated: dict[str, int] = field(default_factory=dict)
    selected: tuple[str, ...] = ()


class _Ranking:
    def __init__(
        self, text: str, mode: str, stack: ExitStack, stages: GemmaStages | None = None
    ) -> None:
        self.text = text
        self.mode = mode
        self.stages = stages or GemmaStages.all_enabled()
        self.stack = stack
        self.lock = Lock()
        self.features: tuple[str, ...] | None = None
        self.ranker: SemanticRanker | None = None
        self.source_cache: dict[tuple[str, str], _SourceSnapshot] = {}
        # 仅本次调度内首个开发快照的起行与逐行摘要，按副本和限定名隔离。
        self.initial_lines: dict[tuple[str, str], tuple[int, tuple[bytes, ...]]] = {}
        self.source_picks: tuple[str, str, tuple[Symbol, ...]] | None = None
        # 点名文件与全库定位共享一次机会。即使调用后快照失效，也不重新问模型。
        self.has_used_candidates = False
        self.file_check: bytes | None = None
        # 两个入口各检查一次。仅同一副本、相同点名文件快照能沿用未使用的机会。
        self.candidate_sources: dict[tuple[str, str], bytes] | None = None
        # 工具交付与预检索各自限次。同一请求再次搜索必须能拿到原始回执。
        self.has_filtered_search = False
        self.code_selection: tuple[str, ...] = ()
        self.discovery: tuple[bytes, RetrievalResult, dict[str, Symbol]] | None = None
        self.role_selection: RoleSelection | None = None
        self.cache: dict[bytes, frozenset[int]] = {}

    def _features(self) -> tuple[str, ...]:
        if self.features is None:
            start = perf_counter()
            try:
                self.features = extract_features(self.text)
            except (ValueError, RuntimeError):
                self.features = ()
                log_event("retrieval.fallback", "本机提词失败，使用原文检索", level=logging.WARNING)
            else:
                log_event(
                    "retrieval.extracted",
                    "检索词提取完成",
                    elapsed_ms=(perf_counter() - start) * 1000,
                )
        return self.features

    def _refine(self, query: str, texts: list[str], scores: dict[int, float]) -> None:
        if self.mode in ("gemma", "static", "gemma_code"):
            return
        try:
            if self.ranker is None:
                from .semantic_rank import open_ranker

                self.ranker = self.stack.enter_context(open_ranker())
            semantic = self.ranker.scores(query, texts)
            for i, value in enumerate(semantic):
                if i in scores:
                    scores[i] = scores.get(i, 0.0) * 0.6 + max(0, value) * 0.4
        except (ImportError, OSError, ValueError, RuntimeError):
            self.mode = "gemma"
            log_event("retrieval.lexical", "语义检索不可用，保留词项排序", level=logging.WARNING)
            return
        if self.mode == "rerank":
            indices = sorted(scores, key=lambda i: -scores[i])[:6]
            try:
                values = self.ranker.rerank(query, [texts[i] for i in indices])
            except (ValueError, RuntimeError):
                self.mode = "hybrid"
                log_event("retrieval.hybrid", "精排不可用，保留联合排序", level=logging.WARNING)
                return
            # CrossEncoder 原始分数范围不固定，只取名次。
            for rank, i in enumerate(
                sorted(
                    indices, key=dict(zip(indices, values, strict=True)).__getitem__, reverse=True
                )
            ):
                scores[i] += 0.35 / (rank + 1)

    def select(self, terms: set[str], sections: list[str]) -> frozenset[int]:
        query = terms - _NOISE
        if not query:
            return frozenset()
        features = () if self.mode in ("static", "gemma_code") else self._features()
        focus = _words(" ".join(features)) & query
        identifiers = _words(" ".join(_FILENAME.findall(self.text.casefold()))) & query
        key = sha256(repr((sorted(query), sections)).encode()).digest()
        if key in self.cache:
            return self.cache[key]
        parts = [
            (i, part)
            for i, section in enumerate(sections)
            for part in _SPLITTER.split_text(section)
        ]
        rows = [_words(text) for _, text in parts]
        # 先匹配当轮原话。规划阶段补充的验收描述不能冲淡用户点名的模块。
        primary = query & _words(self.text)
        relevant = (primary or query) & set().union(*rows)
        if not relevant or len(relevant) > 256:
            return frozenset()
        scores = _bm25(relevant, rows)
        if not scores:
            return frozenset()
        if is_workbench_only():
            scoped = {
                i: value
                for i, value in scores.items()
                if "workbench/monitor/" in parts[i][1]
                or re.search(r"工作台|监测", sections[parts[i][0]].splitlines()[0])
                or rows[i] & identifiers
            }
            if scoped:
                scores = scoped
        peak = max(scores.values())
        for i in scores:
            scores[i] = scores[i] / peak + 0.25 * min(2, len(rows[i] & focus))
        # 保留精确标识符，模型只能在原文已有的线索上辅助排序。
        chosen = {parts[i][0] for i in scores if rows[i] & identifiers}
        chosen.update(
            i
            for i, section in enumerate(sections)
            if any(
                label in self.text and _words(label) & relevant
                for label in _TEST_LINK.findall(section)
            )
        )
        phrase = " ".join(sorted(focus | identifiers) or sorted(relevant))[:100]
        self._refine(phrase, [text for _, text in parts], scores)
        cutoff = max(scores.values()) * 0.78
        for i, score in scores.items():
            if score >= cutoff and (len(rows[i] & relevant) >= 2 or rows[i] & focus):
                chosen.add(parts[i][0])
        result = frozenset(chosen)
        if len(self.cache) < 32:
            self.cache[key] = result
        return result


@contextmanager
def retrieval_session(text: str, mode: str, stages: GemmaStages | None = None) -> Iterator[None]:
    """生命周期限定在一次调度内。未启用时沿用原有标题规则。"""
    with ExitStack() as stack:
        token = _scope.set(None if mode == "rules" else _Ranking(text, mode, stack, stages))
        try:
            yield
        finally:
            _scope.reset(token)


def select_sections(terms: set[str], sections: list[str]) -> frozenset[int]:
    ranking = _scope.get()
    if ranking is None or not sections:
        return frozenset()
    with ranking.lock:
        try:
            return ranking.select(terms, sections)
        except sqlite3.Error:
            log_event("retrieval.rules", "本地索引不可用，保留标题规则", level=logging.WARNING)
            return frozenset()


def is_workbench_only() -> bool:
    """仅对原话中明确的监测台目录排除同名的默认业务模块。"""
    ranking = _scope.get()
    if ranking is None:
        return False
    text = ranking.text.replace("\\", "/").casefold()
    if not _WORKBENCH.search(text) or _MIXED.search(_WORKBENCH.sub("", text)):
        return False
    for clause in re.split(r"[，,。；;！？!?\r\n]", text):
        if _WORKBENCH.search(clause) and (_NEGATIVE.search(clause) or not _TARGET.search(clause)):
            return False
    return True


def _matches_topic(term: str, topic: str, evidence: str) -> bool:
    """连词加半个词、通用词加状态谓语都无法独立定题。仅在后文明确不同时排除。"""
    if len(term) == 2 and term[0] in "和及与或":
        pattern = rf"{term}([\u3400-\u9fff]?)"
    elif term[:2] in _GENERAL_CHECKS and term[2:] in {"保持", "维持", "仍为", "变为"}:
        pattern = rf"{term}为?([\u3400-\u9fff]{{2}})?"
    else:
        return True
    expected = set(re.findall(pattern, topic))
    actual = set(re.findall(pattern, evidence))
    return "" in expected or "" in actual or not expected.isdisjoint(actual)


def select_test_guide(
    query: str, topics: tuple[str, ...], *, excluded_cases: str = "", constraints: str = ""
) -> str:
    """仅在本轮明确指定单个监测后端文件、对应唯一测试主题时精简默认说明。"""
    ranking = _scope.get()
    complete = "".join(topics)
    if ranking is None or ranking.mode not in ("static", "gemma_code") or not is_workbench_only():
        return complete
    source = ranking.text.replace("\\", "/").casefold()
    evidence = source + "\n" + (query + "\n" + constraints).replace("\\", "/").casefold()
    paths = re.findall(r"\bworkbench/monitor/backend/([a-z][a-z0-9_]*)\.py\b", source, re.ASCII)
    if (
        len(paths) != 1
        or set(_FILENAME.findall(evidence)) != set(paths)
        or not _FILENAME.search(query.casefold())
        or _QUALITY_SCOPE.search(source)
        or _QUALITY_SCOPE.search(constraints)
        or _QUALITY_SCOPE.search(_TASK_CRITERION.sub("", query))
        or re.search(
            r"\b[a-z]\d{2,}|#|前端|监测接口|工作流|"
            r"tests/(?:readme|acceptance)\.md|conftest\.py|--basetemp",
            evidence,
            re.I | re.A,
        )
    ):
        return complete
    # 复用排序器的文件词项。任务材料只能阻止缩写，不能指定新的主题或读取来源。
    words = _words(paths[0])
    matched = [topic for topic in topics if words & _words(" ".join(_FILENAME.findall(topic)))]
    if len(matched) != 1:
        return complete
    # 任一处明确提及待省略验收仍保留原主题。独立测试是通用角色名。
    if any(
        phrase != "独立测试"
        and phrase in evidence
        and _matches_topic(phrase, excluded_cases, evidence)
        for phrase in re.findall(r"(?=([\u3400-\u9fff]{4}))", excluded_cases)
    ):
        return complete
    other = "".join(topic for topic in topics if topic != matched[0])
    overlaps = (_words(evidence) - _GENERAL_CHECKS) & (_words(other) - _words(matched[0]))
    if any(_matches_topic(term, other, evidence) for term in overlaps):
        return complete
    return matched[0]
