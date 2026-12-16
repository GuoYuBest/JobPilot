"""在同一个岗位库事务内确定身份、更新当前值并追加本次证据。"""

from dataclasses import dataclass

from backend.logger import get_logger

from .job_records import DuplicateRelation, Job, JobImport, JobSnapshot, JobSource
from .job_store import JobStore
from .job_transaction import JobConflictError, JobTransaction

_logger = get_logger("jobs")


@dataclass(frozen=True, slots=True)
class JobImportResult:
    """已提交的标准岗位、稳定入口和本次快照。"""

    job: Job
    source: JobSource
    snapshot: JobSnapshot


def _resolve_job(tx: JobTransaction, item: JobImport, source: JobSource | None) -> Job | None:
    if source:
        existing = tx.get_job(source.job_id)
        if existing is None or source.kind != item.kind:
            raise JobConflictError("入口归属或来源类型不一致，请核对")
        return existing
    return tx.find_identity_match(
        company=item.parsed.company.value,
        employer_job_id=item.employer_job_id,
        official_url=item.official_url,
    )


def apply_snapshot(
    job: Job | None, item: JobImport | JobSnapshot, *, is_latest: bool = True
) -> tuple[Job, bool]:
    """导入和拆分共用字段规则。第二项表示是否给已有岗位补充了身份。"""
    if isinstance(item, JobSnapshot):
        item.validate_identity()
    parsed = item.parsed
    if job is None:
        assert parsed.title.value is not None  # 已通过身份校验。
        return (
            Job(
                title=parsed.title.value,
                company=parsed.company.value,
                city=parsed.city.value,
                employer_job_id=item.employer_job_id,
                official_url=item.official_url,
            ),
            False,
        )

    additions: dict[str, object] = {}
    for name, current, incoming in (
        ("company", job.company, parsed.company.value),
        ("employer_job_id", job.employer_job_id, item.employer_job_id),
        ("official_url", job.official_url, item.official_url),
    ):
        if incoming is None or incoming == current:
            continue
        if current is not None:
            raise JobConflictError("招聘主体、企业编号或官方详情有冲突，请核对")
        additions[name] = incoming

    has_new_identity = bool(additions)
    if is_latest:
        additions.update(title=parsed.title.value, city=parsed.city.value or job.city)
    return job.model_copy(update=additions), has_new_identity


def _save_current(tx: JobTransaction, item: JobImport, job: Job | None) -> Job:
    latest = tx.get_latest_snapshot(job.job_id) if job else None
    is_latest = latest is None or item.collected_at >= latest.collected_at
    job, has_new_identity = apply_snapshot(job, item, is_latest=is_latest)
    if has_new_identity:
        # 单次采集可能只给出一半身份。补齐后再次检查，不能抢占其他岗位的编号。
        match = tx.find_identity_match(
            company=job.company, employer_job_id=job.employer_job_id, official_url=job.official_url
        )
        if match and match.job_id != job.job_id:
            raise JobConflictError("入口与官方身份指向不同岗位，请核对")

    return tx.save_job(job) if is_latest or has_new_identity else job


def import_job(store: JobStore, item: JobImport) -> JobImportResult:
    """每次成功都追加快照。提交结果未知时按 item.snapshot_id 回查，禁止自动重试。"""
    item = JobImport.model_validate(item)
    with store.transaction() as tx:
        source = (
            tx.find_source(item.platform, item.platform_job_id) if item.platform_job_id else None
        )
        job = _save_current(tx, item, _resolve_job(tx, item, source))
        is_new_source = source is None
        if source is None:
            source = JobSource(
                job_id=job.job_id,
                kind=item.kind,
                platform=item.platform,
                platform_job_id=item.platform_job_id,
                source_url=item.source_url,
            )
            tx.add_source(source)
        snapshot = JobSnapshot(
            snapshot_id=item.snapshot_id,
            source_id=source.source_id,
            source_url=item.source_url,
            employer_job_id=item.employer_job_id,
            official_url=item.official_url,
            collected_at=item.collected_at,
            published_at=item.published_at,
            updated_at=item.updated_at,
            raw_text=item.raw_text,
            parsed=item.parsed,
        )
        tx.add_snapshot(snapshot)
        candidates = tx.list_duplicate_candidates(job)
        for other_id in candidates:
            tx.add_relation(
                DuplicateRelation(
                    job_id=job.job_id,
                    other_job_id=other_id,
                    status="suspected",
                    evidence="公司、标题和城市相同，缺少可合并的共同官方身份",
                    recorded_at=item.collected_at,
                )
            )
    _logger.info("岗位导入完成 | 新增入口=%d | 新增疑似关系数=%d", is_new_source, len(candidates))
    return JobImportResult(job, source, snapshot)
