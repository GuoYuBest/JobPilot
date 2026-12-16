"""一次本地事务内的岗位读写。所有返回值均脱离数据库游标。"""

import sqlite3
from datetime import UTC, datetime
from threading import get_ident
from uuid import UUID

from backend.config.settings import SourceUrl
from backend.job_parser import ParsedJob

from .job_records import (
    DuplicateRelation,
    Job,
    JobSnapshot,
    JobSource,
    SourceMove,
    SourceVerification,
)

_JOB_SNAPSHOTS = """SELECT p.* FROM snapshots p JOIN sources s ON s.source_id=p.source_id
                    WHERE s.job_id=?"""


class JobConflictError(ValueError):
    """重复写入、关联冲突或基于过期版本修改。"""


def _bind_id(value: UUID) -> str:
    if not isinstance(value, UUID):
        raise ValueError("需要内部 UUID")
    return str(value)


def _read_snapshot(row: sqlite3.Row) -> JobSnapshot:
    data = dict(row)
    data["parsed"] = ParsedJob.model_validate_json(data["parsed"])
    return JobSnapshot.model_validate(data)


class JobTransaction:
    """仅在创建它的线程及事务作用域内有效。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._owner: int | None = get_ident()

    def _finish(self) -> None:
        self._owner = None

    @property
    def _db(self) -> sqlite3.Connection:
        if self._owner != get_ident():
            raise RuntimeError("事务已结束或不属于当前线程")
        return self._connection

    def save_job(self, job: Job) -> Job:
        """新建或按读取时的版本更新。返回版本在事务提交后生效。"""
        job = Job.model_validate(job)
        values = job.model_dump(mode="json")
        if job.revision == 0:
            self._db.execute(
                """INSERT INTO jobs
                   (job_id, revision, title, company, team, city, employer_job_id, official_url)
                   VALUES (:job_id, 1, :title, :company, :team, :city,
                           :employer_job_id, :official_url)""",
                values,
            )
        else:
            result = self._db.execute(
                """UPDATE jobs SET revision=revision+1, title=:title, company=:company,
                          team=:team, city=:city, employer_job_id=:employer_job_id,
                          official_url=:official_url
                   WHERE job_id=:job_id AND revision=:revision""",
                values,
            )
            if result.rowcount != 1:
                raise JobConflictError("岗位不存在或版本已更新，请重新核对")
        return job.model_copy(update={"revision": job.revision + 1})

    def get_job(self, job_id: UUID) -> Job | None:
        row = self._db.execute("SELECT * FROM jobs WHERE job_id=?", (_bind_id(job_id),)).fetchone()
        return Job.model_validate(dict(row)) if row else None

    def list_jobs(self) -> list[Job]:
        return [
            Job.model_validate(dict(row))
            for row in self._db.execute("SELECT * FROM jobs ORDER BY rowid")
        ]

    def find_identity_match(
        self, *, company: str | None, employer_job_id: str | None, official_url: SourceUrl | None
    ) -> Job | None:
        """只接受唯一归属。SQL 等号不匹配缺失值。"""
        db = self._db
        if official_url is None and (company is None or employer_job_id is None):
            return None
        rows = db.execute(
            """SELECT * FROM jobs
               WHERE (company=? AND employer_job_id=?) OR official_url=? LIMIT 2""",
            (company, employer_job_id, str(official_url) if official_url else None),
        ).fetchall()
        if len(rows) > 1:
            raise JobConflictError("官方身份指向多个岗位，请核对")
        return Job.model_validate(dict(rows[0])) if rows else None

    def list_duplicate_candidates(self, job: Job) -> list[UUID]:
        """公司、标题、城市均一致且双方尚无关系记录的其他岗位。"""
        rows = self._db.execute(
            """SELECT j.job_id FROM jobs j
               WHERE j.job_id<>:job_id AND company=:company AND title=:title AND city=:city
                 AND NOT EXISTS (
                     SELECT 1 FROM relations r
                     WHERE min(r.job_id,r.other_job_id)=min(:job_id,j.job_id)
                       AND max(r.job_id,r.other_job_id)=max(:job_id,j.job_id)
                 ) ORDER BY j.rowid""",
            job.model_dump(mode="json"),
        )
        return [UUID(row["job_id"]) for row in rows]

    def add_source(self, source: JobSource) -> None:
        self._db.execute(
            """INSERT INTO sources
               (source_id, job_id, kind, platform, platform_job_id, source_url)
               VALUES (:source_id, :job_id, :kind, :platform, :platform_job_id, :source_url)""",
            JobSource.model_validate(source).model_dump(mode="json"),
        )

    def reassign_source(
        self,
        source_id: UUID,
        *,
        from_job_id: UUID,
        to_job_id: UUID,
        recorded_at: datetime | None = None,
    ) -> None:
        """检查原归属并追加变更记录，快照和核验仍引用同一入口。"""
        move = SourceMove(
            source_id=source_id,
            from_job_id=from_job_id,
            to_job_id=to_job_id,
            recorded_at=recorded_at if recorded_at is not None else datetime.now(UTC),
        )
        result = self._db.execute(
            "UPDATE sources SET job_id=? WHERE source_id=? AND job_id=?",
            (_bind_id(to_job_id), _bind_id(source_id), _bind_id(from_job_id)),
        )
        if result.rowcount != 1:
            raise JobConflictError("入口不存在或归属已变化")
        if from_job_id == to_job_id:
            return
        self._db.execute(
            """INSERT INTO source_moves (source_id, from_job_id, to_job_id, recorded_at)
               VALUES (:source_id, :from_job_id, :to_job_id, :recorded_at)""",
            move.model_dump(mode="json"),
        )

    def list_source_moves(self, source_id: UUID) -> list[SourceMove]:
        """按实际写入顺序追溯入口历次归属，不依赖系统时钟单调递增。"""
        rows = self._db.execute(
            """SELECT source_id, from_job_id, to_job_id, recorded_at
               FROM source_moves WHERE source_id=? ORDER BY move_id""",
            (_bind_id(source_id),),
        )
        return [SourceMove.model_validate(dict(row)) for row in rows]

    def get_source(self, source_id: UUID) -> JobSource | None:
        row = self._db.execute(
            "SELECT * FROM sources WHERE source_id=?", (_bind_id(source_id),)
        ).fetchone()
        return JobSource.model_validate(dict(row)) if row else None

    def find_source(self, platform: str, platform_job_id: str) -> JobSource | None:
        if not all(isinstance(key, str) and key.strip() for key in (platform, platform_job_id)):
            raise ValueError("平台和平台职位编号均不能为空")
        row = self._db.execute(
            "SELECT * FROM sources WHERE platform=? AND platform_job_id=?",
            (platform.strip(), platform_job_id.strip()),
        ).fetchone()
        return JobSource.model_validate(dict(row)) if row else None

    def list_sources(self, job_id: UUID) -> list[JobSource]:
        rows = self._db.execute(
            "SELECT * FROM sources WHERE job_id=? ORDER BY rowid", (_bind_id(job_id),)
        )
        return [JobSource.model_validate(dict(row)) for row in rows]

    def add_snapshot(self, snapshot: JobSnapshot) -> None:
        snapshot = JobSnapshot.model_validate(snapshot)
        data = snapshot.model_dump(mode="json", exclude={"parsed"})
        # 排除 computed_field，回读时从完整证据重新计算 value 和 conflicts。
        data["parsed"] = snapshot.parsed.model_dump_json(round_trip=True)
        ParsedJob.model_validate_json(data["parsed"])
        self._db.execute(
            """INSERT INTO snapshots
               (snapshot_id, source_id, source_url, employer_job_id, official_url,
                collected_at, published_at, updated_at, raw_text, parsed)
               VALUES (:snapshot_id, :source_id, :source_url, :employer_job_id, :official_url,
                       :collected_at, :published_at, :updated_at, :raw_text, :parsed)""",
            data,
        )

    def get_snapshot(self, snapshot_id: UUID) -> JobSnapshot | None:
        row = self._db.execute(
            "SELECT * FROM snapshots WHERE snapshot_id=?", (_bind_id(snapshot_id),)
        ).fetchone()
        return _read_snapshot(row) if row else None

    def list_snapshots(self, source_id: UUID) -> list[JobSnapshot]:
        rows = self._db.execute(
            "SELECT * FROM snapshots WHERE source_id=? ORDER BY collected_at, rowid",
            (_bind_id(source_id),),
        )
        return [_read_snapshot(row) for row in rows]

    def list_job_snapshots(self, job_id: UUID) -> list[JobSnapshot]:
        """按采集时间和写入顺序合并当前入口的历史。"""
        rows = self._db.execute(
            _JOB_SNAPSHOTS + " ORDER BY p.collected_at, p.rowid", (_bind_id(job_id),)
        )
        return [_read_snapshot(row) for row in rows]

    def get_latest_snapshot(self, job_id: UUID) -> JobSnapshot | None:
        """按当前入口归属查询，采集时间相同时取最后写入的快照。"""
        row = self._db.execute(
            _JOB_SNAPSHOTS + " ORDER BY p.collected_at DESC, p.rowid DESC LIMIT 1",
            (_bind_id(job_id),),
        ).fetchone()
        return _read_snapshot(row) if row else None

    def add_verification(self, verification: SourceVerification) -> None:
        self._db.execute(
            """INSERT INTO verifications
               (verification_id, source_id, snapshot_id, checked_at, status, evidence)
               VALUES (:verification_id, :source_id, :snapshot_id,
                       :checked_at, :status, :evidence)""",
            SourceVerification.model_validate(verification).model_dump(mode="json"),
        )

    def list_verifications(self, source_id: UUID) -> list[SourceVerification]:
        rows = self._db.execute(
            "SELECT * FROM verifications WHERE source_id=? ORDER BY checked_at, rowid",
            (_bind_id(source_id),),
        )
        return [SourceVerification.model_validate(dict(row)) for row in rows]

    def add_relation(self, relation: DuplicateRelation) -> None:
        self._db.execute(
            """INSERT INTO relations (job_id, other_job_id, status, evidence, recorded_at)
               VALUES (:job_id, :other_job_id, :status, :evidence, :recorded_at)""",
            DuplicateRelation.model_validate(relation).model_dump(mode="json"),
        )

    def list_relations(self, job_id: UUID) -> list[DuplicateRelation]:
        rows = self._db.execute(
            """SELECT * FROM relations WHERE job_id=:id OR other_job_id=:id
               ORDER BY recorded_at, rowid""",
            {"id": _bind_id(job_id)},
        )
        return [DuplicateRelation.model_validate(dict(row)) for row in rows]
