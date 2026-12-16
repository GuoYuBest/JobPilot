"""从通用解析结果提取招聘岗位及其字段证据。"""

from .job_parser import parse_jobs
from .parsed_jobs import FieldEvidence, JobField, ParsedJob, ParsedJobs

__all__ = ["FieldEvidence", "JobField", "ParsedJob", "ParsedJobs", "parse_jobs"]
