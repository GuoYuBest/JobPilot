"""保留页面原有顺序，纯文本和 Markdown 均由同一组内容块生成。"""

import re
from html import escape
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, computed_field, model_validator

from backend.config.settings import SourceUrl

type PageType = Literal["job_posting", "job_list", "article", "generic", "unknown"]
type BodySource = Literal["main", "article", "body", "json_ld", "empty"]
type ParseWarning = Literal["invalid_json_ld", "no_content"]

_MODEL_CONFIG = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


class ContentBlock(BaseModel):
    """level 表示标题级别或列表深度，number 仅用于有序列表。"""

    model_config = _MODEL_CONFIG

    kind: Literal["heading", "paragraph", "list_item", "code"]
    text: str = Field(min_length=1)
    level: int = Field(default=0, ge=0)
    number: int | None = None

    @model_validator(mode="after")
    def _check_structure(self) -> Self:
        if not self.text.strip():
            raise ValueError("内容块不能为空")
        if self.kind == "heading" and not 1 <= self.level <= 6:
            raise ValueError("标题级别必须为 1 至 6")
        if self.kind == "list_item" and not self.level:
            raise ValueError("列表层级从 1 开始")
        if self.kind in {"paragraph", "code"} and self.level:
            raise ValueError("普通段落和代码块无层级")
        if self.kind != "list_item" and self.number is not None:
            raise ValueError("只有列表项可以带序号")
        return self


def _render_block(block: ContentBlock) -> str:
    if block.kind == "code":
        longest = max((len(run) for run in re.findall("`+", block.text)), default=0)
        fence = "`" * max(3, longest + 1)
        return f"{fence}\n{block.text}\n{fence}"

    # 只输出文字，不把原网页中的标签、图片或链接语法变成可执行内容。
    text = re.sub(r"([\\`*_\[\]#~|])", r"\\\1", escape(block.text, quote=False))
    text = re.sub(r"(?m)^(\d{1,9})?([.+-])(?=\s|$)", r"\1\\\2", text)
    if block.kind == "heading":
        return "#" * block.level + " " + text.replace("\n", " ")
    if block.kind == "list_item":
        prefix = "    " * (block.level - 1)
        marker = "-" if block.number is None else f"{block.number}."
        return prefix + marker + " " + text.replace("\n", "  \n" + prefix + " " * (len(marker) + 1))
    return text.replace("\n", "  \n")


class ParsedPage(BaseModel):
    """原始 JSON-LD 只作来源证据，不能直接当成已核实的业务字段。"""

    model_config = _MODEL_CONFIG

    source_url: SourceUrl | None
    title: str | None = Field(min_length=1)
    page_type: PageType
    method: BodySource
    blocks: tuple[ContentBlock, ...]
    json_ld: tuple[dict[str, JsonValue], ...]
    warnings: tuple[ParseWarning, ...]

    @computed_field  # type: ignore[prop-decorator]  # mypy 尚不支持 property 叠加装饰器
    @property
    def text(self) -> str:
        return "\n".join(block.text for block in self.blocks)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def markdown(self) -> str:
        lines: list[str] = []
        was_list_item = False
        for block in self.blocks:
            is_item = block.kind == "list_item"
            if lines and not (was_list_item and is_item):
                lines.append("")
            lines.append(_render_block(block))
            was_list_item = is_item
        return "\n".join(lines)
