"""单页岗位解析。列表只使用各 JobPosting 的私有证据。"""

from backend.logger import get_logger, log_operation
from backend.parser import ParsedPage
from backend.parser.json_ld import iter_schema_nodes

from .job_posting import read_posting
from .job_sections import Candidates, add_candidate, read_sections
from .parsed_jobs import FieldEvidence, JobField, JobWarning, PageKind, ParsedJob, ParsedJobs

_logger = get_logger("job_parser")
_LIST_TITLES = {"职位列表", "岗位列表", "招聘列表", "在招职位", "在招岗位", "招聘搜索结果"}


def _build_job(fields: Candidates) -> ParsedJob | None:
    if not any(item.value for items in fields.values() for item in items):
        return None
    return ParsedJob.model_validate(
        {key: JobField(evidence=tuple(items)) for key, items in fields.items()}
    )


def _has_job_labels(fields: Candidates) -> bool:
    # 单独的页面标题、公司介绍或地址都不足以证明存在岗位。
    names = fields.keys()
    has_named_title = any(item.value and item.raw != item.value for item in fields.get("title", ()))
    has_section = any(
        not item.raw.casefold().startswith(("要求", "requirements", "qualifications"))
        for key in ("responsibilities", "requirements")
        for item in fields.get(key, ())
    )
    has_labels = bool(names & {"salary", "job_id"}) or has_named_title or has_section
    return (has_labels and len(names) >= 2) or {"responsibilities", "requirements"} <= names


def _has_multiple_jobs(page: ParsedPage, fields: Candidates) -> bool:
    if any(len(fields.get(key, ())) > 1 for key in ("job_id", "title")):
        return True
    # 多张无编号的职位卡片，丢失 DOM 分组后不能可靠地把字段分回各岗位。
    repeated = sum(
        len(fields.get(key, ())) > 1
        for key in ("company", "city", "salary", "responsibilities", "requirements")
    )
    if repeated >= 2:
        return True
    titles = 0
    salary_blocks = {item.source for item in fields.get("salary", ())}
    salary_sections: set[int] = set()
    section = 0
    for index, block in enumerate(page.blocks):
        if block.kind == "heading":
            if block.text in _LIST_TITLES:
                return True
            if block.level == 1:
                titles += 1
            if block.level == 2:
                section += 1
        elif section and f"blocks[{index}]" in salary_blocks:
            salary_sections.add(section)
    return len(salary_sections) > 1 or (titles > 1 and _has_job_labels(fields))


def _parse_page(
    page: ParsedPage, warnings: list[JobWarning]
) -> tuple[PageKind, tuple[ParsedJob, ...]]:
    postings = [
        (path, node)
        for index, record in enumerate(page.json_ld)
        for path, node, types in iter_schema_nodes(record, f"json_ld[{index}]", include_items=True)
        if "JobPosting" in types
    ]
    is_list = (
        page.page_type == "job_list"
        or len(postings) > 1
        or any(".itemListElement" in path for path, _ in postings)
    )
    # 通用层可能已用 JSON-LD 描述补齐正文，不能再当作第二份可见证据。
    visible: Candidates = {}
    has_fallback = page.method == "json_ld" and bool(postings) and bool(page.blocks)
    if not is_list and not has_fallback:
        visible = read_sections(page.blocks)
        is_list = _has_multiple_jobs(page, visible)
    if is_list:
        jobs = []
        for path, node in postings:
            job = _build_job(read_posting(path, node, warnings))
            if job:
                jobs.append(job)
        if not jobs or len(jobs) != len(postings):
            warnings.append("unresolved_list")
        return "list", tuple(jobs)

    fields = read_posting(*postings[0], warnings) if postings else {}
    if has_fallback and page.blocks[0].kind == "heading" and page.blocks[0].level == 1:
        visible = read_sections(page.blocks[:1])
    for key, items in visible.items():
        fields.setdefault(key, []).extend(items)
    if "title" not in fields and page.title:
        add_candidate(fields, "title", "title", page.title, page.title)
    if not postings and not _has_job_labels(fields):
        warnings.append("unknown_page")
        return "unknown", ()
    if not has_fallback and any(b.kind != "heading" for b in page.blocks):
        text = page.text
        fields.setdefault("description", []).insert(
            0, FieldEvidence(source="text", raw=text, value=text)
        )
    job = _build_job(fields)
    if job is None:
        warnings.append("unknown_page")
        return "unknown", ()
    return "detail", (job,)


def parse_jobs(page: ParsedPage) -> ParsedJobs:
    """解析 parse_html 的结果。不下载页面、不调用模型、不写入数据库。"""
    with log_operation(_logger, "岗位解析", expected=(ValueError,)) as stats:
        if not isinstance(page, ParsedPage):
            raise ValueError("请传入 ParsedPage")
        warnings: list[JobWarning] = list(page.warnings)
        kind, jobs = _parse_page(page, warnings)
        result = ParsedJobs(
            source_url=page.source_url,
            kind=kind,
            jobs=jobs,
            warnings=tuple(dict.fromkeys(warnings)),
        )
        conflicts = sum(len(job.conflicts) for job in jobs)
        stats.update(岗位数=len(jobs), 待核对字段数=conflicts, 提示数=len(result.warnings))
        if conflicts or result.warnings:
            _logger.warning(
                "岗位解析存在待核对项 | 待核对字段数=%d | 提示数=%d",
                conflicts,
                len(result.warnings),
            )
        return result
