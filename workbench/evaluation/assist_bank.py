"""Gemma 辅助题库。只加载判分资料和核验标注，不运行模型。"""

from collections import Counter
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from workbench.context.code_map import _build_evidence_cards
from workbench.context.role_evidence import _candidates
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.retrieval.index import SourceIndex, _is_test
from workbench.retrieval.query import can_discover
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.retrieval_scope import load_sources

from . import evidence_eval, retrieval_eval
from .assist_search import SearchCase
from .evidence_eval import EvidenceCase
from .evidence_report import Audience, Split, case_ids
from .quiz_models import normalized
from .retrieval_eval import Case

_ROOT = Path(__file__).resolve().parents[2]


class HandoffCase(BaseModel):
    """已交接位置仅用来核对缺口，不能借此扩大候选范围。"""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    id: str
    role: Audience
    task: str = Field(min_length=1, max_length=4096)
    known: str
    handoff: list[str] = Field(min_length=3, max_length=8)
    expected: list[str] = Field(max_length=3)
    reason: str = Field(min_length=1)

    def check_cards(self, index: SourceIndex) -> None:
        if (
            self.known not in index.local_python
            or self.known in self.handoff
            or not set(self.handoff) <= index.local_python.keys()
            or not set(self.expected) <= set(self.handoff)
            or len(set(self.expected)) != len(self.expected)
        ):
            raise ValueError(f"{self.id} 已交接位置、候选或补选标注无效")
        _build_evidence_cards(self.task, [index.symbols[key] for key in self.handoff])


type Item = Case | EvidenceCase | SearchCase | HandoffCase


def _ids(group: str, end: int, start: int = 1) -> list[str]:
    return [f"{group}{number:02}" for number in range(start, end + 1)]


def _read(name: str) -> bytes:
    return read_snapshot(Path(__file__).with_name(name), 128 * 1024)


def _load[T: Item](name: str, adapter: TypeAdapter[list[T]], ids: list[str]) -> list[T]:
    rows = adapter.validate_python(parse_unique_json(_read(name).decode()))
    by_id = {row.id: row for row in rows}
    if len(rows) != len(by_id) or set(by_id) != set(ids):
        raise ValueError(f"{name} 题号不全或重复")
    return [by_id[key] for key in ids]


def _files(item: Item) -> set[str]:
    if isinstance(item, SearchCase):
        return set(item.paths)
    if isinstance(item, Case):
        keys = [*item.expected, item.caller, item.test]
    elif isinstance(item, EvidenceCase):
        keys = [item.primary, item.related, *item.handoff]
    else:
        keys = [item.known, *item.handoff]
    return {key.partition(":")[0] for key in keys if key}


def _check_partition(bank: dict[str, Item], reserved: set[str]) -> None:
    used: dict[bool, set[str]] = {True: set(), False: set()}
    seen: dict[str, set[str]] = {}
    for key, item in bank.items():
        used[key in reserved].update(_files(item))
        task = normalized(item.question if isinstance(item, Case) else item.task)
        # 同一需求只允许在角色专题按不同角色分别标注。
        role = item.role if key.startswith("E") and isinstance(item, EvidenceCase) else ""
        roles = seen.setdefault(task, set())
        if not task or (roles and (not role or "" in roles or role in roles)):
            raise ValueError(f"{key} 题面为空或重复")
        roles.add(role)
    if used[True] & used[False]:
        raise ValueError("诊断卷与留出卷标注文件重叠")


def _assemble(sources: dict[str, str]) -> tuple[dict[str, Item], set[str]]:
    index = SourceIndex(sources)
    raw = _read("evidence-cases.json")
    old = {
        c.id: c
        for split in ("diagnostic", "holdout")
        for c in evidence_eval.validate_bank(raw, index, split)
    }
    original = retrieval_eval.validate_cases(_read("retrieval-cases.json"), index.symbols)
    retrieval = {c.id: c for c in original}
    # 合卷使用路由的直接调用坐标。独立检索卷保留旧题面指纹供历史排名回读。
    additions = retrieval_eval.validate_cases(_read("assist-queries.json"), index.symbols)
    revised = {c.id: c for c in additions}
    if revised.keys() != {*_ids("T", 19), "R01", "R03"}:
        raise ValueError("辅助检索题号不全或出现未知题号")
    retrieval.update({key: revised[key] for key in ("R01", "R03")})
    queries = [revised[key] for key in _ids("T", 19)]
    if any(
        len(c.expected) != 1
        or c.expected[0] not in index.local_python
        or _is_test(c.expected[0].partition(":")[0])
        or c.caller is not None
        or c.test is not None
        or not can_discover(c.question)
        for c in queries
    ):
        raise ValueError("新增语义题须有唯一目标并通过预检索范围检查")
    roles = _load(
        "assist-roles.json", TypeAdapter(list[EvidenceCase]), _ids("B", 24, 13) + _ids("C", 30, 13)
    )
    for case in roles:
        evidence_eval._check_case(case, index)
    for case in [*old.values(), *roles]:
        if case.related:
            pool = _candidates(index, [index.symbols[case.primary]], case.task)
            if case.related not in {symbol.name for _, symbol in pool}:
                raise ValueError(f"{case.id} 关联标注不在角色候选中")
            _build_evidence_cards(case.task, [symbol for _, symbol in pool])

    searches = _load("assist-search.json", TypeAdapter(list[SearchCase]), _ids("C", 30))
    for search in searches:
        search.selection(sources)
    handoffs = _load("assist-handoff.json", TypeAdapter(list[HandoffCase]), _ids("F", 20, 9))
    for handoff in handoffs:
        handoff.check_cards(index)

    # 按原题号而非 JSON 行序映射。保留原生题号供旧判分器识别题型。
    semantic = _ids("B", 6) + ["B08"]
    exact = ["P01", *_ids("S", 5), *_ids("H", 4), *_ids("A", 2)]
    groups: dict[str, list[Item]] = {
        "A": [*(retrieval[k] for k in semantic), *queries, *(retrieval[k] for k in _ids("N", 4))],
        "B": [
            *(retrieval[k] for k in exact),
            *(old[k] for k in _ids("A", 8) + _ids("D", 12) + _ids("F", 8)),
        ],
        "C": list(searches),
        "D": [*(retrieval[k] for k in _ids("R", 6)), *(old[k] for k in _ids("B", 12)), *roles[:12]],
        "E": [*(old[k] for k in _ids("C", 12)), *roles[12:]],
        "F": [*(old[k] for k in _ids("E", 8)), *handoffs],
    }
    bank = {
        f"{group}{number:02}": item
        for group, items in groups.items()
        for number, item in enumerate(items, 1)
    }
    held = set(case_ids("holdout"))
    reserved = {k for k, v in bank.items() if isinstance(v, EvidenceCase) and v.id in held}
    _check_partition(bank, reserved)
    return bank, reserved


def load_cases(split: Split) -> dict[str, Item]:
    """按稳定外部编号取一卷。内部对象含参考答案，仅供判分端使用。"""
    if split not in ("diagnostic", "holdout"):
        raise ValueError("未知辅助题库分卷")
    bank, reserved = _assemble(load_sources(_ROOT, include_frontend=False))
    return {k: v for k, v in bank.items() if (k in reserved) == (split == "holdout")}


if __name__ == "__main__":
    cases, held_out = _assemble(load_sources(_ROOT, include_frontend=False))
    print("辅助题库校验通过", dict(Counter(k[0] for k in cases)))
    print("诊断", len(cases) - len(held_out), "留出", len(held_out))
