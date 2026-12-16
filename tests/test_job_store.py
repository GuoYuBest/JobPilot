import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import override
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.config import LoggingSettings, Settings, load_settings
from backend.job_parser import parse_jobs
from backend.jobs import (
    DuplicateRelation,
    Job,
    JobCommitUnknownError,
    JobConflictError,
    JobSnapshot,
    JobSource,
    JobStore,
    SourceVerification,
    open_job_store,
)
from backend.logger import configure_logging, request_context, shutdown_logging
from backend.parser import parse_html

_WHEN = datetime.fromisoformat("2026-12-10T08:00:00+08:00")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "settings.json"
    path.write_text('{"jobs":{"path":"data/jobs.sqlite3"}}', encoding="utf-8")
    result = load_settings(path)
    assert result.jobs.path == tmp_path / "data" / "jobs.sqlite3"
    assert not result.jobs.path.exists()
    return result


def _source(job: Job) -> JobSource:
    return JobSource.model_validate(
        {
            "job_id": job.job_id,
            "kind": "platform",
            "platform": "虚构平台",
            "platform_job_id": "A01",
            "source_url": "https://example.org/jobs/A01",
        }
    )


def _snapshot(source: JobSource, salary: str, when: datetime = _WHEN) -> JobSnapshot:
    page = parse_html(
        '<script type="application/ld+json">{"@type":"JobPosting","title":"工程师",'
        '"jobLocation":{"address":{"addressLocality":"深圳"}}}</script>'
        f"<main><h1>工程师</h1><p>工作地点：上海</p><p>薪资：{salary}</p></main>",
        source_url=str(source.source_url),
    )
    (parsed,) = parse_jobs(page).jobs
    return JobSnapshot(
        source_id=source.source_id,
        source_url=page.source_url,
        raw_text=" " + page.text + "\n",
        collected_at=when,
        published_at=when - timedelta(days=5),
        updated_at=when - timedelta(days=1),
        employer_job_id="E01",
        parsed=parsed,
    )


def test_reopen_all_records_and_original_field_evidence(settings: Settings) -> None:
    job = Job(title="工程师", company="示例甲", team="平台", city="深圳", employer_job_id="E01")
    source = _source(job)
    first = _snapshot(source, "20K")
    newer = _snapshot(source, "22K", _WHEN + timedelta(microseconds=1))
    closed = SourceVerification(
        source_id=source.source_id,
        snapshot_id=newer.snapshot_id,
        checked_at=_WHEN + timedelta(days=1),
        status="closed",
        evidence="页面标明职位已关闭",
    )
    failed = SourceVerification(
        source_id=source.source_id,
        checked_at=_WHEN + timedelta(days=2),
        status="login_expired",
        evidence="会话已过期",
    )
    with open_job_store(settings) as store, store.transaction() as tx:
        assert tx.get_job(job.job_id) is None and tx.get_source(source.source_id) is None
        assert tx.get_snapshot(first.snapshot_id) is None
        assert tx.find_source("示例", "A01") is None
        assert tx.list_jobs() == []
        job = tx.save_job(job)
        other = tx.save_job(Job(title="工程师", company="示例乙", employer_job_id="E01"))
        tx.add_source(source)
        tx.add_snapshot(newer)
        tx.add_snapshot(first)
        tx.add_verification(failed)
        tx.add_verification(closed)
        relation = DuplicateRelation(
            job_id=job.job_id,
            other_job_id=other.job_id,
            status="suspected",
            evidence="同名待核对",
            recorded_at=_WHEN,
        )
        tx.add_relation(relation)

    with (
        open_job_store(settings) as store,
        pytest.raises(JobConflictError),
        store.transaction() as tx,
    ):
        tx.add_relation(
            relation.model_copy(update={"job_id": other.job_id, "other_job_id": job.job_id})
        )

    with open_job_store(settings) as reopened, reopened.transaction() as read:
        assert store is not reopened
        assert read.list_jobs() == [job, other]
        assert read.get_job(job.job_id) == job and job.revision == 1
        assert read.list_sources(job.job_id) == [source] and read.list_sources(other.job_id) == []
        assert read.find_source(" 虚构平台 ", "A01") == read.get_source(source.source_id) == source
        assert read.list_relations(other.job_id) == read.list_relations(job.job_id) == [relation]
        assert read.list_verifications(source.source_id) == [closed, failed]
        assert read.list_snapshots(source.source_id) == [first, newer]
        saved = read.get_snapshot(first.snapshot_id)
        assert saved == first and saved.collected_at.tzinfo == UTC
        assert saved.parsed.conflicts == ("city",)
        assert saved.parsed.city.evidence[1].raw == "工作地点：上海"
        assert saved.parsed.salary.value == "20K" and newer.parsed.salary.value == "22K"
        assert saved.raw_text.startswith(" ") and saved.raw_text.endswith("\n")

    # 新解释器没有进程内活动连接或缓存。
    subprocess.run(
        [
            sys.executable,
            "-c",
            """import sys
from backend.config import Settings
from backend.jobs import get_job_availability, open_job_store
with open_job_store(Settings.model_validate_json(sys.argv[1])) as store:
    with store.transaction() as tx:
        job, other = tx.list_jobs()
        source, = tx.list_sources(job.job_id)
        snapshots = tx.list_snapshots(source.source_id)
        assert [s.parsed.salary.value for s in snapshots] == ['20K', '22K']
        checks = tx.list_verifications(source.source_id)
        assert [v.status for v in checks] == ['closed', 'login_expired']
        assert tx.list_relations(job.job_id)[0].other_job_id == other.job_id
    result = get_job_availability(store, job.job_id)
    assert result.status == 'closed'
    entry, = result.sources
    assert entry.source == source and entry.latest == checks[1] and entry.result_count is None
    assert entry.closed_by == checks[0] and entry.closed_by.snapshot_id == snapshots[1].snapshot_id
""",
            settings.model_dump_json(include={"jobs"}),
        ],
        check=True,
    )


def test_batch_conflicts_roll_back_and_preserve_history(settings: Settings) -> None:
    with open_job_store(settings) as store:
        with store.transaction() as tx:
            job = tx.save_job(Job(title="示例"))
            source = _source(job)
            tx.add_source(source)
            snapshot = _snapshot(source, "20K")
            tx.add_snapshot(snapshot)
        with pytest.raises(JobConflictError), store.transaction() as tx:
            tx.save_job(job.model_copy(update={"city": "北京"}))
            tx.add_snapshot(_snapshot(source, "30K"))
            tx.add_snapshot(snapshot.model_copy(update={"raw_text": "不得覆盖"}))
        with pytest.raises(JobConflictError), store.transaction() as tx:
            tx.add_source(_source(tx.save_job(Job(title="重复入口"))))
        with pytest.raises(JobConflictError), store.transaction() as tx:
            different = source.model_copy(update={"source_id": uuid4(), "platform": "另一个平台"})
            tx.add_source(different)
            tx.add_verification(
                SourceVerification(
                    source_id=different.source_id,
                    snapshot_id=snapshot.snapshot_id,
                    checked_at=_WHEN,
                    status="open",
                    evidence="不可跨来源关联",
                )
            )
        with store.transaction() as tx:
            assert tx.list_jobs() == [job] and tx.list_sources(job.job_id) == [source]
            assert tx.list_snapshots(source.source_id) == [snapshot]
            updated = tx.save_job(job.model_copy(update={"city": "上海"}))
        assert updated.revision == 2
        with pytest.raises(JobConflictError), store.transaction() as tx:
            tx.save_job(job)
        with store.transaction() as tx:
            assert tx.get_job(job.job_id) == updated


def test_damaged_evidence_does_not_look_like_missing_snapshot(settings: Settings) -> None:
    with open_job_store(settings) as store, store.transaction() as tx:
        source = _source(tx.save_job(Job(title="证据校验")))
        tx.add_source(source)
        snapshot = _snapshot(source, "面议")
        tx.add_snapshot(snapshot)

    assert settings.jobs.path is not None
    with closing(sqlite3.connect(settings.jobs.path)) as db, db:
        db.execute("UPDATE snapshots SET parsed=?", ("损坏的证据",))
    with (
        open_job_store(settings) as store,
        pytest.raises(ValidationError) as error,
        store.transaction() as tx,
    ):
        tx.get_snapshot(snapshot.snapshot_id)
    assert "损坏的证据" not in str(error.value)


def test_reassign_preserves_source_history_and_checks_owner(settings: Settings) -> None:
    with open_job_store(settings) as store:
        with store.transaction() as tx:
            original = tx.save_job(Job(title="示例"))
            target = tx.save_job(Job(title="另一岗位"))
            source = _source(original)
            second = source.model_copy(update={"source_id": uuid4(), "platform": "平台乙"})
            tx.add_source(source)
            tx.add_source(second)
            snapshot = _snapshot(second, "面议")
            tx.add_snapshot(snapshot)
        with store.transaction() as tx:
            tx.reassign_source(
                second.source_id, from_job_id=original.job_id, to_job_id=target.job_id
            )
        with pytest.raises(JobConflictError), store.transaction() as tx:
            tx.reassign_source(
                second.source_id, from_job_id=original.job_id, to_job_id=target.job_id
            )
        with store.transaction() as tx:
            assert tx.list_sources(original.job_id) == [source]
            (moved,) = tx.list_sources(target.job_id)
            assert moved == second.model_copy(update={"job_id": target.job_id})
            assert tx.list_snapshots(moved.source_id) == [snapshot]


def test_concurrent_singleton_duplicate_and_release(settings: Settings, tmp_path: Path) -> None:
    barrier = Barrier(4)

    def write() -> tuple[JobStore, bool]:
        with open_job_store(settings) as store:
            barrier.wait(timeout=10)
            try:
                with store.transaction() as tx:
                    tx.add_source(_source(tx.save_job(Job(title="并发写"))))
            except JobConflictError:
                return store, False
            return store, True

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [future.result() for future in [pool.submit(write) for _ in range(4)]]
    first = results[0][0]
    assert all(store is first for store, _ in results)
    assert sum(success for _, success in results) == 1
    with pytest.raises(RuntimeError, match="释放"), first.transaction():
        pytest.fail("旧连接不应可用")
    other = Settings.model_validate({"jobs": {"path": tmp_path / "other.db"}})
    with open_job_store(settings) as active:
        with open_job_store(settings) as nested:
            assert nested is active
        with pytest.raises(JobConflictError), open_job_store(other):
            pytest.fail("使用中不得切换库")
        with active.transaction() as tx:
            assert len(tx.list_jobs()) == 1
            with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(RuntimeError):
                pool.submit(tx.list_jobs).result()
        with pytest.raises(RuntimeError, match="结束"):
            tx.list_jobs()
    assert not (tmp_path / "other.db").exists()


@pytest.mark.parametrize(
    ("did_commit", "disconnect"), [(False, False), (True, False), (True, True)]
)
def test_commit_failure_or_lost_acknowledgement_is_never_retried(
    settings: Settings, did_commit: bool, disconnect: bool
) -> None:
    with open_job_store(settings) as store, store.transaction() as tx:
        old = tx.save_job(Job(title="已保存岗位"))
    assert settings.jobs.path is not None

    class _InterruptedConnection(sqlite3.Connection):
        attempts = 0

        @override
        def commit(self) -> None:
            self.attempts += 1
            if did_commit:
                super().commit()
            if disconnect:
                self.close()
            raise sqlite3.OperationalError("模拟提交中断")

    db = _InterruptedConnection(settings.jobs.path, isolation_level=None)
    new = Job(title="提交中断")
    error = JobCommitUnknownError if did_commit else sqlite3.OperationalError
    with (
        patch("backend.jobs.job_store.sqlite3.connect", return_value=db),
        open_job_store(settings) as store,
        pytest.raises(error),
        store.transaction() as tx,
    ):
        tx.save_job(new)
    assert db.attempts == 1
    with open_job_store(settings) as reopened, reopened.transaction() as tx:
        assert tx.get_job(old.job_id) == old
        assert tx.get_job(new.job_id) == (
            new.model_copy(update={"revision": 1}) if did_commit else None
        )


def test_config_validation_and_invalid_records(settings: Settings) -> None:
    assert Settings().jobs.path is None
    with pytest.raises(ValidationError):
        Settings.model_validate({"jobs": {"path": " "}})
    for url in ("https://example.org/job?query=private", "https://name@example.org/job"):
        with pytest.raises(ValidationError):
            Job.model_validate({"title": "示例", "official_url": url})
    source = _source(Job(title="示例"))
    snapshot = _snapshot(source, "20K")
    with pytest.raises(ValidationError):
        DuplicateRelation(
            job_id=source.job_id,
            other_job_id=source.job_id,
            status="suspected",
            evidence="自身",
            recorded_at=_WHEN,
        )
    with pytest.raises(ValidationError):
        SourceVerification(
            source_id=source.source_id, checked_at=_WHEN, status="closed", evidence=" "
        )
    with open_job_store(settings) as store:
        for fields in ({"raw_text": "  "}, {"collected_at": _WHEN.replace(tzinfo=None)}):
            with pytest.raises(ValidationError), store.transaction() as tx:
                tx.add_snapshot(snapshot.model_copy(update=fields))
        with pytest.raises(JobConflictError), store.transaction() as tx:
            tx.add_source(source)
        with pytest.raises(JobConflictError), store.transaction() as tx:
            tx.save_job(Job(title="回滚"))
            with store.transaction():
                pytest.fail("嵌套事务不应运行")
        with store.transaction() as tx:
            assert tx.list_jobs() == []


def test_failed_init_releases_file_and_logs_only_safe_fields(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "私有数据库.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version=99")
    incompatible = Settings.model_validate({"jobs": {"path": path}})
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("jobs-demo"):
            with pytest.raises(RuntimeError, match="版本"), open_job_store(incompatible):
                pytest.fail("不可修改未知版本")
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("PRAGMA user_version").fetchone() == (99,)
            path.unlink()
            with open_job_store(settings) as store:
                with store.transaction() as tx:
                    job = tx.save_job(Job(title="私有标题"))
                    source = _source(job)
                    tx.add_source(source)
                    tx.add_snapshot(_snapshot(source, "私有薪资"))
                with pytest.raises(JobConflictError), store.transaction() as tx:
                    tx.add_source(source)
                with pytest.raises(sqlite3.OperationalError), store.transaction() as tx:
                    tx.save_job(Job(title="不得写入"))
                    raise sqlite3.OperationalError("私有错误")
                with store.transaction() as tx:
                    assert tx.list_jobs() == [job]
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "request_id=jobs-demo" in output and "变更数=3" in output and "耗时" in output
        assert "INFO" in output and "DEBUG" in output and "WARNING" in output
        assert output.count("CRITICAL") == output.count("ERROR") == 1
        assert output.count("异常调用栈 OperationalError") == 1
        assert "私有" not in output and "example.org" not in output and "A01" not in output
