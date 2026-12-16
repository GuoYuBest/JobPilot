"""用虚构 HTML 和 JSON-LD 验证单页岗位解析。"""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from backend.config import LoggingSettings
from backend.job_parser import FieldEvidence, ParsedJobs, parse_jobs
from backend.logger import configure_logging, request_context, shutdown_logging
from backend.parser import parse_html


def _script(data: object) -> str:
    return f'<script type="application/ld+json">{json.dumps(data, ensure_ascii=False)}</script>'


def test_structured_detail_keeps_source_and_conflicting_page_fields() -> None:
    posting = {
        "@type": ["Thing", "https://schema.org/JobPosting"],
        "title": "交付工程师",
        "identifier": {"@type": "PropertyValue", "value": "F-007"},
        "hiringOrganization": {"name": "示例甲公司"},
        "jobLocation": {"address": {"addressLocality": "深圳"}},
        "baseSalary": {
            "currency": "CNY",
            "value": {"minValue": 20000, "maxValue": 30000, "unitText": "MONTH"},
        },
        "experienceRequirements": "5–10 年",
        "educationRequirements": {"credentialCategory": "本科"},
        "responsibilities": "<ul><li>部署系统</li><li>组织验收</li></ul>",
        "qualifications": "3 年以上云架构经验",
        "jobBenefits": ["年假", "餐补"],
        "description": "简版说明",
        "url": "https://example.org/untrusted?private=1",
    }
    page = parse_html(
        _script({"@graph": [{"@type": "WebPage", "mainEntity": posting}]})
        + """<main><h1>现场交付</h1><p>工作地点：上海</p><p>薪资：25K·13薪</p>
            <p>任职要求：3 年以上云架构经验</p><p>负责全部交付流程</p>
            <h2>公司介绍</h2><p>更多说明</p></main>""",
        source_url="https://example.org/jobs/7",
    )
    before = page.model_dump_json()
    result = parse_jobs(page)
    assert page.model_dump_json() == before
    assert result.kind == "detail" and result.warnings == ()
    assert str(result.source_url) == "https://example.org/jobs/7"
    (job,) = result.jobs
    assert (job.job_id.value, job.title.value, job.company.value) == (
        "F-007",
        "交付工程师",
        "示例甲公司",
    )
    assert job.city.value == "深圳" and job.salary.value == "CNY 20000–30000 MONTH"
    assert job.experience.value == "5–10 年" and job.education.value == "本科"
    assert job.responsibilities.value == "部署系统\n组织验收"
    assert job.requirements.value == "3 年以上云架构经验" and job.benefits.value == "年假\n餐补"
    assert job.description.value == page.text
    assert job.description.evidence[1].raw == "简版说明"
    assert job.conflicts == ("title", "city", "salary", "requirements")
    first, second = job.city.evidence
    assert first.source == "json_ld[0].@graph[0].mainEntity.jobLocation"
    assert json.loads(first.raw) == posting["jobLocation"]
    assert (second.source, second.raw, second.value) == ("blocks[1]", "工作地点：上海", "上海")
    assert job.salary.evidence[1].raw == "薪资：25K·13薪"
    payload = json.loads(result.model_dump_json())
    assert payload["jobs"][0]["salary"]["value"] == job.salary.value
    assert "untrusted" not in str(payload)


def test_visible_labels_and_section_boundaries_preserve_distinct_experience() -> None:
    page = parse_html(
        """
        <article><h1>实施工程师</h1><p>职位编号: 002</p>
        <table><tr><th>公司名称</th><td>示例乙公司</td></tr></table>
        <dl><dt>城市</dt><dd>深圳</dd></dl>
        <p>工作经验：5–10 年<br>学历要求：不限<br>薪资：面议</p>
        <h2>岗位职责</h2><ol><li>系统集成</li><li>交付培训</li></ol>
        <p>【任职要求】</p><p>5 年云架构经验</p><p>熟悉 Python</p>
        <h3>其他说明</h3><p>未纳入要求</p>
        <p>福利待遇：带薪假</p><p>午餐</p>
        <pre>公司：其他公司</pre><p>未纳入福利</p></article>
        """
    )
    result = parse_jobs(page)
    assert result.kind == "detail" and result.source_url is None
    (job,) = result.jobs
    assert job.title.value == "实施工程师" and job.job_id.value == "002"
    assert job.company.value == "示例乙公司" and job.city.value == "深圳"
    assert job.experience.value == "5–10 年"
    assert job.education.value == "不限" and job.salary.value == "面议"
    assert job.responsibilities.value == "系统集成\n交付培训"
    assert job.requirements.value == "5 年云架构经验\n熟悉 Python"
    assert job.benefits.value == "带薪假\n午餐"
    assert job.requirements.evidence[0].raw.startswith("【任职要求】\n")
    assert job.conflicts == () and job.description.value == page.text


def test_plain_description_extracts_lines_once_without_following_links() -> None:
    posting = {
        "@type": "JobPosting",
        "title": "示例岗位",
        "description": "岗位职责：交付\n任职要求：3 年开发经验\n福利：未披露",
        "experienceRequirements": {"monthsOfExperience": 36},
        "jobLocation": [{"address": {"addressLocality": city}} for city in ("北京", "深圳")],
        "identifier": 42,
    }
    with patch("socket.socket.connect", side_effect=AssertionError("禁止联网")):
        result = parse_jobs(parse_html(_script(posting)))
    (job,) = result.jobs
    assert job.job_id.value == "42" and job.city.value == "北京、深圳"
    assert job.experience.value == "36 个月"
    assert job.requirements.value == "3 年开发经验" and job.responsibilities.value == "交付"
    assert len(job.requirements.evidence) == 1
    assert job.requirements.evidence[0].source == "json_ld[0].description"
    assert job.benefits.value is None and job.benefits.evidence[0].raw == "福利：未披露"
    assert job.salary.value is None and job.salary.evidence == ()
    assert job.description.value == posting["description"] and job.conflicts == ()


def test_multi_job_page_never_assigns_shared_fields_to_a_record() -> None:
    postings = [
        {"@type": "JobPosting", "title": "甲", "description": "<h2>职责</h2><p>编写文档</p>"},
        {"@type": "JobPosting", "title": "乙", "description": "福利：年假", "baseSalary": 3000},
    ]
    result = parse_jobs(parse_html(_script(postings) + "<h1>列表</h1><p>公司：不能借用</p>"))
    assert result.kind == "list"
    first, second = result.jobs
    assert first.title.value == "甲" and second.title.value == "乙"
    assert first.responsibilities.value == "编写文档" and second.responsibilities.value is None
    assert first.salary.value is None and second.salary.value == "3000"
    assert first.description.value == "职责\n编写文档" and second.description.value == "福利：年假"
    assert first.company.value is second.company.value is None
    assert second.benefits.evidence[0].source == "json_ld[1].description"


def test_empty_item_does_not_create_a_blank_job_or_promote_the_remaining_detail() -> None:
    data = [{"@type": "JobPosting"}, {"@type": "JobPosting", "title": "乙"}]
    result = parse_jobs(parse_html(_script(data) + "<p>城市：北京</p>"))
    assert result.kind == "list" and "unresolved_list" in result.warnings
    (job,) = result.jobs
    assert job.title.value == "乙" and job.city.value is None


def test_heading_and_html_fallback_do_not_duplicate_description_sections() -> None:
    data = {
        "@type": "JobPosting",
        "title": "开发",
        "description": "<h2>岗位职责</h2><p>开发功能</p><aside>推荐</aside>",
    }
    page = parse_html(_script(data) + "<h1>开发岗位</h1>")
    assert page.method == "json_ld"
    (job,) = parse_jobs(page).jobs
    assert job.conflicts == ("title",)
    assert job.title.evidence[1].source == "blocks[0]"
    assert job.description.value == "岗位职责\n开发功能"
    assert len(job.responsibilities.evidence) == 1
    assert job.responsibilities.evidence[0].source == "json_ld[0].description"


def test_single_item_list_is_not_a_detail_page() -> None:
    node = {
        "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "item": {"@type": "http://schema.org/JobPosting", "title": "甲"}},
        ],
    }
    page = parse_html(_script(node) + "<h1>招聘清单</h1><p>公司：页面公司</p>")
    assert page.page_type == "generic"
    result = parse_jobs(page)
    assert result.kind == "list"
    (job,) = result.jobs
    assert job.title.value == "甲" and job.company.value is job.description.value is None


def test_explicit_title_and_inline_labels_precede_site_heading() -> None:
    page = parse_html(
        "<h1>招聘详情</h1><p>职位名称：实施工程师｜公司：示例甲公司；工作城市：南京</p>"
        "<p>岗位职责：部署；回访 | 福利：年假</p>"
    )
    (job,) = parse_jobs(page).jobs
    assert job.title.value == "实施工程师" and job.company.value == "示例甲公司"
    assert job.city.value == "南京" and job.benefits.value == "年假"
    assert job.responsibilities.value == "部署；回访" and job.conflicts == ()


def test_different_salary_labels_in_one_detail_remain_available_for_review() -> None:
    page = parse_html(
        "<h1>开发工程师</h1><p>薪资：20K</p><p>薪酬：25K</p>"
        "<h2>工作职责</h2><p>开发</p><h2>任职资格</h2><p>熟悉测试</p>"
    )
    result = parse_jobs(page)
    assert result.kind == "detail"
    (job,) = result.jobs
    assert job.conflicts == ("salary",)
    assert [item.value for item in job.salary.evidence] == ["20K", "25K"]


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ({"minValue": "3000"}, "≥3000"),
        ({"maxValue": 9000, "unitText": "DAY"}, "≤9000 DAY"),
        ({"value": 0}, "0"),
        ({"minValue": 5000, "maxValue": 2000}, None),
        ({"minValue": -1, "maxValue": 2000}, None),
        ({"minValue": "NaN"}, None),
    ],
)
def test_salary_only_uses_disclosed_units_and_valid_ranges(
    amount: dict[str, object], expected: str | None
) -> None:
    data = {"@type": "JobPosting", "title": "甲", "baseSalary": {"value": amount}}
    result = parse_jobs(parse_html(_script(data)))
    assert result.jobs[0].salary.value == expected
    assert ("invalid_field" in result.warnings) == (expected is None)
    assert result.jobs[0].description.value is None and "no_content" in result.warnings


@pytest.mark.parametrize(
    "body",
    [
        "<h1>甲</h1><p>薪资：A</p><h1>乙</h1><p>薪资：B</p>",
        "<p>职位名称：甲</p><p>岗位编号：1</p><p>职位名称：乙</p><p>岗位编号：2</p>",
        "<p>公司：甲</p><p>薪资：A</p><p>公司：乙</p><p>薪资：B</p>",
        "<p>职位名称：甲</p><p>职位名称：乙</p>",
        "<h1>在招岗位</h1><ul><li>工程师甲</li><li>工程师乙</li></ul>",
        "<h2>岗位甲</h2><p>薪资：甲薪</p><h2>岗位乙</h2><p>薪资：乙薪</p>",
        "<h2>甲</h2><p>岗位职责：开发</p><p>任职要求：本科</p>"
        "<h2>乙</h2><p>岗位职责：交付</p><p>任职要求：硕士</p>",
    ],
)
def test_plain_list_reports_ambiguous_boundaries(body: str) -> None:
    result = parse_jobs(parse_html(body))
    assert result.kind == "list" and result.jobs == () and "unresolved_list" in result.warnings


@pytest.mark.parametrize(
    "html",
    [
        "<title>加载中</title>",
        "<article><h1>技术文章</h1><p>有关薪资的文章</p></article>",
        "<article><h1>系统部署</h1><h2>要求</h2><p>先安装依赖</p></article>",
        _script({"@type": "JobPosting"}),
        "<p>公司：甲</p>",
    ],
)
def test_non_job_or_empty_page_is_unknown(html: str) -> None:
    page = parse_html(html)
    result = parse_jobs(page)
    assert result.kind == "unknown" and result.jobs == ()
    assert result.warnings == (*page.warnings, "unknown_page")


def test_malformed_fields_do_not_discard_usable_details() -> None:
    node = {
        "@type": "JobPosting",
        "title": "示例岗位",
        "identifier": False,
        "hiringOrganization": {"name": ["不可用"]},
        "baseSalary": {"value": True},
        "jobLocation": [{"address": {"addressLocality": "厦门"}}, {"name": "园区"}],
        "educationRequirements": "未披露",
    }
    result = parse_jobs(
        parse_html(
            '<script type="application/ld+json">{</script>'
            + _script(node)
            + "<p>公司：示例丙公司</p><p>薪资：面议</p><p>学历：本科</p>"
        )
    )
    assert result.warnings == ("invalid_json_ld", "invalid_field")
    (job,) = result.jobs
    assert job.job_id.value is None and job.city.value == "厦门"
    assert job.company.value == "示例丙公司" and job.salary.value == "面议"
    assert job.salary.evidence[0].value is None and job.education.value == "本科"
    assert job.conflicts == ()


def test_invalid_inputs_rejected_without_echo() -> None:
    with pytest.raises(ValueError):
        parse_jobs("不是页面")  # type: ignore[arg-type]
    with pytest.raises(ValidationError) as error:
        FieldEvidence(source="private", raw="private", value=" ")
    assert "private" not in str(error.value)
    with pytest.raises(ValidationError):
        ParsedJobs(source_url=None, kind="detail", jobs=(), warnings=())
    with pytest.raises(ValidationError):
        ParsedJobs.model_validate(
            {
                "source_url": "https://example.org/?secret=1",
                "kind": "unknown",
                "jobs": (),
                "warnings": (),
            }
        )


def test_concurrent_pages_do_not_share_evidence() -> None:
    pages = [parse_html(f"<h1>岗位{i}</h1><p>薪资：{i}K</p>") for i in range(1, 13)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [result.jobs[0] for result in pool.map(parse_jobs, pages)]
    assert [job.salary.value for job in jobs] == [f"{i}K" for i in range(1, 13)]


def test_log_levels_and_redaction(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    page = parse_html(
        _script({"@type": "JobPosting", "title": "私有岗位"})
        + "<h1>私有正文</h1><p>薪资：私有薪酬</p>",
        source_url="https://example.org/private-source",
    )
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("job-demo"):
            parse_jobs(page)
            with patch(
                "backend.job_parser.job_parser.read_posting", side_effect=RuntimeError("私有异常")
            ):
                with pytest.raises(RuntimeError):
                    parse_jobs(page)
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "request_id=job-demo" in output and "耗时" in output and "岗位数=1" in output
        assert "INFO" in output and "WARNING" in output and output.count("ERROR") == 1
        assert "待核对字段数=1" in output and output.count("异常调用栈 RuntimeError") == 1
        assert "私有" not in output and "private-source" not in output
