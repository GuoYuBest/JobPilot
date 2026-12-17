"""工作台只选择独立架构与通用测试章节，历史资料在进入检索前隔离。"""

import re

from langchain_text_splitters import ExperimentalMarkdownSyntaxTextSplitter

_TEST_SECTIONS = {
    "tests/README.md": {
        "测试临时目录",
        "开发角色、路由与上下文预算",
        "开发日志与工具监测",
        "通用检查命令",
        "监测接口与前端",
        "开发上下文压缩、追溯与原任务人工决策",
        "通用测试边界",
    },
    "tests/acceptance.md": {
        "自建 SWE 评测",
        "工作台质量评测",
        "开发上下文离线验收",
        "原任务人工决策",
    },
}
_DOMAIN = re.compile(r"求职|岗位|职位|简历|投递|问候|招聘")

# 旧快照的原文不能修改。仅迁移已知表述，未知的专用规则不能直接丢弃。
_LEGACY_RULES = {
    "开发前先读[系统架构](ARCHITECTURE.md)": "开发前先读[工作台架构](core/ARCHITECTURE.md)",
    "求职业务中的模型只能提供建议或草稿。": ("对外提交或发送消息时，模型只能提供建议或草稿。"),
    "只有投递模块可以发起投递或发送问候。": "仅指定执行模块可对外提交或发送消息。",
    "招聘平台凭据": "外部平台凭据",
    "职位描述、简历": "外部文本、个人资料",
    "完整个人简历": "完整个人资料",
    "请求正文、简历": "请求正文、个人资料",
    "禁止真实投递或发送消息": "禁止真实对外提交或发送消息",
    "业务页面": "其他页面",
    "业务规则": "处理规则",
    "业务模块": "调用模块",
    "业务日志": "应用日志",
    "job-list/": "task-list/",
    "job-card.css": "task-card.css",
    "jobs/": "tasks/",
    "applications/": "events/",
    "job_matcher.py": "task_matcher.py",
    "job-api": "task-api",
    "JobList.": "TaskList.",
    "01-job-collection.md": "01-task-list.md",
}


def scope_document(source: str, text: str) -> str:
    """先限制来源，再交给通用检索器。检索回退也只能返回已隔离的章节。"""
    if source == "AGENTS.md" and _DOMAIN.search(text):
        for old, new in _LEGACY_RULES.items():
            text = text.replace(old, new)
    if source in _TEST_SECTIONS:
        chunks = ExperimentalMarkdownSyntaxTextSplitter(strip_headers=False).split_text(text)
        text = "".join(
            chunk.page_content
            for chunk in chunks
            if chunk.metadata.get("Header 2", "").strip() in _TEST_SECTIONS[source]
        )
        text = (
            text.replace(
                "测试使用虚构岗位、测试简历、可控的模型响应和模拟渠道。"
                "验证投递流程时检查模拟渠道实际收到的请求及次数，禁止联系真实招聘方。",
                "测试使用虚构数据、可控的模型响应和模拟渠道。核对模拟请求及次数，禁止真实外发。",
            )
            .replace("业务日志隔离", "应用日志隔离")
            .replace("额外业务请求", "额外请求")
        )
    if _DOMAIN.search(text):
        raise ValueError("工作台资料中存在未隔离的专用内容")
    return text
