import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import override
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.config import LoggingSettings, Settings
from backend.job_parser import parse_jobs
from backend.jobs import (
    Job,
    JobCommitUnknownError,
    JobConflictError,
    JobImport,
    JobSource,
    JobSplit,
    JobTransaction,
    SourceMove,
    SourceVerification,
    compare_snapshots,
    get_job_availability,
    import_job,
    open_job_store,
    split_job,
)
from backend.logger import configure_logging, request_context, shutdown_logging
from backend.parser import parse_html

_WHEN = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.model_validate({"jobs": {"path": tmp_path / "jobs.db"}})


def _posting(
    platform: str, *, title: str = "工程师", city: str = "深圳", salary: str = "20K", day: int = 0
) -> JobImport:
    location = f"<p>工作地点：{city}</p>" if city else ""
    page = parse_html(
        f"<main><p>岗位名称：{title}</p><p>公司：虚构企业</p>{location}"
        f"<p>薪资：{salary}</p></main>",
        source_url=f"https://example.org/board/{day}",
    )
    (parsed,) = parse_jobs(page).jobs
    return JobImport(
        kind="official" if platform == "官网" else "platform",
        platform=platform,
        platform_job_id="P42",
        employer_job_id="E7",
        official_url=page.source_url if platform == "官网" else None,
        source_url=page.source_url,
        collected_at=_WHEN + timedelta(days=day),
        raw_text=page.text,
        parsed=parsed,
    )


def _selection(job: Job, *sources: JobSource) -> JobSplit:
    return JobSplit(
        job_id=job.job_id,
        revision=job.revision,
        source_ids=tuple(source.source_id for source in sources),
        evidence="已核实为两个团队的独立需求",
    )


def test_split_rebuilds_both_jobs_and_keeps_evidence_after_reopen(settings: Settings) -> None:
    with open_job_store(settings) as store:
        official = import_job(store, _posting("官网"))
        first = import_job(store, _posting("甲", city="广州", day=1))
        other = import_job(store, _posting("乙", city="上海", day=2))
        latest = import_job(store, _posting("甲", title="架构师", city="", salary="25K", day=2))
        closed = SourceVerification(
            source_id=official.source.source_id,
            checked_at=_WHEN,
            status="closed",
            evidence="官网已停止招聘",
        )
        opened = SourceVerification(
            source_id=first.source.source_id,
            snapshot_id=first.snapshot.snapshot_id,
            checked_at=_WHEN + timedelta(days=1),
            status="open",
            evidence="平台确认该入口仍开放",
        )
        with store.transaction() as tx:
            tx.add_verification(closed)
            tx.add_verification(opened)
            current = tx.save_job(latest.job.model_copy(update={"team": "原团队"}))
        assert get_job_availability(store, current.job_id).status == "closed"
        request = _selection(current, first.source, other.source)
        result = split_job(store, request)

    original, created = result.original, result.created
    assert original == official.job.model_copy(
        update={"revision": current.revision + 1, "team": "原团队"}
    )
    assert created.job_id == request.new_job_id and created.revision == 1
    assert created.title == "架构师" and created.city == "上海" and created.team is None
    assert created.employer_job_id == "E7" and created.official_url is None
    assert result.relation.status == "distinct" and result.relation.evidence == request.evidence
    with open_job_store(settings) as store:
        with store.transaction() as tx:
            assert tx.list_jobs() == [original, created]
            assert tx.list_sources(original.job_id) == [official.source]
            assert tx.list_job_snapshots(original.job_id) == [official.snapshot]
            assert tx.list_verifications(official.source.source_id) == [closed]
            assert tx.list_source_moves(official.source.source_id) == []
            assert tx.list_sources(created.job_id) == [
                source.model_copy(update={"job_id": created.job_id})
                for source in (first.source, other.source)
            ]
            assert tx.list_job_snapshots(created.job_id) == [
                first.snapshot,
                other.snapshot,
                latest.snapshot,
            ]
            assert tx.get_latest_snapshot(created.job_id) == latest.snapshot
            assert tx.list_verifications(first.source.source_id) == [opened]
            assert tx.list_relations(original.job_id) == [result.relation]
            assert tx.list_relations(created.job_id) == [result.relation]
            for source_id in request.source_ids:
                assert tx.list_source_moves(source_id) == [
                    SourceMove(
                        source_id=source_id,
                        from_job_id=original.job_id,
                        to_job_id=created.job_id,
                        recorded_at=result.relation.recorded_at,
                    )
                ]
        assert get_job_availability(store, original.job_id).status == "closed"
        assert get_job_availability(store, created.job_id).status == "open"
        changes = compare_snapshots(store, first.snapshot.snapshot_id, latest.snapshot.snapshot_id)
        assert changes["salary"].before.evidence[0].raw == "薪资：20K"
        assert changes["salary"].after.value == "25K"
        with pytest.raises(JobConflictError):
            compare_snapshots(store, official.snapshot.snapshot_id, first.snapshot.snapshot_id)
        with pytest.raises(JobConflictError, match="多个岗位"):
            import_job(store, _posting("丙"))
        again = import_job(store, _posting("甲", day=3))
        assert (
            again.job.job_id == created.job_id and again.source.source_id == first.source.source_id
        )
        with store.transaction() as tx:
            assert tx.list_relations(created.job_id) == [result.relation]
        second = split_job(store, _selection(again.job, again.source))
        with store.transaction() as tx:
            assert [move.to_job_id for move in tx.list_source_moves(first.source.source_id)] == [
                created.job_id,
                second.created.job_id,
            ]
            assert tx.list_snapshots(first.source.source_id) == [
                first.snapshot,
                latest.snapshot,
                again.snapshot,
            ]
            assert tx.list_verifications(first.source.source_id) == [opened]


def test_invalid_selection_version_or_missing_snapshots_never_change_jobs(
    settings: Settings,
) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting("甲"))
        second = import_job(store, _posting("乙"))
        job = second.job
        with store.transaction() as tx:
            other = tx.save_job(Job(title="无关岗位"))
            foreign = JobSource(job_id=other.job_id, kind="manual", platform="丙")
            empty = JobSource(job_id=job.job_id, kind="manual", platform="丁")
            tx.add_source(foreign)
            tx.add_source(empty)
        request = _selection(job, second.source)
        for fields in (
            {"source_ids": ()},
            {"source_ids": request.source_ids * 2},
            {"evidence": " "},
            {"new_job_id": job.job_id},
            {"revision": True},
        ):
            with pytest.raises(ValidationError):
                split_job(store, request.model_copy(update=fields))
        for invalid in (
            _selection(first.job, second.source),
            _selection(job, first.source, second.source, empty),
            _selection(job, foreign, second.source),
            _selection(job, empty),
            request.model_copy(update={"new_job_id": other.job_id}),
            request.model_copy(update={"job_id": uuid4()}),
        ):
            with pytest.raises(JobConflictError):
                split_job(store, invalid)
        with store.transaction() as tx:
            assert tx.list_jobs() == [job, other]
            assert tx.list_sources(job.job_id) == [first.source, second.source, empty]
            assert tx.list_sources(other.job_id) == [foreign]
            assert tx.list_relations(job.job_id) == []
            assert tx.list_source_moves(second.source.source_id) == []


def test_concurrent_split_has_one_commit(settings: Settings) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting("甲"))
        second = import_job(store, _posting("乙"))
        request = _selection(second.job, second.source)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(split_job, store, request) for _ in range(2)]
        assert sum(isinstance(f.exception(), JobConflictError) for f in futures) == 1
        (result,) = [f.result() for f in futures if f.exception() is None]
        with store.transaction() as tx:
            assert tx.list_jobs() == [result.original, result.created]
            assert tx.list_sources(result.original.job_id) == [first.source]
            assert len(tx.list_source_moves(second.source.source_id)) == 1


def test_late_write_failure_rolls_back_all_changes_and_logs_no_success(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting("官网"))
        second = import_job(store, _posting("甲", title="私有标题"))
        third = import_job(store, _posting("乙"))
        verification = SourceVerification(
            source_id=second.source.source_id,
            snapshot_id=second.snapshot.snapshot_id,
            checked_at=_WHEN,
            status="stale",
            evidence="私有核验",
        )
        with store.transaction() as tx:
            tx.add_verification(verification)
    request = _selection(third.job, second.source, third.source)
    assert settings.jobs.path is not None
    with closing(sqlite3.connect(settings.jobs.path)) as db:
        db.execute(
            """CREATE TRIGGER fail_relation BEFORE INSERT ON relations
               BEGIN SELECT RAISE(ABORT, '私有故障'); END"""
        )
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("split-demo"):
            with open_job_store(settings) as store, pytest.raises(JobConflictError):
                split_job(store, request)
            with closing(sqlite3.connect(settings.jobs.path)) as db:
                db.execute("DROP TRIGGER fail_relation")
            with open_job_store(settings) as reopened:
                with reopened.transaction() as tx:
                    assert tx.list_jobs() == [third.job]
                    assert tx.list_sources(third.job.job_id) == [
                        first.source,
                        second.source,
                        third.source,
                    ]
                    assert tx.list_job_snapshots(third.job.job_id) == [
                        first.snapshot,
                        second.snapshot,
                        third.snapshot,
                    ]
                    assert tx.list_verifications(second.source.source_id) == [verification]
                    assert tx.list_relations(third.job.job_id) == []
                    assert all(not tx.list_source_moves(key) for key in request.source_ids)
                split_job(reopened, request)
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert output.count("岗位拆分完成") == 1 and "移动入口数=2" in output
        assert "request_id=split-demo" in output and "耗时" in output
        assert "INFO" in output and output.count("WARNING") == 1
        assert "私有" not in output and str(request.new_job_id) not in output
        assert request.evidence not in output and "example.org" not in output


@pytest.mark.parametrize("did_commit", [False, True])
def test_split_commit_error_is_not_retried_and_can_be_checked(
    settings: Settings, did_commit: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting("甲"))
        second = import_job(store, _posting("乙"))
    request = _selection(second.job, second.source)

    class _InterruptedConnection(sqlite3.Connection):
        attempts = 0

        @override
        def commit(self) -> None:
            self.attempts += 1
            if did_commit:
                super().commit()
            raise sqlite3.OperationalError("私有提交错误")

    assert settings.jobs.path is not None
    db = _InterruptedConnection(settings.jobs.path, isolation_level=None)
    error = JobCommitUnknownError if did_commit else sqlite3.OperationalError
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with (
            patch("backend.jobs.job_store.sqlite3.connect", return_value=db),
            open_job_store(settings) as store,
            pytest.raises(error),
        ):
            split_job(store, request)
    finally:
        shutdown_logging()
    assert db.attempts == 1
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "岗位拆分完成" not in output and "私有" not in output
        assert output.count("ERROR") == 1 and "异常调用栈" in output
    with open_job_store(settings) as reopened, reopened.transaction() as tx:
        assert (tx.get_job(request.new_job_id) is not None) == did_commit
        assert len(tx.list_source_moves(second.source.source_id)) == int(did_commit)
        assert len(tx.list_relations(request.job_id)) == int(did_commit)
        assert tx.get_source(first.source.source_id) == first.source
        expected = request.new_job_id if did_commit else request.job_id
        assert tx.get_source(second.source.source_id) == second.source.model_copy(
            update={"job_id": expected}
        )
        assert tx.list_snapshots(second.source.source_id) == [second.snapshot]


def test_upgrade_preserves_v1_jobs_and_does_not_invent_history(settings: Settings) -> None:
    schema = Path(__file__).resolve().parents[1] / "backend/jobs/job-schema.sql"
    assert settings.jobs.path is not None
    with closing(sqlite3.connect(settings.jobs.path)) as db, db:
        db.executescript(schema.read_text("utf-8"))
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        tx = JobTransaction(db)
        job = tx.save_job(Job(title="旧岗位"))
        source = JobSource(job_id=job.job_id, kind="manual", platform="旧入口")
        tx.add_source(source)
    with open_job_store(settings) as store, store.transaction() as tx:
        assert tx.list_jobs() == [job] and tx.list_sources(job.job_id) == [source]
        tx.reassign_source(source.source_id, from_job_id=job.job_id, to_job_id=job.job_id)
        assert tx.list_source_moves(source.source_id) == []
        other = tx.save_job(Job(title="独立岗位"))
        tx.reassign_source(source.source_id, from_job_id=job.job_id, to_job_id=other.job_id)
    with closing(sqlite3.connect(settings.jobs.path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (2,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    with open_job_store(settings) as store, store.transaction() as tx:
        (move,) = tx.list_source_moves(source.source_id)
        assert (move.from_job_id, move.to_job_id) == (job.job_id, other.job_id)


def test_failed_upgrade_leaves_v1_schema_and_records_intact(settings: Settings) -> None:
    schema = Path(__file__).resolve().parents[1] / "backend/jobs/job-schema.sql"
    assert settings.jobs.path is not None
    with closing(sqlite3.connect(settings.jobs.path)) as db, db:
        db.executescript(schema.read_text("utf-8"))
        job = JobTransaction(db).save_job(Job(title="待升级"))
        # 触发建表后、版本更新前的索引冲突。
        db.execute("CREATE INDEX moves_source ON sources(platform)")
    with pytest.raises(sqlite3.OperationalError, match="moves_source"), open_job_store(settings):
        pytest.fail("升级中断不能返回可用连接")
    with closing(sqlite3.connect(settings.jobs.path)) as db:
        db.row_factory = sqlite3.Row
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert (
            db.execute("SELECT 1 FROM sqlite_schema WHERE name='source_moves'").fetchone() is None
        )
        assert JobTransaction(db).list_jobs() == [job]
