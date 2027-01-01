"""原宿主对照两份正式返修原件。只读辅助复评，不改变签收、授权或调度。"""

import sqlite3
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from workbench.agents.pilot_investigation import _Line
from workbench.agents.pilot_tester import PilotCheckId

from .pilot_codex import is_codex_candidate
from .pilot_investigation import (
    PilotInvestigationReceipt,
    _audit_ids,
    _failed_ids,
    _rows,
)
from .pilot_repair import _has_repair_column, _has_repairs, claimed_mixed_repair
from .pilot_review import PilotReviewSnapshot, _get_review
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_test_checks import verify_result_budget
from .pilot_tester import _IDS, _RESULTS, PilotTesterRun, PilotTesterSnapshot
from .task_store import TaskConflictError, read_store_snapshot, table_exists


class _Evidence(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        revalidate_instances="always",
        hide_input_in_errors=True,
    )


class RepairFinding(_Evidence):
    """原宿主核实的单项事实。以完整回执保留同轮所有缺陷及处置。"""

    test: PilotTesterSnapshot
    review: PilotReviewSnapshot | None = Field(default=None, repr=False)
    receipt: PilotInvestigationReceipt | None = Field(repr=False)
    defect_id: PilotCheckId
    trigger: _Line
    consumer: _Line
    commitment: _Line
    decision: _Line
    correction: _Line
    evidence: _Line


class RepairContrast(_Evidence):
    """经理对两项原因假设的独立对照。条件或观察点变化后须重新比对。"""

    earlier: RepairFinding = Field(repr=False)
    later: RepairFinding = Field(repr=False)
    alternative: _Line
    counterexample: _Line
    observation: _Line
    coverage: Literal["common", "separate"]


class Retest(_Evidence):
    """首次修订后，宿主确认确实覆盖原触发条件的目标检查与观察依据。"""

    original: RepairFinding = Field(repr=False)
    test: PilotTesterSnapshot
    check_id: PilotCheckId
    trigger: _Line
    evidence: _Line


type Relation = Literal["same", "different", "related", "insufficient"]
type Course = Literal["persistent", "recurrent", "unknown"]


@dataclass(frozen=True, slots=True)
class RepairComparison:
    earlier: RepairFinding
    later: RepairFinding
    contrast: RepairContrast | None
    retest: Retest | None
    relation: Relation
    course: Course
    reason: str


@dataclass(frozen=True, slots=True)
class _Round:
    test: PilotTesterSnapshot
    revision: str
    tree: str
    review: PilotReviewSnapshot | None


def _history(db: sqlite3.Connection, task: str) -> list[_Round]:
    """只取已退回且有修订树的正式轮次。前置断言重送不占返修轮。"""
    history = []
    # 独立只读时，另调历史查询入口会新开连接。所有归档均从已核实归属的快照取。
    native = (
        _has_repairs(db)
        and db.execute(
            "SELECT 1 FROM pilot_repair_runs WHERE task_id=? LIMIT 1", (task,)
        ).fetchone()
    )
    if is_codex_candidate(db, task):
        if native:
            raise TaskConflictError("任务同时存在两路修订")
        if not db.execute(
            "SELECT 1 FROM pragma_table_info('pilot_codex_candidates') WHERE name='preflight'"
        ).fetchone():
            raise TaskConflictError("旧直连记录无法区分前置失败")
        rows = db.execute(
            "SELECT call_id,tree,returned,preflight FROM pilot_codex_candidates "
            "WHERE task_id=? ORDER BY rowid",
            (task,),
        ).fetchall()
        for (previous, tree, raw, preflight), (revision, updated, *_) in pairwise(rows):
            if raw is None:
                continue
            test = PilotTesterSnapshot.model_validate_json(raw)
            if preflight is not None or (test.run.developer_call_id, test.run.candidate_tree) != (
                previous,
                tree,
            ):
                raise TaskConflictError("原候选与直连退回不符")
            review = _get_review(db, task, test_call_id=test.run.call_id)
            history.append(_Round(test, revision, updated, review))
    elif native:
        if not all(
            _has_repair_column(db, key) for key in ("ready_candidate_tree", "audit_call_id")
        ):
            raise TaskConflictError("原生记录缺修订或审查引用")
        records = db.execute(
            "SELECT round_number,developer_call_id,test_call_id,candidate_tree,check_ids,"
            "results,audit_call_id,repair_call_id,ready_candidate_tree FROM pilot_repair_runs "
            "WHERE task_id=? AND state='claimed' ORDER BY round_number",
            (task,),
        )
        for index, row in enumerate(records, 1):
            number, developer, call, failed, ids, results, audit, revision, ready = row
            if number != index or not revision or not ready:
                break
            run = PilotTesterRun(
                task_id=task,
                developer_call_id=developer,
                call_id=call,
                candidate_tree=failed,
                check_ids=_IDS.validate_json(ids, strict=True),
            )
            review = _get_review(db, task, test_call_id=run.call_id)
            if audit != (review.run.call_id if review else None):
                raise TaskConflictError("原生审查引用不符")
            test = PilotTesterSnapshot(
                run=run,
                state="passed" if review else "failed",
                results=_RESULTS.validate_json(results, strict=True),
            )
            history.append(_Round(test, revision, ready, review))
    if len({item.test.run.call_id for item in history}) != len(history):
        raise TaskConflictError("独测编号跨版冲突")
    return history


def _verify_test(db: sqlite3.Connection, task: str, record: _Round) -> tuple[str, ...]:
    """历史轮已不在当前独测行。核对归档与相同调用的逐项原始进度和预算。"""
    test = record.test
    run, results = test.run, test.results
    if run.task_id != task or not results or run.candidate_tree == record.tree:
        raise TaskConflictError("缺少可比失败候选")
    checks = set(run.check_ids)
    if (
        len(checks) != len(run.check_ids)
        or len(checks) != len(results)
        or checks != {item.check_id for item in results}
        or any(item.outcome == "unverified" for item in results)
    ):
        raise TaskConflictError("缺少完整独测证据")
    row = db.execute(
        "SELECT budget,results FROM pilot_test_progress WHERE task_id=? "
        "AND developer_call_id=? AND candidate_tree=? AND call_id=?",
        (task, run.developer_call_id, run.candidate_tree, run.call_id),
    ).fetchone()
    if not row or not row[1]:
        raise TaskConflictError("缺少原独测进度")
    verify_result_budget(db, run, results, (row[0], _RESULTS.validate_json(row[1], strict=True)))
    if test.state == "failed" and record.review is None:
        return _failed_ids(results)
    if (
        test.state != "passed"
        or record.review is None
        or any(i.outcome != "passed" for i in results)
    ):
        raise TaskConflictError("独测与审查来源不一致")
    if record.review.state == "blocked" and not is_codex_candidate(db, task):
        if mixed := claimed_mixed_repair(db, task, record.revision):
            return mixed[1].defect_ids
    return _audit_ids(
        db, task, run.developer_call_id, run.candidate_tree, run.call_id, record.review.run.call_id
    )


def _locate(
    db: sqlite3.Connection, task: str, history: list[_Round], finding: RepairFinding
) -> int:
    receipt = finding.receipt
    if receipt is None or receipt.task_id != task:
        raise TaskConflictError("缺少原任务调查")
    original = receipt.investigation
    for index, item in enumerate(history):
        if item.revision != receipt.call_id:
            continue
        ids = _verify_test(db, task, item)
        # 按修订号取全量，不能先过滤掉错树或错前序的调查项。
        signed = db.execute(
            "SELECT developer_call_id,candidate_tree,defect_id,outcome,digest "
            "FROM pilot_investigations WHERE task_id=? AND call_id=?",
            (task, item.revision),
        ).fetchall()
        expected = {(original.developer_call_id, item.tree, *row) for row in _rows(original)}
        if (
            item.tree == receipt.candidate_tree
            and item.test == finding.test
            and item.review == finding.review
            and item.test.run.developer_call_id == original.developer_call_id
            and finding.defect_id in ids
            and set(ids) == {entry.defect_id for entry in original.items}
            and len(signed) == len(expected)
            and set(signed) == expected
        ):
            return index
    raise TaskConflictError("原件与签收记录不符")


def _has_revision_chain(rounds: list[_Round]) -> bool:
    """每轮实际签收的修订须与下一轮执行完整检查的版本相连。"""
    for previous, current in pairwise(rounds):
        run = current.test.run
        if (
            previous.revision != run.developer_call_id
            or previous.tree != run.candidate_tree
            or previous.test.run.check_ids != run.check_ids
        ):
            return False
    return True


def compare_repairs(
    earlier: RepairFinding,
    later: RepairFinding,
    *,
    contrast: RepairContrast | None = None,
    retest: Retest | None = None,
) -> RepairComparison:
    """按原件比对。调用方独立核实语义、反例及观察依据，不从排查措辞推断。"""
    require_pilot_host()
    earlier, later = RepairFinding.model_validate(earlier), RepairFinding.model_validate(later)
    if contrast is not None:
        contrast = RepairContrast.model_validate(contrast)
    if retest is not None:
        retest = Retest.model_validate(retest)

    def result(relation: Relation, reason: str, course: Course = "unknown") -> RepairComparison:
        return RepairComparison(earlier, later, contrast, retest, relation, course, reason)

    task = earlier.test.run.task_id
    with read_store_snapshot() as db:
        if db is None or not has_recorded_submission(db, task, get_pilot_owner()):
            raise PermissionError("无法核实原任务宿主")
        if not table_exists(db, "pilot_test_progress") or not table_exists(
            db, "pilot_investigations"
        ):
            return result("insufficient", "缺少逐项原件")
        try:
            history = _history(db, task)
            left = _locate(db, task, history, earlier)
            right = _locate(db, task, history, later)
            if left >= right:
                return result("insufficient", "缺陷重复或先后次序不符")
            if contrast is None:
                return result("related", "缺少可区分另一种解释的对照")
            if contrast.earlier != earlier or contrast.later != later:
                return result("insufficient", "对照与本次核实的事实不符")
            decision = earlier.decision == later.decision
            correction = earlier.correction == later.correction
            if contrast.coverage == "separate" and not decision and not correction:
                return result("different", "对照证实决策点及所需修正各异，分别保留")
            if not (
                decision
                and correction
                and earlier.commitment == later.commitment
                and contrast.coverage == "common"
            ):
                return result("related", "缺少一致承诺、决策及共同修正的对照支持")
            # 审查 D1 与同名独测没有对应关系。没有可绑定的原断言，不据旁项推断复验。
            if (
                retest
                and not earlier.review
                and not later.review
                and retest.original == earlier
                and earlier.defect_id == later.defect_id == retest.check_id
                and earlier.consumer == later.consumer
                and earlier.trigger == later.trigger == retest.trigger
            ):
                revised = history[left + 1]
                if (
                    retest.test == revised.test
                    and _has_revision_chain(history[left : right + 1])
                    and retest.evidence not in (earlier.evidence, later.evidence)
                ):
                    # 首尾已经逐项核实。中间可因别项独测失败或审查退回，
                    # 复发只看已签收的同条件目标检查，不用整版处置替代。
                    for intermediate in history[left + 1 : right]:
                        _verify_test(db, task, intermediate)
                    outcomes = {item.check_id: item.outcome for item in revised.test.results or ()}
                    observed = outcomes.get(retest.check_id)
                    if observed == "failed" and left + 1 == right:
                        return result(
                            "same", "相邻修订仍未通过同条件复验，复评共同决策点", "persistent"
                        )
                    if (
                        observed == "passed"
                        and left + 1 < right
                        and history[left].tree != later.test.run.candidate_tree
                    ):
                        return result(
                            "same", "修订后同条件复验通过，后续另一版再次失败", "recurrent"
                        )
            return result("same", "共同修正有对照支持，持续或复发尚缺可比复验")
        except (TaskConflictError, ValueError):
            return result("insufficient", "缺少相符的失败、修订或调查原件，保留各项待查")
