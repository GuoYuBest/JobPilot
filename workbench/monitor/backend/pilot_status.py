"""只读投影 Pilot 原任务的阶段和恢复条件，不授予执行权限。"""

import logging
import sqlite3
from datetime import datetime
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from workbench.logger.llm_log import PILOT_REQUEST_ID, PILOT_STAGE_MESSAGES
from workbench.workflow.desktop_delivery import _fetch_delivery
from workbench.workflow.intent.work_plan import MAX_REPAIR_ROUNDS
from workbench.workflow.pilot_codex import is_codex_candidate
from workbench.workflow.pilot_developer import _COMMIT
from workbench.workflow.pilot_pages import page_statuses
from workbench.workflow.pilot_review import PilotReviewSnapshot, read_interrupted_review
from workbench.workflow.pilot_review_detail import ReviewBlockDetail
from workbench.workflow.pilot_state import PilotStage, PilotState, read_recorded_stage
from workbench.workflow.task_store import (
    TASK_ID_PATTERN,
    TaskConflictError,
    read_store_snapshot,
    table_exists,
)

_Stage = Literal["plan", "manager", "review", "codex", "developer", "tester"]
_State = Literal["unknown", "success", "failed", "blocked", "running"]
_logger = logging.getLogger("uvicorn.monitor")
_VERIFY = "请原宿主核实原调用和回执，不要重复派发。"
_RESUBMIT = "请原宿主核对本轮授权，修订停写后提交新候选，重新独测和只读审查。"


class PilotStatus(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    request_id: str = Field(pattern=f"^{TASK_ID_PATTERN}$")
    stage: _Stage
    state: _State
    label: str = Field(min_length=1, max_length=128)
    recovery: str | None = Field(min_length=1, max_length=512)
    automatic_repairs: int = Field(ge=0)
    manual_repairs: int = Field(ge=0)
    unclassified_repairs: int = Field(ge=0)


class _Progress(NamedTuple):
    stage: _Stage
    state: _State
    label: str
    recovery: str | None = None


_UNKNOWN = _Progress("plan", "unknown", "任务记录待核实", _VERIFY)
_PLANNING = {
    "unconfirmed": _Progress("plan", "unknown", "规划结果待核实", _VERIFY),
    "manager": _Progress("manager", "unknown", "待核实项目经理回执", _VERIFY),
    "reviewing": _Progress("review", "unknown", "规划复核结果待核实", _VERIFY),
    "review_failed": _Progress("review", "failed", "规划复核失败"),
    "approved": _Progress("review", "unknown", "规划复核通过，未记录开发接手"),
}
_AUDIT_RECOVERY = {
    "output_budget_raised": "核实原审查已退出，并提高获批的工具输出预算。",
    "tool_restored": "核实原审查已退出，检查工具已恢复。",
    "evidence_restored": "核实原审查已退出，补齐同一候选的审查证据。",
}


def _review_message(review: PilotReviewSnapshot, recovery: str | None) -> str:
    detail = review.block_detail
    if detail is None and review.block_reason:
        detail = ReviewBlockDetail(category=review.block_reason)
    reason = detail.describe() if detail else "历史记录未保存原因，需人工核实。"
    if detail and detail.category == "mixed":
        return reason + "请原宿主人工核对同次审查的失败与受阻项，不可直接续审、补证或返修。"
    step = _AUDIT_RECOVERY.get(recovery or "")
    if recovery == "manual_check" and detail:
        if detail.category == "missing_test":
            return (
                reason + "请原宿主按场景记录补测核对，测试文件变更后须重新完整独测，不可直接续审。"
            )
        if detail.category in ("missing_evidence", "missing_runtime"):
            return (
                reason + "不可直接续审。原宿主须确认退出，核实同候选已完成的验证与原件后按项补证。"
            )
    if step:
        return reason + step + "核对原授权、调用和候选，满足条件后可续审。"
    return reason + "请人工核实原审查和已有回执，不可直接续审。"


def _desktop_progress(db: sqlite3.Connection, task_id: str) -> _Progress | None:
    """旧直连没有验收调用号。只核实同号同宿主的桌面终态及其交付登记。"""
    if not table_exists(db, "desktop_tasks"):
        return None
    row = db.execute(
        "SELECT d.status, d.finished_at, d.commit_id FROM desktop_tasks d "
        "JOIN pilot_submissions p ON d.task_id=p.task_id AND d.owner=p.owner "
        "WHERE d.task_id=?",
        (task_id,),
    ).fetchone()
    if not row:
        return None
    status, finished, commit = row
    if status == "completed" and commit and table_exists(db, "desktop_deliveries"):
        receipt = _fetch_delivery(db, commit)
        if receipt and receipt.recorded_at == datetime.fromisoformat(finished):
            return _Progress("codex", "success", "桌面 Codex 已交付")
    if status == "failed":
        return _Progress("codex", "failed", "桌面开发失败")
    if status == "cancelled":
        return _Progress("codex", "blocked", "桌面开发已取消")
    if status == "started":
        return _Progress("codex", "unknown", "桌面已开工，结果待核实", _VERIFY)
    return _Progress("codex", "unknown", "桌面交付待核实", _VERIFY)


def _acceptance(state: PilotState, developer: _Stage) -> _Progress:
    """恢复动作沿用工作流判定。多重原因只使用日志白名单中的固定说明。"""
    phase, reason, recovery = state.phase, state.reason, state.recovery
    if state.preflight_failures:
        message = PILOT_STAGE_MESSAGES.get(
            f"pilot.preflight.initial.{reason}.blocked", "修复失败项"
        )
        return _Progress(developer, "failed", "预检断言失败，待修订", message + "。" + _RESUBMIT)
    if phase == "preflight":
        if reason:
            message = PILOT_STAGE_MESSAGES.get(f"pilot.preflight.initial.{reason}.blocked", _VERIFY)
            return _Progress("tester", "blocked", "首次独测预检受阻", message)
        if recovery == "recheck_before_claim":
            return _Progress("tester", "unknown", "预检已通过，待认领独测", "认领前须重新预检。")
        return _Progress(developer, "unknown", "已送验，待独测预检")
    if phase == "tester":
        if reason == "unknown":
            return _Progress("tester", "unknown", "独测结果待核实", _VERIFY)
        if reason == "interrupted":
            return _Progress("tester", "failed", "独立测试已中断")
        message = PILOT_STAGE_MESSAGES.get(f"pilot.tester.{reason}.blocked", "独测证据待核实")
        if state.retry_of:
            return _Progress("tester", "blocked", "续测受阻", message + "。不可再次续测。")
        step = (
            "核实进程已退出、故障排除、原候选、清单、预算和授权后可同候选续测一次。"
            if recovery == "verify_recovery_and_budget"
            else "须人工核实，不可直接续测。"
        )
        return _Progress("tester", "blocked", "独立测试受阻", message + "。" + step)
    if phase == "review":
        if reason == "coverage_returned":
            return _Progress(
                developer,
                "unknown",
                "已接回补测，待重新送验",
                "仅修改核准测试文件，停写后同号完整独测并重新审查。",
            )
        if not state.review:
            return _Progress("tester", "unknown", "独测已通过，待只读审查")
        if reason == "unknown":
            return _Progress("tester", "unknown", "只读审查结果待核实", _VERIFY)
        if reason == "review_defects":
            return _Progress("tester", "blocked", "审查缺陷待核实", "请人工核实缺陷定位。")
        return _Progress(
            "tester", "blocked", "只读审查受阻", _review_message(state.review, recovery)
        )
    if phase == "repair":
        if reason == "codex_returned":
            return _Progress("codex", "running", "已退回 Codex 修订", _RESUBMIT)
        if reason == "repair_stopped":
            return _Progress(developer, "blocked", "自动返修已停止")
        if reason == "decision_pending":
            return _Progress(developer, "unknown", "返修决定待核实", _VERIFY)
        if reason == "repair_approved":
            return _Progress(developer, "unknown", "返修已批准，待开发认领")
        issue = "只读审查发现缺陷" if reason == "review_defects" else "独立测试失败"
        if recovery == "manual_approval":
            if state.is_direct:
                return _Progress(
                    developer,
                    "blocked",
                    issue + "，待人工批准",
                    "超出自动返修额度，须逐次核实本轮授权。",
                )
            return _Progress(developer, "blocked", issue + "，自动返修额度已用尽")
        return _Progress("tester", "failed", issue, "核实缺陷定位、原范围和本轮返修授权。")
    if phase == "delivery":
        return _Progress(developer, "unknown", "只读审查已通过，待交付", "核实同一候选的交付提交。")
    return _UNKNOWN


def _progress(
    db: sqlite3.Connection, task_id: str, planning: str, saved: PilotStage, developer: _Stage
) -> _Progress:
    phase = saved.phase
    if planning == "failed":
        return _Progress("plan", "failed", "规划失败")
    if planning not in ("unconfirmed", "decision_recorded"):
        return _UNKNOWN
    if saved.state:
        state = saved.state
        if state.phase == "review" and not state.review and state.test:
            pages = page_statuses(db, state.test.run)
            missing = sorted({p.criterion for p in pages if p.pending})
            if missing:
                return _Progress(
                    "tester",
                    "blocked",
                    "独测已通过，待页面验证",
                    "验收项 " + "、".join(missing) + " 缺少目标产物关联的直达与刷新实测。"
                    "请原桌面宿主核实并交回浏览器证据，再送审。",
                )
        return _acceptance(saved.state, developer)
    if phase in ("clarify", "stop"):
        reviewed = db.execute(
            "SELECT 1 FROM pilot_planning WHERE task_id=? AND review_status IS NOT NULL",
            (task_id,),
        ).fetchone()
        label = "等待需求澄清" if phase == "clarify" else "已停止交接"
        return _Progress("review" if reviewed else "plan", "blocked", label)
    if (
        planning == "decision_recorded"
        and saved.run is None
        and phase in ("unconfirmed", "approved", "developing", "completed")
        and (desktop := _desktop_progress(db, task_id))
    ):
        return desktop
    if phase in _PLANNING:
        return _PLANNING[phase]
    if phase == "completed":
        if saved.run and saved.commit_id and _COMMIT.fullmatch(saved.commit_id):
            return _Progress(developer, "success", "已交付")
        return _Progress(developer, "unknown", "交付凭据待核实", _VERIFY)
    if phase == "claimed":
        return _Progress(developer, "unknown", "开发已认领，待核实启动", _VERIFY)
    if phase in ("started", "developing"):
        return _Progress(developer, "unknown", "开发已接手，结果待核实", _VERIFY)
    if phase == "interrupted":
        audit = read_interrupted_review(db, saved.run) if saved.run else None
        message = "历史审查受阻。" + _review_message(audit, None) if audit else None
        return _Progress(developer, "failed", "开发已中断", message)
    if phase == "blocked":
        return _Progress(developer, "blocked", "开发受阻")
    if phase == "failed":
        return _Progress(developer, "failed", "开发失败")
    return _UNKNOWN


def _repairs(db: sqlite3.Connection, task_id: str, direct: bool) -> tuple[int, int, int]:
    """只计已接回或已认领的返修。超自动上限且无人工回执的历史轮次单列。"""
    if not direct:
        if not table_exists(db, "pilot_repair_runs"):
            return 0, 0, 0
        count = db.execute(
            "SELECT count(*) FROM pilot_repair_runs WHERE task_id=? AND state='claimed'",
            (task_id,),
        ).fetchone()[0]
        return count, 0, 0
    count = db.execute(
        "SELECT count(*) FROM pilot_codex_candidates WHERE task_id=? AND returned IS NOT NULL",
        (task_id,),
    ).fetchone()[0]
    manual = 0
    if table_exists(db, "pilot_manual_repairs"):
        manual, matched = db.execute(
            "SELECT count(*),count(c.call_id) FROM pilot_manual_repairs m "
            "LEFT JOIN pilot_codex_candidates c ON c.task_id=m.task_id "
            "AND c.call_id=m.call_id AND c.returned IS NOT NULL WHERE m.task_id=?",
            (task_id,),
        ).fetchone()
        if manual != matched:
            raise ValueError("人工返修未匹配原候选")
    automatic = min(count - manual, MAX_REPAIR_ROUNDS)
    return automatic, manual, count - manual - automatic


def _read_rows(db: sqlite3.Connection) -> list[PilotStatus]:
    if not table_exists(db, "pilot_submissions"):
        return []
    result = []
    invalid = 0
    rows = db.execute("SELECT task_id,planning_status FROM pilot_submissions ORDER BY rowid DESC")
    for key, planning in rows:
        if not isinstance(key, str) or not PILOT_REQUEST_ID.fullmatch(key):
            invalid += 1
            continue
        automatic = manual = unclassified = 0
        try:
            saved = read_recorded_stage(db, key, planning)
            developer: _Stage = "codex"
            if saved.run:
                direct = saved.state.is_direct if saved.state else is_codex_candidate(db, key)
                developer = "codex" if direct else "developer"
                automatic, manual, unclassified = _repairs(db, key, direct)
            progress = _progress(db, key, planning, saved, developer)
        except (TaskConflictError, ValueError, TypeError, RecursionError, sqlite3.DatabaseError):
            invalid += 1
            progress = _UNKNOWN
        result.append(
            PilotStatus(
                request_id=key,
                stage=progress.stage,
                state=progress.state,
                label=progress.label,
                recovery=progress.recovery,
                automatic_repairs=automatic,
                manual_repairs=manual,
                unclassified_repairs=unclassified,
            )
        )
    if invalid:
        _logger.warning("Pilot 记录待核实 | count=%d", invalid)
    return result


def read_pilot_status() -> list[PilotStatus]:
    """在同一只读快照中投影所有原任务，保留已有事务。"""
    with read_store_snapshot() as db:
        return _read_rows(db) if db is not None else []
