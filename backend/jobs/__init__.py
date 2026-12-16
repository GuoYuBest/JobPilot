"""本机岗位管理的导入、拆分、历史对比、核验判断与事务存储入口。"""

from .job_availability import JobAvailability, SourceAvailability, get_job_availability
from .job_history import FieldChange, compare_snapshots
from .job_import import JobImportResult, import_job
from .job_records import (
    DuplicateRelation,
    Job,
    JobImport,
    JobSnapshot,
    JobSource,
    JobSplit,
    SourceMove,
    SourceVerification,
)
from .job_split import JobSplitResult, split_job
from .job_store import JobCommitUnknownError, JobStore, open_job_store
from .job_transaction import JobConflictError, JobTransaction

__all__ = [
    "DuplicateRelation",
    "FieldChange",
    "Job",
    "JobAvailability",
    "JobCommitUnknownError",
    "JobConflictError",
    "JobImport",
    "JobImportResult",
    "JobSnapshot",
    "JobSource",
    "JobSplit",
    "JobSplitResult",
    "JobStore",
    "JobTransaction",
    "SourceAvailability",
    "SourceMove",
    "SourceVerification",
    "compare_snapshots",
    "get_job_availability",
    "import_job",
    "open_job_store",
    "split_job",
]
