"""用同一受信源码快照构造长搜索题。只向选择器提供题面与坐标卡。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from workbench.retrieval.query import COMPLETE_LIST, can_discover
from workbench.tools.search_selection import SearchSelection, parse_search
from workbench.tools.source_tools import (
    _collect_matches,
    _compact_matches,
    _range_text,
    _search_source,
    _Source,
    format_sections,
)
from workbench.tools.tool_scope import redact_source


class SearchCase(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    id: str = Field(pattern=r"^C[0-9]{2}$")
    task: str = Field(min_length=1, max_length=4096)
    tool: Literal["search_code", "inspect_code"]
    query: str = Field(min_length=1, max_length=512, pattern=r"^[^\r\n\x00]+$")
    context_lines: int = Field(ge=0, le=5)
    paths: list[str] = Field(min_length=2, max_length=8)
    expected: list[str] = Field(min_length=1, max_length=3)
    anchors: list[str] = Field(min_length=1, max_length=3)

    def selection(self, sources: dict[str, str]) -> SearchSelection:
        """按排序后的候选路径生成回执，再用独立标注核验参考选择。"""
        if (
            not can_discover(self.task)
            or COMPLETE_LIST.search(self.task)
            or redact_source(self.task) != self.task
            or not self.query.strip()
            or self.paths != sorted(set(self.paths))
            or not set(self.paths) <= sources.keys()
            or not set(self.expected) < set(self.paths)
            or len(set(self.expected)) != len(self.expected)
            or len(self.expected) != len(self.anchors)
        ):
            raise ValueError(f"{self.id} 题面、候选或标注不符合长搜索要求")
        files = {p: _Source(p, sources[p].replace("\r\n", "\n")) for p in self.paths}
        blocks = {
            path: _compact_matches(
                _collect_matches(_search_source(source, [self.query], False, self.context_lines))
            )
            for path, source in files.items()
        }
        text = "\n".join(blocks.values())
        tail = ""
        if self.tool == "inspect_code":
            # 独立点名段取清单首文件的前三行，构造时不使用答案。
            section = _range_text(files[self.paths[0]], 1, 3)
            text = format_sections([text, section], has_search=True)
            tail = "\n[2 ok]\n" + section
        selection = parse_search(self.tool, text)
        if selection is None or selection.paths != tuple(self.paths):
            raise ValueError(f"{self.id} 当前搜索不再满足筛选条件")
        for path, anchor in zip(self.expected, self.anchors, strict=True):
            if not anchor.strip() or not any(
                self.query in line and anchor in line for line in files[path].lines
            ):
                raise ValueError(f"{self.id} 必须保留的命中行已失效")
        rendered = selection.render(tuple(self.paths.index(p) + 1 for p in self.expected))
        if not rendered or not rendered[0].endswith(tail):
            raise ValueError(f"{self.id} 参考选项无法精简或点名段丢失")
        search = rendered[0].removesuffix(tail)
        for path, card in zip(self.paths, selection.cards, strict=True):
            if (blocks[path] if path in self.expected else card) not in search:
                raise ValueError(f"{self.id} 正文或省略坐标丢失")
        return selection
