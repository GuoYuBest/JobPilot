from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.config import LoggingSettings, Settings
from backend.job_parser import parse_jobs
from backend.jobs import (
    Job,
    JobConflictError,
    JobImport,
    JobSource,
    SourceVerification,
    get_job_availability,
    import_job,
    open_job_store,
)
from backend.logger import configure_logging, request_context, shutdown_logging
from backend.parser import parse_html

_WHEN = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.model_validate({"jobs": {"path": tmp_path / "jobs.db"}})


def test_j04_reopen_preserves_official_closure_stale_copy_and_login_failure(
    settings: Settings,
) -> None:
    page = parse_html("<main><p>岗位名称：工程师</p><p>公司：虚构企业</p></main>")
    (parsed,) = parse_jobs(page).jobs
    with open_job_store(settings) as store:
        official, mirror, other = [
            import_job(
                store,
                JobImport(
                    kind="official" if name == "官网" else "platform",
                    platform=name,
                    platform_job_id="P42",
                    employer_job_id="E42",
                    collected_at=_WHEN,
                    parsed=parsed,
                    raw_text=page.text,
                ),
            )
            for name in ("官网", "平台甲", "平台乙")
        ]
        job_id = official.job.job_id
        closed = SourceVerification(
            source_id=official.source.source_id,
            checked_at=_WHEN + timedelta(days=1),
            status="closed",
            evidence="官网明确标注停止招聘",
        )
        stale = SourceVerification(
            source_id=mirror.source.source_id,
            snapshot_id=mirror.snapshot.snapshot_id,
            checked_at=_WHEN + timedelta(days=2),
            status="stale",
            evidence="仍展示上次缓存的记录",
        )
        failed = SourceVerification(
            source_id=other.source.source_id,
            checked_at=_WHEN + timedelta(days=3),
            status="login_expired",
            evidence="要求重新登录",
        )
        with store.transaction() as tx:
            for check in (closed, stale, failed):
                tx.add_verification(check)

    with open_job_store(settings) as reopened:
        result = get_job_availability(reopened, job_id)
        assert result.job_id == job_id and result.status == "closed"
        assert [item.source for item in result.sources] == [
            official.source,
            mirror.source,
            other.source,
        ]
        assert [item.latest for item in result.sources] == [closed, stale, failed]
        assert [item.closed_by for item in result.sources] == [closed, None, None]
        assert [item.result_count for item in result.sources] == [1, 1, None]
        with reopened.transaction() as tx:
            assert tx.list_snapshots(other.source.source_id) == [other.snapshot]
            assert tx.list_verifications(other.source.source_id) == [failed]


@pytest.mark.parametrize(
    ("status", "count"),
    [
        ("login_expired", None),
        ("access_failed", None),
        ("parse_failed", None),
        ("unverified", None),
        ("not_found", 0),
        ("stale", 1),
    ],
)
def test_inconclusive_check_does_not_close_or_reuse_previous_open(
    settings: Settings, status: str, count: int | None
) -> None:
    with open_job_store(settings) as store:
        with store.transaction() as tx:
            job = tx.save_job(Job(title="工程师"))
            source = JobSource(job_id=job.job_id, kind="official", platform="官网")
            tx.add_source(source)
            tx.add_verification(
                SourceVerification(
                    source_id=source.source_id,
                    checked_at=_WHEN,
                    status="open",
                    evidence="曾确认开放申请",
                )
            )
            check = SourceVerification.model_validate(
                {
                    "source_id": source.source_id,
                    "checked_at": _WHEN + timedelta(hours=1),
                    "status": status,
                    "evidence": "无法确认本次是否已关闭",
                }
            )
            tx.add_verification(check)
        result = get_job_availability(store, job.job_id)
        assert result.status == "unverified"
        (entry,) = result.sources
        assert entry.latest == check and entry.closed_by is None and entry.result_count == count


def test_only_confirmed_reopening_overrides_official_closure(settings: Settings) -> None:
    with open_job_store(settings) as store:
        with store.transaction() as tx:
            job = tx.save_job(Job(title="工程师"))
            official = JobSource(job_id=job.job_id, kind="official", platform="官网")
            mirror = JobSource(job_id=job.job_id, kind="platform", platform="平台")
            tx.add_source(official)
            tx.add_source(mirror)
            closed = SourceVerification(
                source_id=official.source_id,
                checked_at=_WHEN,
                status="closed",
                evidence="招聘已结束",
            )
            failed = SourceVerification(
                source_id=official.source_id,
                checked_at=_WHEN + timedelta(days=1),
                status="access_failed",
                evidence="详情页访问超时",
            )
            earlier = SourceVerification(
                source_id=official.source_id,
                checked_at=_WHEN - timedelta(days=1),
                status="open",
                evidence="曾接受申请",
            )
            tx.add_verification(closed)
            tx.add_verification(failed)
            tx.add_verification(earlier)
            tx.add_verification(
                SourceVerification(
                    source_id=mirror.source_id,
                    checked_at=_WHEN + timedelta(days=2),
                    status="open",
                    evidence="平台入口显示开放",
                )
            )
        result = get_job_availability(store, job.job_id)
        assert result.status == "closed"
        assert result.sources[0].latest == failed and result.sources[0].closed_by == closed
        assert result.sources[0].result_count is None
        reopened = SourceVerification(
            source_id=official.source_id,
            checked_at=_WHEN + timedelta(days=3),
            status="open",
            evidence="官网明确恢复招聘",
        )
        with store.transaction() as tx:
            tx.add_verification(reopened)
            assert tx.list_verifications(official.source_id) == [earlier, closed, failed, reopened]
        result = get_job_availability(store, job.job_id)
        assert result.status == "open" and result.sources[0].closed_by is None


def test_missing_job_no_sources_and_partial_platform_closure(settings: Settings) -> None:
    with open_job_store(settings) as store:
        with pytest.raises(LookupError):
            get_job_availability(store, uuid4())
        with store.transaction() as tx:
            job = tx.save_job(Job(title="工程师"))
        empty = get_job_availability(store, job.job_id)
        assert empty.status == "unverified" and empty.sources == ()
        first = JobSource(job_id=job.job_id, kind="platform", platform="甲")
        second = JobSource(job_id=job.job_id, kind="platform", platform="乙")
        with store.transaction() as tx:
            tx.add_source(first)
            tx.add_source(second)
        for source in (first, second):
            partial = get_job_availability(store, job.job_id)
            assert partial.status == "unverified"
            assert partial.sources[1].latest is None and partial.sources[1].result_count is None
            with store.transaction() as tx:
                tx.add_verification(
                    SourceVerification(
                        source_id=source.source_id,
                        checked_at=_WHEN,
                        status="closed",
                        evidence="平台标明该入口已关闭",
                    )
                )
        assert get_job_availability(store, job.job_id).status == "closed"


def test_invalid_evidence_and_duplicate_cannot_replace_history_or_leak_to_logs(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("verify-demo"), open_job_store(settings) as store:
            with store.transaction() as tx:
                job = tx.save_job(Job(title="私有岗位"))
                source = JobSource(job_id=job.job_id, kind="official", platform="私有来源")
                tx.add_source(source)
                check = SourceVerification(
                    source_id=source.source_id,
                    checked_at=_WHEN,
                    status="open",
                    evidence="私有开放证据",
                )
                tx.add_verification(check)
            with pytest.raises(ValidationError), store.transaction() as tx:
                tx.add_verification(check.model_copy(update={"status": "closed", "evidence": " "}))
            with pytest.raises(JobConflictError), store.transaction() as tx:
                tx.add_verification(check.model_copy(update={"status": "closed"}))
            result = get_job_availability(store, job.job_id)
            assert result.status == "open" and result.sources[0].latest == check
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "request_id=verify-demo" in output and "耗时" in output
        assert "岗位核验汇总完成 | 入口数=1" in output and "DEBUG" in output
        assert output.count("WARNING") == output.count("ERROR") == 1
        assert "私有" not in output and str(check.verification_id) not in output
