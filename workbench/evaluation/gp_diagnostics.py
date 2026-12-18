"""GP-002 运行与只读归档共用的诊断契约。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

_Count = Annotated[int, Field(ge=0, le=2**53 - 1)]


class LimitDiagnostics(BaseModel):
    """GP-002 本次工作台请求的协作计量，未观测字段保留为空。"""

    model_config = ConfigDict(
        strict=True, extra="forbid", validate_assignment=True, hide_input_in_errors=True
    )
    manager_files: int | None = Field(default=None, ge=1, le=4)
    developer_files: int | None = Field(default=None, ge=1, le=4)
    manager_sources: int | None = Field(default=None, ge=0, le=4)
    developer_sources: int | None = Field(default=None, ge=0, le=4)
    first_gaps: _Count | None = None
    final_gaps: _Count | None = None
    independent_cases: _Count | None = None
    developer_padding_fixes: _Count | None = None
    tester_padding_fixes: _Count | None = None
    review_limit: bool | None = None
    review_duplicate: bool | None = None
    review_clean: bool | None = None
