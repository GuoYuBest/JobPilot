"""岗位字段保留所有候选值。解析结果与投递状态和检索快照相互独立。"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, computed_field, model_validator

from backend.config.settings import SourceUrl
from backend.parser.parsed_page import ParseWarning

type _Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type JobWarning = ParseWarning | Literal["invalid_field", "unresolved_list", "unknown_page"]
type PageKind = Literal["detail", "list", "unknown"]

_CONFIG = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class FieldEvidence(BaseModel):
    """source 指向 ParsedPage 中的字段或内容块，raw 为来源原文。"""

    model_config = _CONFIG

    source: _Text
    raw: Annotated[str, StringConstraints(min_length=1)]
    value: _Text | None


class JobField(BaseModel):
    model_config = _CONFIG

    evidence: tuple[FieldEvidence, ...] = ()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def value(self) -> str | None:
        """候选按来源优先级排列。未披露或无法读取的值不能覆盖有效值。"""
        return next((item.value for item in self.evidence if item.value is not None), None)


class ParsedJob(BaseModel):
    """结构化字段优先，完整正文优先取详情页可见内容。"""

    model_config = _CONFIG

    job_id: JobField = JobField()
    title: JobField = JobField()
    company: JobField = JobField()
    city: JobField = JobField()
    salary: JobField = JobField()
    experience: JobField = JobField()
    education: JobField = JobField()
    responsibilities: JobField = JobField()
    requirements: JobField = JobField()
    benefits: JobField = JobField()
    description: JobField = JobField()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def conflicts(self) -> tuple[str, ...]:
        """不同文字仅提示核对。页面正文和结构化摘要本来就可能详略不同。"""
        fields = []
        for name in type(self).model_fields:
            if name == "description":
                continue
            field: JobField = getattr(self, name)
            values = {" ".join(item.value.split()) for item in field.evidence if item.value}
            if len(values) > 1:
                fields.append(name)
        return tuple(fields)


class ParsedJobs(BaseModel):
    model_config = _CONFIG

    source_url: SourceUrl | None
    kind: PageKind
    jobs: tuple[ParsedJob, ...]
    warnings: tuple[JobWarning, ...]

    @model_validator(mode="after")
    def _check_cardinality(self) -> Self:
        if self.kind == "detail" and len(self.jobs) != 1:
            raise ValueError("详情页必须对应一个岗位")
        if self.kind == "unknown" and self.jobs:
            raise ValueError("未识别的页面不能返回岗位")
        return self
