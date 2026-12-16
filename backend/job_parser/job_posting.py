"""只解释 JobPosting 内明确披露的字段，不解析远程引用或推算薪资。"""

import json
from decimal import Decimal, InvalidOperation
from html import unescape

from bs4 import BeautifulSoup
from pydantic import JsonValue

from backend.parser import ContentBlock
from backend.parser.html_content import extract_content

from .job_sections import Candidates, add_candidate, read_sections
from .parsed_jobs import JobWarning

_FIELDS = {
    "identifier": "job_id",
    "title": "title",
    "hiringOrganization": "company",
    "jobLocation": "city",
    "baseSalary": "salary",
    "experienceRequirements": "experience",
    "educationRequirements": "education",
    "responsibilities": "responsibilities",
    "qualifications": "requirements",
    "jobBenefits": "benefits",
    "description": "description",
}


def _read_fragment(text: str) -> tuple[ContentBlock, ...]:
    if "<" in text:
        return extract_content(BeautifulSoup(text, "lxml"))[1]
    # 纯文本描述中的换行也是章节边界，不能按 HTML 空白折叠。
    plain = unescape(text).strip()
    return (ContentBlock(kind="paragraph", text=plain),) if plain else ()


def _read_text(value: JsonValue) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _read_amount(value: JsonValue) -> str | None:
    if not isinstance(value, int | float | str) or isinstance(value, bool):
        return None
    text = str(value).strip()
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    return text if amount.is_finite() and amount >= 0 else None


def _read_salary(salary: dict[str, JsonValue]) -> str | None:
    value = salary.get("value")
    amount: str | None
    unit = None
    if isinstance(value, dict):
        unit = _read_text(value.get("unitText"))
        if "minValue" in value or "maxValue" in value:
            low = _read_amount(value.get("minValue"))
            high = _read_amount(value.get("maxValue"))
            if low and high and Decimal(low) <= Decimal(high):
                amount = f"{low}–{high}"
            elif low and "maxValue" not in value:
                amount = f"≥{low}"
            elif high and "minValue" not in value:
                amount = f"≤{high}"
            else:
                return None
        else:
            amount = _read_amount(value.get("value"))
    else:
        amount = _read_amount(value)
    if not amount:
        return None
    currency = _read_text(salary.get("currency"))
    return " ".join(part for part in (currency, amount, unit) if part)


def _read_value(name: str, value: JsonValue) -> str | None:
    if name == "job_id":
        identifier = value.get("value") if isinstance(value, dict) else value
        if isinstance(identifier, int) and not isinstance(identifier, bool):
            return str(identifier)
        return _read_text(identifier)
    if isinstance(value, dict):
        if name == "company":
            return _read_text(value.get("name"))
        if name == "city":
            address = value.get("address", value)
            if isinstance(address, dict):
                return _read_text(address.get("addressLocality"))
        if name == "salary":
            return _read_salary(value)
        if name == "education":
            return _read_text(value.get("credentialCategory"))
        if name == "experience":
            months = value.get("monthsOfExperience")
            if type(months) is int and months >= 0:
                return f"{months} 个月"
        return None
    if name == "salary":
        return _read_text(value) or _read_amount(value)
    if text := _read_text(value):
        return "\n".join(block.text for block in _read_fragment(text)) or None
    return None


def read_posting(path: str, node: dict[str, JsonValue], warnings: list[JobWarning]) -> Candidates:
    fields: Candidates = {}
    for key, name in _FIELDS.items():
        if key not in node or node[key] is None:
            continue
        data = node[key]
        source = f"{path}.{key}"
        raw = (
            data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, allow_nan=False)
        )
        if not raw.strip():
            continue
        if name == "description" and isinstance(data, str):
            blocks = _read_fragment(data)
            value = "\n".join(block.text for block in blocks) or None
            for field, evidence in read_sections(blocks, source=source).items():
                fields.setdefault(field, []).extend(evidence)
        elif isinstance(data, list) and name in {
            "city",
            "experience",
            "education",
            "benefits",
            "requirements",
            "responsibilities",
        }:
            items = [_read_value(name, item) for item in data]
            if None in items:
                warnings.append("invalid_field")
            separator = "、" if name == "city" else "\n"
            value = separator.join(item for item in items if item) or None
        else:
            value = _read_value(name, data)
        if value is None:
            warnings.append("invalid_field")
        add_candidate(fields, name, source, raw, value)
    return fields
