"""依据当前入口的核验记录判断岗位状态，不把采集结果当作开放或关闭证据。"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from backend.logger import get_logger

from .job_records import JobSource, SourceVerification
from .job_store import JobStore

_logger = get_logger("jobs")


@dataclass(frozen=True, slots=True)
class SourceAvailability:
    """最近一次核验与尚未解除的关闭证据分开保留。"""

    source: JobSource
    latest: SourceVerification | None
    closed_by: SourceVerification | None

    @property
    def result_count(self) -> Literal[0, 1] | None:
        """仅计本次核验是否查到这个入口的记录，无法核实返回 None。"""
        if self.latest is None:
            return None
        if self.latest.status == "not_found":
            return 0
        if self.latest.status in ("open", "closed", "stale"):
            return 1
        return None


@dataclass(frozen=True, slots=True)
class JobAvailability:
    """同一事务内读取的岗位及各入口核验情况。"""

    job_id: UUID
    sources: tuple[SourceAvailability, ...]

    @property
    def status(self) -> Literal["closed", "open", "unverified"]:
        if any(
            item.source.kind == "official" and item.closed_by is not None for item in self.sources
        ):
            return "closed"
        if self.sources and all(item.closed_by is not None for item in self.sources):
            return "closed"
        if any(item.latest is not None and item.latest.status == "open" for item in self.sources):
            return "open"
        return "unverified"


def _assess_source(source: JobSource, history: list[SourceVerification]) -> SourceAvailability:
    # 后续失败不能解除明确关闭，旧的开放记录也不能代替最近一次核验。
    confirmed = next(
        (check for check in reversed(history) if check.status in ("open", "closed")), None
    )
    return SourceAvailability(
        source=source,
        latest=history[-1] if history else None,
        closed_by=confirmed if confirmed is not None and confirmed.status == "closed" else None,
    )


def get_job_availability(store: JobStore, job_id: UUID) -> JobAvailability:
    """按当前入口归属汇总。岗位不存在抛出 LookupError，没有核验返回待核实。"""
    with store.transaction() as tx:
        if tx.get_job(job_id) is None:
            raise LookupError("岗位不存在")
        sources = tuple(
            _assess_source(source, tx.list_verifications(source.source_id))
            for source in tx.list_sources(job_id)
        )
    _logger.debug("岗位核验汇总完成 | 入口数=%d", len(sources))
    return JobAvailability(job_id=job_id, sources=sources)
