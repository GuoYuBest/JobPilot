"""将已取得的 HTML 解析成可追溯的页面内容。"""

from .html_parser import parse_html
from .parsed_page import ContentBlock, ParsedPage

__all__ = ["ContentBlock", "ParsedPage", "parse_html"]
