"""从已解析的 HTML 树中选取可见内容，保留行内文本和块级边界。"""

import re
from collections.abc import Iterator
from itertools import chain

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString, PageElement

from .parsed_page import BodySource, ContentBlock

_AREAS: tuple[tuple[BodySource, str], ...] = (
    ("main", "main, [role=main i]"),
    ("article", "article"),
    ("body", "body"),
)
_SKIP = {
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "canvas",
    "iframe",
    "nav",
    "footer",
    "aside",
    "label",
    "button",
    "select",
    "textarea",
    "dialog",
}
_NOISE = {
    "ad",
    "ads",
    "advert",
    "advertisement",
    "advertising",
    "ad-banner",
    "sidebar",
    "nav",
    "navbar",
    "navigation",
    "breadcrumb",
    "breadcrumbs",
    "site-header",
    "site-footer",
    "cookie-banner",
    "cookie-consent",
    "pagination",
    "social-share",
}
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important\s*)?(?:;|$)",
    re.I,
)
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_CONTAINERS = {
    "address",
    "article",
    "blockquote",
    "caption",
    "dd",
    "div",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "form",
    "header",
    "hr",
    "li",
    "main",
    "p",
    "section",
    "table",
    "tr",
}


def _is_noise(tag: Tag) -> bool:
    if tag.name in _SKIP or tag.has_attr("hidden"):
        return True
    if str(tag.get("aria-hidden", "")).lower() == "true":
        return True
    if str(tag.get("role", "")).lower() in {"navigation", "contentinfo", "complementary"}:
        return True
    if tag.name == "header" and not tag.find_parent(["article", "main"]) and not tag.find("h1"):
        return True
    names = [*tag.get_attribute_list("id"), *tag.get_attribute_list("class")]
    return any(name.lower() in _NOISE for name in names) or bool(
        _HIDDEN_STYLE.search(str(tag.get("style", "")))
    )


def _parts(tag: Tag) -> Iterator[str | Tag | None]:
    """用栈展开任意层容器。None 为段落边界，行内强调不打断文字。"""
    pending: list[PageElement | None] = list(reversed(tag.contents))
    while pending:
        child = pending.pop()
        if child is None:
            yield None
        elif type(child) is NavigableString:
            # 源码中的换行按 HTML 空白折叠，只有 br 显式换行。
            yield re.sub(r"\s+", " ", child)
        elif isinstance(child, Tag):
            if child.name in _HEADINGS or child.name in {"pre", "ol", "ul"}:
                yield child
            elif child.name == "br":
                yield "\n"
            else:
                if child.name in _CONTAINERS:
                    yield None
                    pending.append(None)
                elif child.name in {"th", "td"}:
                    yield " "
                pending.extend(reversed(child.contents))


def _list_blocks(tag: Tag, depth: int) -> Iterator[ContentBlock]:
    start = str(tag.get("start", ""))
    ordinal = int(start) if re.fullmatch(r"-?[0-9]{1,9}", start) else 1
    for item in tag.find_all("li", recursive=False):
        value = str(item.get("value", ""))
        if re.fullmatch(r"-?[0-9]{1,9}", value):
            ordinal = int(value)
        for index, block in enumerate(_blocks(item, depth)):
            if index == 0 and block.kind in {"paragraph", "heading"}:
                yield ContentBlock(
                    kind="list_item",
                    text=block.text,
                    level=depth,
                    number=ordinal if tag.name == "ol" else None,
                )
            else:
                yield block
        ordinal += 1


def _blocks(tag: Tag, depth: int = 0) -> Iterator[ContentBlock]:
    parts: list[str] = []
    for child in chain(_parts(tag), [None]):
        if isinstance(child, str):
            parts.append(child)
            continue
        if parts:
            raw = "".join(parts)
            parts.clear()
            text = "\n".join(" ".join(line.split()) for line in raw.splitlines() if line.strip())
            if text and tag.name in _HEADINGS:
                yield ContentBlock(kind="heading", text=text, level=int(tag.name[1]))
            elif text:
                yield ContentBlock(kind="paragraph", text=text)
        if child is None:
            continue
        if child.name in {"ul", "ol"}:
            yield from _list_blocks(child, depth + 1)
        elif child.name == "pre":
            code = child.get_text().strip("\r\n")
            if code.strip():
                yield ContentBlock(kind="code", text=code)
        else:
            yield from _blocks(child, depth)


def extract_content(soup: BeautifulSoup) -> tuple[BodySource, tuple[ContentBlock, ...]]:
    """先清除噪声，再选择非空主区域。兄弟文章按原顺序保留。"""
    for tag in soup.find_all(True):
        if not tag.decomposed and _is_noise(tag):
            tag.decompose()

    for method, selector in _AREAS:
        roots = soup.select(selector)
        selected = {id(root) for root in roots}
        try:
            blocks = tuple(
                block
                for root in roots
                if not any(id(parent) in selected for parent in root.parents)
                for block in _blocks(root)
            )
        except RecursionError:
            raise ValueError("HTML 标题或列表嵌套过深") from None
        if blocks:
            return method, blocks
    return "empty", ()
