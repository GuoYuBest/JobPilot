import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding
from pydantic import ValidationError

from backend.config import LoggingSettings, Settings
from backend.database import PointAlreadyExistsError, open_store
from backend.job_parser import FieldEvidence, JobField, ParsedJob, parse_jobs
from backend.jobs import (
    DuplicateRelation,
    JobConflictError,
    JobImport,
    SourceVerification,
    compare_snapshots,
    get_job_availability,
    import_job,
    open_job_store,
)
from backend.logger import configure_logging, request_context, shutdown_logging
from backend.parser import parse_html
from backend.retrieval import JobDocument, JobRetriever

_WHEN = datetime(2026, 12, 1, tzinfo=UTC)
_OFFICIAL = "https://example.org/careers/42"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.model_validate({"jobs": {"path": tmp_path / "jobs.db"}})


def _posting(
    platform: str = "平台甲",
    number: str | None = "P42",
    *,
    kind: Literal["official", "platform"] = "platform",
    company: str = "示例企业",
    title: str = "实施工程师",
    city: str = "深圳",
    salary: str = "20K",
    employer_id: str | None = None,
    official_url: str | None = None,
    day: int = 0,
) -> JobImport:
    page = parse_html(
        f"<main><p>岗位名称：{title}</p><p>公司：{company}</p><p>职位编号：页面编号</p>"
        f"<p>工作地点：{city}</p><p>薪资：{salary}</p></main>",
        source_url=f"https://example.org/board/{day}",
    )
    (parsed,) = parse_jobs(page).jobs
    when = _WHEN + timedelta(days=day)
    return JobImport.model_validate(
        {
            "kind": kind,
            "platform": platform,
            "platform_job_id": number,
            "source_url": page.source_url,
            "employer_job_id": employer_id,
            "official_url": official_url,
            "collected_at": when,
            "published_at": when - timedelta(days=2),
            "updated_at": when - timedelta(hours=1),
            "raw_text": page.text,
            "parsed": parsed,
        }
    )


def test_j02_four_sources_three_jobs_and_one_suspected_pair(settings: Settings) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting(employer_id="E42"))
        second = import_job(store, _posting("平台乙", "B2", employer_id="E42"))
        third = import_job(store, _posting("平台丙", "C3", title="交付经理"))
        fourth = import_job(store, _posting("平台丁", "D4", title="交付经理"))
        assert first.job.job_id == second.job.job_id
        assert third.job.job_id != fourth.job.job_id
        with store.transaction() as tx:
            assert tx.list_jobs() == [second.job, third.job, fourth.job]
            assert tx.list_sources(first.job.job_id) == [first.source, second.source]
            assert tx.list_sources(third.job.job_id) == [third.source]
            assert tx.list_sources(fourth.job.job_id) == [fourth.source]
            assert tx.list_relations(first.job.job_id) == []
            (relation,) = tx.list_relations(third.job.job_id)
            assert tx.list_relations(fourth.job.job_id) == [relation]
            assert relation.status == "suspected"

        import_job(store, _posting("平台丙", "C3", title="交付经理", day=1))
        with store.transaction() as tx:
            assert tx.list_relations(third.job.job_id) == [relation]
            tx.add_relation(
                DuplicateRelation(
                    job_id=third.job.job_id,
                    other_job_id=fourth.job.job_id,
                    status="distinct",
                    evidence="已确认属于不同团队",
                    recorded_at=_WHEN + timedelta(days=2),
                )
            )
        import_job(store, _posting("平台丁", "D4", title="交付经理", day=3))
        with store.transaction() as tx:
            assert [r.status for r in tx.list_relations(third.job.job_id)] == [
                "suspected",
                "distinct",
            ]


def test_j03_republication_changes_values_and_preserves_evidence(settings: Settings) -> None:
    initial = _posting(employer_id="E42")
    with open_job_store(settings) as store:
        first = import_job(store, initial)
        latest = import_job(store, _posting(" 平台甲 ", " P42 ", salary="25K", city="上海", day=2))
        delayed = import_job(store, _posting(salary="22K", city="广州", day=1))
        assert first.job.job_id == latest.job.job_id
        assert latest.job.employer_job_id == "E42" and latest.job.city == "上海"
        assert delayed.job == latest.job
        assert first.source == latest.source == delayed.source
        assert first.source.source_url != latest.snapshot.source_url

    with open_job_store(settings) as store:
        with store.transaction() as tx:
            assert tx.list_jobs() == [latest.job]
            assert tx.list_sources(latest.job.job_id) == [first.source]
            assert tx.get_latest_snapshot(latest.job.job_id) == latest.snapshot
            assert tx.get_latest_snapshot(uuid4()) is None
            assert tx.list_snapshots(first.source.source_id) == [
                first.snapshot,
                delayed.snapshot,
                latest.snapshot,
            ]
            saved = tx.get_snapshot(initial.snapshot_id)
            assert saved and saved.raw_text == initial.raw_text and saved.parsed == initial.parsed
            assert (
                saved.published_at == initial.published_at
                and saved.updated_at == initial.updated_at
            )
            assert tx.list_verifications(first.source.source_id) == []
        changes = compare_snapshots(store, initial.snapshot_id, latest.snapshot.snapshot_id)
        assert changes["salary"].before.value == "20K"
        assert changes["salary"].after.value == "25K"
        assert changes["city"].before.evidence[0].raw == "工作地点：深圳"
        assert changes["city"].after.value == "上海"
        assert "company" not in changes and "title" not in changes
        assert compare_snapshots(store, initial.snapshot_id, initial.snapshot_id) == {}
        with pytest.raises(LookupError):
            compare_snapshots(store, initial.snapshot_id, uuid4())


def test_official_detail_links_reposts_with_new_platform_numbers(settings: Settings) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting(official_url=_OFFICIAL))
        second = import_job(store, _posting("平台乙", "B2", official_url=_OFFICIAL, salary="面议"))
        third = import_job(store, _posting(number="P43", official_url=_OFFICIAL, day=2))
        assert first.job.job_id == second.job.job_id == third.job.job_id
        changes = compare_snapshots(store, first.snapshot.snapshot_id, second.snapshot.snapshot_id)
        assert changes["salary"].after.value == "面议"
        with store.transaction() as tx:
            assert tx.list_sources(first.job.job_id) == [first.source, second.source, third.source]
            assert tx.get_snapshot(first.snapshot.snapshot_id) == first.snapshot


@pytest.mark.parametrize(
    ("status", "count"), [("access_failed", None), ("parse_failed", None), ("not_found", 0)]
)
def test_republication_preserves_official_closure_and_last_check(
    settings: Settings,
    status: Literal["access_failed", "parse_failed", "not_found"],
    count: int | None,
) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting("官网", kind="official", official_url=_OFFICIAL))
        closed = SourceVerification(
            source_id=first.source.source_id,
            snapshot_id=first.snapshot.snapshot_id,
            checked_at=_WHEN + timedelta(days=1),
            status="closed",
            evidence="官网明确结束招聘",
        )
        uncertain = SourceVerification(
            source_id=first.source.source_id,
            checked_at=_WHEN + timedelta(days=2),
            status=status,
            evidence="本轮没有取得可核实开放状态的详情",
        )
        with store.transaction() as tx:
            tx.add_verification(closed)
            tx.add_verification(uncertain)
        repost = import_job(store, _posting("官网", kind="official", salary="25K", day=5))
        mirror = import_job(store, _posting("平台乙", "B2", official_url=_OFFICIAL, day=6))

    with open_job_store(settings) as reopened:
        assert first.job.job_id == repost.job.job_id == mirror.job.job_id
        assert first.source == repost.source
        result = get_job_availability(reopened, first.job.job_id)
        assert result.status == "closed"
        official, other = result.sources
        assert official.closed_by == closed and official.latest == uncertain
        assert official.result_count == count
        assert other.source == mirror.source and other.latest is None
        with reopened.transaction() as tx:
            assert tx.list_verifications(first.source.source_id) == [closed, uncertain]
            assert tx.list_snapshots(first.source.source_id) == [first.snapshot, repost.snapshot]


def test_one_job_keeps_separate_searchable_snapshot_ids(tmp_path: Path) -> None:
    embeddings = DeterministicFakeEmbedding(size=16)
    settings = Settings.model_validate(
        {
            "jobs": {"path": tmp_path / "jobs.db"},
            "qdrant": {"path": tmp_path / "vectors", "collection": "snapshots"},
            "embedding": {"dimension": embeddings.size},
        }
    )
    with open_job_store(settings) as store, open_store(settings) as vectors:
        first = import_job(store, _posting())
        latest = import_job(store, _posting(city="上海", day=1))
        with store.transaction() as tx:
            assert tx.list_jobs() == [latest.job]
            snapshots = tx.list_job_snapshots(first.job.job_id)
            assert snapshots == [first.snapshot, latest.snapshot]
        assert vectors.scroll() == ([], None)
        retriever = JobRetriever(vectors, embeddings, model="demo")
        # 两份摘要完全相同，不依赖同分结果的返回顺序。
        documents = [
            JobDocument(
                id=str(snapshot.snapshot_id),
                title=first.job.title,
                city=snapshot.parsed.city.value,
                description="现场交付",
                source_url=snapshot.source_url,
            )
            for snapshot in snapshots
        ]
        for document in documents:
            retriever.add(document)
        with pytest.raises(PointAlreadyExistsError):
            retriever.add(documents[0].model_copy(update={"city": "杭州"}))

    with open_store(settings) as reopened:
        retriever = JobRetriever(reopened, embeddings, model="demo")
        hits = retriever.search("现场交付", limit=2)
        assert {hit.id for hit in hits} == {doc.id for doc in documents}
        assert retriever.search("现场交付", city="深圳", limit=1) == [documents[0]]
        assert retriever.search("现场交付", city="上海", limit=1) == [documents[1]]


def test_identifiers_require_matching_namespace_and_company(settings: Settings) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting(employer_id="E42"))
        other = import_job(store, _posting("平台乙", company="另一企业", employer_id="E42"))
        platform = import_job(store, _posting("平台丙", "E42", employer_id="P42"))
        unknown = import_job(store, _posting("平台丁", None, company="未知", employer_id="E42"))
        missing = import_job(store, _posting("平台戊", None, company="未知", employer_id="E42"))
        assert first.snapshot.parsed.job_id.value == "页面编号"
        assert first.snapshot.source_url == platform.snapshot.source_url
        assert unknown.job.company is None
        with store.transaction() as tx:
            assert tx.list_jobs() == [first.job, other.job, platform.job, unknown.job, missing.job]
            assert tx.list_relations(unknown.job.job_id) == []
        with pytest.raises(JobConflictError):
            compare_snapshots(store, first.snapshot.snapshot_id, other.snapshot.snapshot_id)


def test_delayed_identity_can_link_another_source_but_cannot_claim_another_job(
    settings: Settings,
) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting(day=3, city="北京"))
        earlier = import_job(store, _posting(employer_id="E1", day=1))
        linked = import_job(store, _posting("平台乙", employer_id="E1", day=2))
        assert linked.job == earlier.job
        assert linked.job.job_id == first.job.job_id and linked.job.city == "北京"

        unknown = import_job(store, _posting("平台丙", company="未知", employer_id="E1"))
        with pytest.raises(JobConflictError):
            import_job(store, _posting("平台丙", day=4))
        with store.transaction() as tx:
            assert tx.get_job(unknown.job.job_id) == unknown.job
            assert tx.list_snapshots(unknown.source.source_id) == [unknown.snapshot]
            assert tx.get_latest_snapshot(first.job.job_id) == first.snapshot


def test_compare_detects_changed_alternative_and_missing_salary(settings: Settings) -> None:
    first = _posting()
    later = _posting(salary="未知", day=1)
    city = JobField(
        evidence=(
            *later.parsed.city.evidence,
            FieldEvidence(source="blocks[7]", raw="驻场地点：上海", value="上海"),
        )
    )
    later = later.model_copy(update={"parsed": later.parsed.model_copy(update={"city": city})})
    with open_job_store(settings) as store:
        import_job(store, first)
        import_job(store, later)
        changes = compare_snapshots(store, first.snapshot_id, later.snapshot_id)
        assert changes["city"].before.value == changes["city"].after.value == "深圳"
        assert changes["city"].after.evidence[-1].value == "上海"
        assert changes["salary"].after.value is None
        assert changes["salary"].after.evidence[0].raw == "薪资：未知"


def test_contradictory_identity_and_repeated_snapshot_roll_back(settings: Settings) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting(employer_id="E1"))
        second = import_job(store, _posting("平台乙", title="测试员", official_url=_OFFICIAL))
        for item in (
            _posting(company="另一公司"),
            _posting(employer_id="E2"),
            _posting(official_url=_OFFICIAL),
            _posting("平台丙", company="另一公司", official_url=_OFFICIAL),
            _posting("平台丙", employer_id="E1", official_url=_OFFICIAL),
            _posting(city="北京").model_copy(update={"snapshot_id": first.snapshot.snapshot_id}),
        ):
            with pytest.raises(JobConflictError):
                import_job(store, item)
        with store.transaction() as tx:
            assert tx.list_jobs() == [first.job, second.job]
            assert tx.list_sources(first.job.job_id) == [first.source]
            assert tx.list_snapshots(first.source.source_id) == [first.snapshot]
            assert tx.list_sources(second.job.job_id) == [second.source]
            assert tx.list_snapshots(second.source.source_id) == [second.snapshot]


def test_late_import_failure_restores_job_history_and_verification(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with open_job_store(settings) as store:
        first = import_job(store, _posting(employer_id="E42"))
        other = import_job(store, _posting("平台乙", "B2", city="上海"))
        check = SourceVerification(
            source_id=first.source.source_id,
            snapshot_id=first.snapshot.snapshot_id,
            checked_at=_WHEN,
            status="open",
            evidence="原入口开放申请",
        )
        with store.transaction() as tx:
            tx.add_verification(check)
    # 新入口关联原岗位并改为上海，最后写入与平台乙的疑似关系时才出错。
    item = _posting("平台丙", "C3", employer_id="E42", city="上海", salary="25K", day=1)
    assert settings.jobs.path is not None
    with closing(sqlite3.connect(settings.jobs.path)) as db:
        db.execute(
            """CREATE TRIGGER reject_import AFTER INSERT ON relations
               BEGIN SELECT RAISE(ABORT, '私有关系写入故障'); END"""
        )
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("import-rollback"), open_job_store(settings) as store:
            with pytest.raises(JobConflictError) as error:
                import_job(store, item)
            assert isinstance(error.value.__cause__, sqlite3.IntegrityError)
            assert str(error.value.__cause__) == "私有关系写入故障"
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "request_id=import-rollback" in output and output.count("WARNING") == 1
        assert "岗位导入完成" not in output and "私有" not in output
    with open_job_store(settings) as reopened, reopened.transaction() as tx:
        assert tx.list_jobs() == [first.job, other.job]
        assert tx.find_source("平台丙", "C3") is None
        assert tx.get_snapshot(item.snapshot_id) is None
        assert tx.list_sources(first.job.job_id) == [first.source]
        assert tx.list_job_snapshots(first.job.job_id) == [first.snapshot]
        assert tx.list_job_snapshots(other.job.job_id) == [other.snapshot]
        assert tx.list_verifications(first.source.source_id) == [check]
        assert tx.list_relations(first.job.job_id) == tx.list_relations(other.job.job_id) == []


def test_reject_invalid_input_before_writing(settings: Settings) -> None:
    parsed = _posting().parsed
    conflict = JobField(
        evidence=(
            *parsed.company.evidence,
            FieldEvidence(source="blocks[7]", raw="公司：其他企业", value="其他企业"),
        )
    )
    with open_job_store(settings) as store:
        for fields in (
            {"platform": " "},
            {"parsed": ParsedJob()},
            {"parsed": parsed.model_copy(update={"company": conflict})},
            {"official_url": "https://example.org/"},
            {"official_url": "https://example.org/jobs?key=private"},
            {"collected_at": _WHEN.replace(tzinfo=None)},
        ):
            with pytest.raises(ValidationError):
                import_job(store, _posting().model_copy(update=fields))
        with store.transaction() as tx:
            assert tx.list_jobs() == []


def test_concurrent_same_number_keeps_every_snapshot(settings: Settings) -> None:
    items = [_posting(day=day) for day in range(4)]
    with open_job_store(settings) as store:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda item: import_job(store, item), items))
        with store.transaction() as tx:
            (job,) = tx.list_jobs()
            (source,) = tx.list_sources(job.job_id)
            assert tx.list_snapshots(source.source_id) == [result.snapshot for result in results]
            assert tx.get_latest_snapshot(job.job_id) == results[-1].snapshot


def test_import_logs_only_committed_counts_and_sanitized_conflicts(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("import-demo"), open_job_store(settings) as store:
            import_job(store, _posting(title="私有标题", employer_id="私有编号"))
            with pytest.raises(JobConflictError):
                import_job(store, _posting(employer_id="另一编号"))
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert output.count("岗位导入完成") == 1 and "新增入口=1" in output
        assert (
            "request_id=import-demo" in output and "岗位库事务完成" in output and "耗时" in output
        )
        assert "INFO" in output and output.count("WARNING") == 1 and "ERROR" not in output
        assert "私有" not in output and "example.org" not in output and "平台甲" not in output
