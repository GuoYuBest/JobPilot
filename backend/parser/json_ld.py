"""仅解析页面内嵌的 JSON-LD，不解析远程上下文或链接。"""

import json
import math
from collections.abc import Iterator

from bs4 import BeautifulSoup
from pydantic import JsonValue, TypeAdapter

from .parsed_page import PageType, ParseWarning

type _Node = dict[str, JsonValue]
_OBJECT = TypeAdapter(dict[str, JsonValue])
_ARTICLES = {"Article", "NewsArticle", "BlogPosting", "TechArticle"}


def _finite_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON 数值必须有限")
    return number


def read_json_ld(soup: BeautifulSoup, warnings: list[ParseWarning]) -> tuple[_Node, ...]:
    """按源顺序保留每个对象。单个脚本损坏不影响其他脚本和可见正文。"""
    records: list[_Node] = []
    for script in soup.find_all("script"):
        mime = str(script.get("type", "")).partition(";")[0].strip().lower()
        if mime != "application/ld+json" or script.find_parent(["template", "noscript"]):
            continue
        try:
            data = json.loads(
                str(script.string or "").lstrip("\ufeff"),
                parse_float=_finite_number,
                parse_constant=_finite_number,
            )
        except (ValueError, RecursionError):
            warnings.append("invalid_json_ld")
            continue
        for item in data if isinstance(data, list) else [data]:
            try:
                record = _OBJECT.validate_python(item)
                # json.loads 允许未配对的代理码，不能让损坏的字段阻断整页导出。
                _OBJECT.dump_json(record)
                records.append(record)
            except ValueError:
                warnings.append("invalid_json_ld")
    return tuple(records)


def _nodes(value: JsonValue) -> Iterator[_Node]:
    if isinstance(value, list):
        for item in value:
            yield from _nodes(item)
    elif isinstance(value, dict):
        yield value
        for key in ("@graph", "mainEntity"):
            if key in value:
                yield from _nodes(value[key])


def _schema_types(node: _Node) -> set[str]:
    value = node.get("@type")
    return {
        name.removeprefix("https://schema.org/").removeprefix("http://schema.org/")
        for name in (value if isinstance(value, list) else [value])
        if isinstance(name, str)
    }


def select_primary(records: tuple[_Node, ...]) -> tuple[PageType, _Node]:
    """仅唯一的候选对象可提供标题和正文，多个岗位不能合并为一份说明。"""
    jobs: list[_Node] = []
    articles: list[_Node] = []
    pages: list[_Node] = []
    for record in records:
        for node in _nodes(record):
            types = _schema_types(node)
            if "JobPosting" in types:
                jobs.append(node)
            elif types & _ARTICLES:
                articles.append(node)
            elif "WebPage" in types:
                pages.append(node)
    if jobs:
        return ("job_posting", jobs[0]) if len(jobs) == 1 else ("job_list", {})
    if articles:
        return "article", articles[0] if len(articles) == 1 else {}
    return "generic", pages[0] if len(pages) == 1 else {}
