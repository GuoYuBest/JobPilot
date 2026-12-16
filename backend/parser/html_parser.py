"""离线解析单页 HTML。每次调用独立持有页面树和诊断信息。"""

from bs4 import BeautifulSoup
from pydantic import ConfigDict, JsonValue, TypeAdapter

from backend.config.settings import SourceUrl
from backend.logger import get_logger, log_operation

from .html_content import extract_content
from .json_ld import read_json_ld, select_primary
from .parsed_page import ParsedPage, ParseWarning

_logger = get_logger("parser")
_SOURCE_URL = TypeAdapter(SourceUrl, config=ConfigDict(hide_input_in_errors=True))


def _first_text(*values: JsonValue) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def parse_html(html: str, *, source_url: str | None = None) -> ParsedPage:
    """解析已解码的 HTML 字符串。无有效正文时返回带 no_content 的空结果。"""
    with log_operation(_logger, "HTML 解析", expected=(ValueError,)) as stats:
        if not isinstance(html, str) or not html.strip():
            raise ValueError("请传入非空的 HTML 字符串")
        source = (
            _SOURCE_URL.validate_python(source_url, strict=True) if source_url is not None else None
        )
        soup = BeautifulSoup(html, "lxml")
        warnings: list[ParseWarning] = []
        records = read_json_ld(soup, warnings)
        page_type, primary = select_primary(records)
        title_tag = soup.select_one("head > title")
        document_title = title_tag.get_text() if title_tag else None
        method, blocks = extract_content(soup)
        if page_type == "generic" and soup.find("article"):
            page_type = "article"

        # 结构化描述常常只有摘要。页面存在正文时不替换、不重复追加。
        description = _first_text(primary.get("articleBody"), primary.get("description"))
        if description and not any(block.kind != "heading" for block in blocks):
            _, fallback = extract_content(BeautifulSoup(description, "lxml"))
            if blocks and fallback[: len(blocks)] == blocks:
                fallback = fallback[len(blocks) :]
            if fallback:
                blocks += fallback
                method = "json_ld"
        heading = next((b.text for b in blocks if b.kind == "heading" and b.level == 1), None)
        if not heading and (outside_heading := soup.find("h1")):
            heading = outside_heading.get_text()
        title = _first_text(
            primary.get("title"),
            primary.get("headline"),
            primary.get("name"),
            heading,
            document_title,
        )
        if not blocks:
            warnings.append("no_content")
            if page_type == "generic":
                page_type = "unknown"

        result = ParsedPage(
            source_url=source,
            title=" ".join(title.split()) if title else None,
            page_type=page_type,
            method=method,
            blocks=blocks,
            json_ld=records,
            warnings=tuple(warnings),
        )
        stats.update(内容块数=len(blocks), 结构化对象数=len(records), 提示数=len(warnings))
        if warnings:
            _logger.warning("HTML 解析存在缺失或无效内容 | 提示数=%d", len(warnings))
        return result
