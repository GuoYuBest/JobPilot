"""从已清洗的内容块中读取明确标注的字段和连续的章节。"""

import re
from collections.abc import Iterator

from backend.parser import ContentBlock

from .parsed_jobs import FieldEvidence

type Candidates = dict[str, list[FieldEvidence]]

_LABELS = {
    "job_id": ("岗位编号", "职位编号", "职位ID", "岗位ID", "Job ID"),
    "title": ("岗位名称", "职位名称", "岗位名", "职位名", "职位", "岗位", "Job Title"),
    "company": ("公司", "公司名称", "企业名称", "招聘公司", "招聘主体", "Company"),
    "city": ("工作地点", "工作城市", "所在城市", "城市", "驻场地点", "Location", "City"),
    "salary": ("薪资", "薪资范围", "薪酬", "薪酬范围", "职位薪资", "工资", "Salary"),
    "experience": ("经验", "工作经验", "经验要求", "工作年限", "Experience"),
    "education": ("学历", "学历要求", "教育背景", "Education"),
    "responsibilities": (
        "岗位职责",
        "工作职责",
        "职位职责",
        "工作内容",
        "职责",
        "Responsibilities",
    ),
    "requirements": (
        "任职要求",
        "任职资格",
        "岗位要求",
        "职位要求",
        "招聘要求",
        "要求",
        "Requirements",
        "Qualifications",
    ),
    "benefits": ("福利", "福利待遇", "公司福利", "职位福利", "岗位福利", "Benefits"),
}
_NAMES = {label.casefold(): key for key, labels in _LABELS.items() for label in labels}
_ALTERNATIVES = "|".join(map(re.escape, _NAMES))
_LABEL = re.compile(
    rf"^(?:【(?P<bracket>[^】]+)】\s*[:：]?\s*|(?P<label>{_ALTERNATIVES})"
    r"(?:\s*[:：]\s*|\s+|$))(?P<text>.*)$",
    re.I,
)
_SEPARATOR = re.compile(rf"[|｜;；]\s*(?=(?:{_ALTERNATIVES})\s*[:：])", re.I)
_SECTIONS = {"responsibilities", "requirements", "benefits"}
_BOUNDARIES = {"公司介绍", "职位描述", "岗位描述", "工作地址", "联系方式", "相关推荐", "其他"}
_UNDISCLOSED = {"-", "--", "未知", "暂无", "未披露", "未提供", "未公开", "未说明", "保密", "n/a"}


def add_candidate(fields: Candidates, name: str, source: str, raw: str, value: str | None) -> None:
    """保留未披露的标签原文，区分未知和明确的不限、面议。"""
    if value is not None and value.strip().casefold() in _UNDISCLOSED:
        value = None
    fields.setdefault(name, []).append(FieldEvidence(source=source, raw=raw, value=value))


def _split_lines(block: ContentBlock) -> Iterator[str]:
    for line in block.text.splitlines():
        for part in _SEPARATOR.split(line):
            if text := part.strip():
                yield text


def read_sections(blocks: tuple[ContentBlock, ...], *, source: str = "blocks") -> Candidates:
    """标量只取紧随标签的一行，章节保留列表和段落，遇其他标题停止。"""
    fields: Candidates = {}
    name: str | None = None
    start = 0
    lines: list[str] = []
    raw: list[str] = []
    heading: tuple[str, str] | None = None

    def finish_field() -> None:
        if name and lines:
            path = f"blocks[{start}]" if source == "blocks" else source
            add_candidate(fields, name, path, "\n".join(raw), "\n".join(lines))
        lines.clear()
        raw.clear()

    for index, block in enumerate(blocks):
        if block.kind == "code":
            finish_field()
            name = None
            continue
        for text in _split_lines(block):
            match = _LABEL.fullmatch(text)
            label = (match["bracket"] or match["label"]).strip().casefold() if match else ""
            if match and label in _NAMES:
                finish_field()
                name = _NAMES[label]
                start = index
                raw.append(text)
                if match["text"]:
                    lines.append(match["text"])
            elif (
                block.kind == "heading"
                or text.rstrip("：:") in _BOUNDARIES
                or text.endswith(("：", ":"))
                or match
            ):
                finish_field()
                name = None
                if block.kind == "heading" and block.level == 1 and source == "blocks":
                    heading = f"blocks[{index}]", text
            elif name:
                lines.append(text)
                raw.append(text)
            if lines and name not in _SECTIONS:
                finish_field()
                name = None
    finish_field()
    if heading and "title" not in fields:
        path, text = heading
        add_candidate(fields, "title", path, text, text)
    return fields
