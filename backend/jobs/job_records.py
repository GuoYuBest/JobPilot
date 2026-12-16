"""岗位、入口和历史各用独立的内部编号，外部编号仅在其来源范围内解释。"""

from datetime import UTC
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    model_validator,
)

from backend.config.settings import SourceUrl
from backend.job_parser import ParsedJob

type _Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type _Time = Annotated[
    AwareDatetime,
    AfterValidator(lambda value: value.astimezone(UTC)),
    PlainSerializer(lambda value: value.isoformat(timespec="microseconds"), when_used="json"),
]


class _Record(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True, revalidate_instances="always"
    )


class Job(_Record):
    """标准岗位。revision 为零表示尚未新增，之后由存储层递增。"""

    job_id: UUID = Field(default_factory=uuid4)
    revision: int = Field(default=0, strict=True, ge=0)
    title: _Text
    company: _Text | None = None
    team: _Text | None = None
    city: _Text | None = None
    employer_job_id: _Text | None = None
    official_url: SourceUrl | None = None


class _SourceDetails(_Record):
    kind: Literal["official", "platform", "manual"]
    platform: _Text
    platform_job_id: _Text | None = None


class JobSource(_SourceDetails):
    """稳定的原始入口，平台编号不充当企业职位编号。"""

    source_id: UUID = Field(default_factory=uuid4)
    job_id: UUID
    source_url: SourceUrl | None = None


class JobSplit(_Record):
    """已确认的拆分请求。保留新岗位编号，便于提交中断后核对。"""

    job_id: UUID
    revision: int = Field(strict=True, gt=0)
    source_ids: tuple[UUID, ...] = Field(min_length=1)
    new_job_id: UUID = Field(default_factory=uuid4)
    evidence: _Text

    @model_validator(mode="after")
    def _check_selection(self) -> Self:
        if self.job_id == self.new_job_id:
            raise ValueError("拆分需要新的岗位编号")
        if len(set(self.source_ids)) != len(self.source_ids):
            raise ValueError("拆分入口不能重复")
        return self


class SourceMove(_Record):
    """入口归属变更。原始快照和核验记录仍引用该入口。"""

    source_id: UUID
    from_job_id: UUID
    to_job_id: UUID
    recorded_at: _Time


class _SnapshotContent(_Record):
    snapshot_id: UUID = Field(default_factory=uuid4)
    source_url: SourceUrl | None = None
    employer_job_id: _Text | None = None
    official_url: SourceUrl | None = None
    collected_at: _Time
    published_at: _Time | None = None
    updated_at: _Time | None = None
    raw_text: str = Field(pattern=r"\S")
    parsed: ParsedJob

    def validate_identity(self) -> None:
        """仅在用于生成标准岗位时要求可用的身份信息。"""
        if not self.parsed.title.value:
            raise ValueError("导入岗位需要标题")
        if "company" in self.parsed.conflicts:
            raise ValueError("招聘主体有冲突，请核对后导入")
        if self.official_url and not (self.official_url.path or "").strip("/"):
            raise ValueError("不能用网站首页代替官方职位详情")


class JobSnapshot(_SnapshotContent):
    """仅保存获准保留的单岗原文和对应解析证据。"""

    source_id: UUID


class JobImport(_SourceDetails, _SnapshotContent):
    """单次采集。外部编号及官方详情链接由可信调用方按各自含义提供。"""

    @model_validator(mode="after")
    def _check_identity(self) -> Self:
        self.validate_identity()
        return self


class SourceVerification(_Record):
    """核验独立于正文快照，访问失败时无需编造空快照。"""

    verification_id: UUID = Field(default_factory=uuid4)
    source_id: UUID
    snapshot_id: UUID | None = None
    checked_at: _Time
    status: Literal[
        "open",
        "closed",
        "stale",
        "unverified",
        "login_expired",
        "access_failed",
        "parse_failed",
        "not_found",
    ]
    evidence: _Text


class DuplicateRelation(_Record):
    """两个独立标准岗位间的核对结果。"""

    job_id: UUID
    other_job_id: UUID
    status: Literal["suspected", "distinct"]
    evidence: _Text
    recorded_at: _Time

    @model_validator(mode="after")
    def _check_pair(self) -> Self:
        if self.job_id == self.other_job_id:
            raise ValueError("重复关系需要两个不同岗位")
        return self
