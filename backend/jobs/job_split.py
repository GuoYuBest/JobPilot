"""按选定的原始入口拆分误合并岗位，不改写任何快照或核验记录。"""

from dataclasses import dataclass
from datetime import UTC, datetime

from backend.logger import get_logger

from .job_import import apply_snapshot
from .job_records import DuplicateRelation, Job, JobSplit
from .job_store import JobStore
from .job_transaction import JobConflictError, JobTransaction

_logger = get_logger("jobs")


@dataclass(frozen=True, slots=True)
class JobSplitResult:
    """同一事务提交后的原岗位、新岗位和人工核对结论。"""

    original: Job
    created: Job
    relation: DuplicateRelation


def _rebuild_jobs(tx: JobTransaction, request: JobSplit) -> tuple[Job, Job]:
    current = tx.get_job(request.job_id)
    if current is None or current.revision != request.revision:
        raise JobConflictError("岗位不存在或版本已更新，请重新核对")
    selected = set(request.source_ids)
    if not selected < {source.source_id for source in tx.list_sources(current.job_id)}:
        raise JobConflictError("只能拆出当前岗位的部分入口，且须保留至少一个入口")

    # 两边分别从空白状态重建，防止另一侧曾经提供的字段留在本侧。
    original: Job | None = None
    created: Job | None = None
    for snapshot in tx.list_job_snapshots(current.job_id):
        if snapshot.source_id in selected:
            created, _ = apply_snapshot(created, snapshot)
        else:
            original, _ = apply_snapshot(original, snapshot)
    if original is None or created is None:
        raise JobConflictError("拆分两侧均需要岗位快照，请先核对来源")
    # 团队仅存在于标准岗位，不能推断新岗位的团队。
    return (
        original.model_copy(update=current.model_dump(include={"job_id", "revision", "team"})),
        created.model_copy(update={"job_id": request.new_job_id}),
    )


def split_job(store: JobStore, request: JobSplit) -> JobSplitResult:
    """拆出一个新岗位。提交结果未知时按 request.new_job_id 核对，不自动重试。"""
    request = JobSplit.model_validate(request)
    with store.transaction() as tx:
        original, created = _rebuild_jobs(tx, request)
        original = tx.save_job(original)
        created = tx.save_job(created)
        relation = DuplicateRelation(
            job_id=original.job_id,
            other_job_id=created.job_id,
            status="distinct",
            evidence=request.evidence,
            recorded_at=datetime.now(UTC),
        )
        for source_id in request.source_ids:
            tx.reassign_source(
                source_id,
                from_job_id=original.job_id,
                to_job_id=created.job_id,
                recorded_at=relation.recorded_at,
            )
        tx.add_relation(relation)
    _logger.info("岗位拆分完成 | 移动入口数=%d", len(request.source_ids))
    return JobSplitResult(original, created, relation)
