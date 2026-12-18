"""在已核准的项目资料内检索完整 Markdown 章节，不打开链接或其他文件。"""

import posixpath
import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from typing import override

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever
from langchain_text_splitters import ExperimentalMarkdownSyntaxTextSplitter
from pydantic import Field

from .project_ranking import is_workbench_only, select_sections

_SHARED = re.compile(
    r"通用|全局|公共|共用|共同|跨模块|必读|总则|前置|依赖|规则|约束|规范|权限|安全|边界|"
    r"设计选择|模块职责|运行与恢复|general|shared|global|security|constraints",
    re.IGNORECASE,
)
_CASE = re.compile(r"(?<![a-z0-9])([a-z]\d{2,})(?![a-z0-9])", re.IGNORECASE)
_CASE_ROW = re.compile(r"^[ \t]*[|*-]?[ \t]*([a-z]\d{2,})(?=[ \t|:：])", re.MULTILINE)
_ANCHOR = re.compile(r"\]\(([^)#\r\n]*)#([^)\r\n]+)\)")
_ANCHOR_LINK = re.compile(r"\[[^\[\]\r\n]*" + _ANCHOR.pattern)
# 顿号和“和、或”仍属于同一组对象。换行隔开原话、标题和各自的验收条件。
_CLAUSE = re.compile(
    r"[，,。；;！？!?\r\n]|(?<!排除)[:：]|但(?:是)?|而是|"
    r"(?:并且?|同时|再|且|后)(?=保留|验证|检查|核对)|(?=确保|确认)"
)
_KEEP = re.compile(r"(?:不(?:允许|应|得|能|可|要|会)?|禁止|请勿)(?:自动)?被?(?:排除|剔除|过滤)")
_NEGATION = r"(?:不(?:应|得|能|会|要|必|再|需(?:要)?|允许)?|无需|禁止)"
_ACTION = r"(?:加载|召回|包含|出现|进入|(?P<placement>纳入|加入)|引入|使用|增加|新增)"
_DESTINATION = re.compile(r"(?:输入|结果|上下文)中?$")
_EXCLUSION = re.compile(
    r"被(?:排除|剔除|过滤)|排除|剔除|过滤掉|"
    rf"{_NEGATION}(?:(?P<fronted>[将把])|被?{_ACTION})"
)
_GENERIC = {"测试", "验收", "开发", "验证", "模块", "功能", "任务", "项目", "说明", "相关"}
_CONTEXT = {"压缩", "摘要", "会话", "追溯", "预算", "context", "token", "tokens"}


def _extract_terms(text: str, *, expand_context: bool = True) -> set[str]:
    """中文标题按相邻两字匹配，英文模块和标识符按词匹配。"""
    text = text.casefold()
    terms = set(re.findall(r"[a-z][a-z0-9]+", text))
    for word in re.findall(r"[\u3400-\u9fff]+", text):
        terms.update(word[i : i + 2] for i in range(len(word) - 1))
    if expand_context and ("上下文" in text or terms & _CONTEXT):
        terms.add("context")
        # 仅有“检索”不足以把开发上下文归到岗位向量检索。
        terms.discard("检索")
    return terms - _GENERIC


def _extract_query_terms(query: str) -> tuple[set[str], set[str]]:
    """分开正向主题和明确排除的对象，不对不同分句的同名词做全局相减。"""
    # 保留链接在句中的位置，避免把“验证甲排除[乙](#乙)”误读成“甲被排除”。
    # 链接文字和目标不参与分词，显式编号和锚点仍由原始查询解析。
    query = _ANCHOR_LINK.sub("[]", query)
    if not _EXCLUSION.search(query):
        return _extract_terms(query), set()
    positive: list[str] = []
    negative: list[str] = []
    for clause in _CLAUSE.split(query):
        # “不得排除投递”和“投递不应被排除”都要求保留投递。
        clause = _KEEP.sub(" ", clause)
        match = _EXCLUSION.search(clause)
        if not match:
            positive.append(clause)
            continue
        before, after = clause[: match.start()], clause[match.end() :].strip()
        if match["fronted"]:
            # “不能将乙纳入结果”只排除乙。没有匹配动作时不能推断排除。
            action = re.search(_ACTION, after)
            if action is None:
                positive.append(clause)
                continue
            positive.append(before)
            negative.append(after[: action.start()])
        elif (
            "被" in match[0]
            or not after
            or match[0].endswith("进入")
            or after.startswith(("在", "到", "至", "于"))
            or (before.strip() and match["placement"] and _DESTINATION.search(after))
        ):
            # “乙不应出现在结果中”和“乙不应纳入最终上下文”的去向不参与匹配。
            *focus, subject = re.split(r"时|[将把](?=.)", before)
            positive.extend(focus)
            negative.append(subject)
        else:
            # “不应出现乙”排除动词后的乙。“验证甲排除乙”仍保留甲。
            positive.append(before)
            negative.append(after)
    terms = _extract_terms("\n".join(positive))
    # 引导语也会生成词，按每份文档实际命中的标题决定是否仅排除点名章节。
    subjects = re.sub(r"等(?:无关|不相关).*", "", "\n".join(negative))
    return terms, _extract_terms(subjects, expand_context=False)


@dataclass(frozen=True, slots=True, eq=False)
class MarkdownSection:
    titles: tuple[str, ...]
    text: str


def split_sections(text: str, *, keep_first_level: bool = False) -> list[MarkdownSection]:
    """文档标题和前言单独保留。以其下首层章节为单位，连同子标题、表格和代码选取。"""
    chunks = ExperimentalMarkdownSyntaxTextSplitter(strip_headers=False).split_text(text)
    if "".join(chunk.page_content for chunk in chunks) != text or any(
        "Code" in chunk.metadata
        and (
            chunk.page_content[3:4] == chunk.page_content[0]
            or chunk.page_content.splitlines()[-1].rstrip() != chunk.page_content[:3]
        )
        for chunk in chunks
    ):
        # 分隔线、嵌套或未闭合的围栏可能丢失或过早分段，无法无损分组时保留全文。
        return [MarkdownSection((), text)]
    paths = [
        tuple(value.strip() for key, value in chunk.metadata.items() if key != "Code")
        for chunk in chunks
    ]
    # 跳过唯一的文档标题或共同父标题，在第一个有并列章节的层级选取。
    depth = 0
    while not keep_first_level and len({path[depth] for path in paths if len(path) > depth}) == 1:
        depth += 1
    sections = []
    for _, indexes in groupby(range(len(chunks)), key=lambda i: paths[i][depth : depth + 1]):
        group = list(indexes)
        titles = tuple(dict.fromkeys(title for i in group for title in paths[i][depth:]))
        sections.append(MarkdownSection(titles, "".join(chunks[i].page_content for i in group)))
    return sections


class ProjectSectionRetriever(BaseRetriever):
    """仅持有本次已核验的文档快照。工作台默认测试资料只附相关章节与共用约束。"""

    documents: list[Document] = Field(repr=False)

    @override
    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> list[Document]:
        # 排除项只影响匹配词，不改写需求、必保材料或任何授权。
        terms, exclusions = _extract_query_terms(query)
        # 范围筛选已移除混合测试文档的标题，剩余单章也应能按编号、锚点命中。
        chapters = [
            split_sections(
                doc.page_content, keep_first_level=doc.metadata.get("is_test_reference", False)
            )
            for doc in self.documents
        ]
        selected: set[MarkdownSection] = set()
        excluded: set[MarkdownSection] = set()
        shared: set[MarkdownSection] = set()
        targets: dict[str, set[MarkdownSection]] = defaultdict(set)
        sources: dict[MarkdownSection, str] = {}
        for doc, sections in zip(self.documents, chapters, strict=True):
            for section in sections:
                if not section.titles:
                    continue
                sources[section] = doc.metadata["source"].casefold()
                if any(_SHARED.search(title) for title in section.titles) or (
                    doc.metadata.get("is_test_reference") and "测试临时目录" in section.titles
                ):
                    shared.add(section)
                for title in section.titles:
                    targets[title.casefold().replace(" ", "-")].add(section)
                    for identifier in _CASE.findall(title.casefold()):
                        targets[identifier].add(section)
                body = section.text.casefold()
                # 反查编号只指向用例定义，不能沿引用它的汇总表再引入所有其他业务。
                for identifier in _CASE_ROW.findall(body):
                    targets[identifier].add(section)
                headings = _extract_terms("\n".join(section.titles))
                if section not in shared and terms & headings:
                    selected.add(section)
                elif section not in shared and exclusions & headings:
                    excluded.add(section)

        candidates = [
            section
            for group in chapters
            for section in group
            if section.titles and section not in excluded and section not in shared
        ]
        ranked = select_sections(terms, [section.text for section in candidates])
        if ranked:
            selected = {candidates[i] for i in ranked} | {
                section
                for section in selected
                if any(title.casefold() in query.casefold() for title in section.titles)
            }
            shared.update(section for section in candidates if "测试临时目录" in section.titles)

        # 显式编号与跨章引用走同一个定义索引，正文提及编号不构成反向依赖。
        query = query.casefold()
        for key in (*_CASE.findall(query), *(title for _, title in _ANCHOR.findall(query))):
            selected.update(targets.get(key, ()))
        if (
            not selected
            and not excluded
            and not any(doc.metadata.get("is_test_reference") for doc in self.documents)
        ):
            return self.documents

        # 只在本次候选集内展开编号和标题锚点。循环引用只处理一次。
        pending = list(selected | shared)
        while pending:
            current = pending.pop()
            body = current.text.casefold()
            related = set[MarkdownSection]()
            for key in _CASE.findall(body):
                related.update(targets.get(key, ()))
            # 只匹配已加载来源。文档里的相对链接不能召回其他文件的同名章节。
            source = sources[current]
            for path, title in _ANCHOR.findall(body):
                target = (
                    posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
                    if path
                    else source
                )
                related.update(item for item in targets.get(title, ()) if sources[item] == target)
            for item in related - selected - shared:
                selected.add(item)
                pending.append(item)

        results = []
        for doc, sections in zip(self.documents, chapters, strict=True):
            if (
                doc.metadata.get("is_test_reference")
                or not selected.isdisjoint(sections)
                or (ranked and is_workbench_only() and not shared.isdisjoint(sections))
            ):
                kept = [
                    section
                    for section in sections
                    if not section.titles or section in selected or section in shared
                ]
                if not kept:
                    continue
            elif not excluded.isdisjoint(sections):
                kept = [section for section in sections if section not in excluded]
            else:
                results.append(doc)
                continue
            results.append(
                Document(
                    page_content="".join(section.text for section in kept),
                    metadata={
                        **doc.metadata,
                        "sections": tuple(title for section in kept for title in section.titles),
                    },
                )
            )
        return results
