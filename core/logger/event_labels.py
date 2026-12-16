"""从请求和 CLI 条目生成固定标签。日志与监测接口共用同一份词表。"""

import re
import shlex
from pathlib import PureWindowsPath

# 只概括诉求，不能用于判断授权、角色或执行结果。
_ACTIONS = {
    "讨论": ("讨论", "分析", "如何", "怎么", "为什么", "是否", "能否", "风险", "只读"),
    "说明": ("解释", "说明一下"),
    "起草": ("草稿", "草案", "示例"),
    "继续处理": ("继续", "接着"),
    "排查": ("排查", "定位", "调试"),
    "检查": ("检查", "核对", "审查", "评审", "查看", "查一下", "review"),
    "修复": ("修复", "修正", "解决", "修好"),
    "优化": ("优化", "改进", "改善", "不够直观"),
    "展示": ("展示", "显示"),
    "补充": ("补充", "补上", "增加", "添加", "新增"),
    "实现": ("实现", "开发", "接入"),
    "调整": ("改", "调整", "更新", "重构"),
    "验证": ("验证", "核验", "测试", "pytest"),
}
_LEGACY_TOPICS = {
    "日志监测": ("日志", "监测", "监控", "monitor", "logger"),
    "需求摘要": ("需求摘要", "请求摘要", "需求概述", "脱敏摘要"),
    "隐私脱敏": ("脱敏", "隐私", "敏感信息"),
    "意图识别": ("意图", "分派", "路由", "intent"),
    "工具调用": ("工具", "命令执行", "mcp"),
    "角色管理": ("角色", "agent"),
    "岗位收集": ("岗位", "职位", "采集"),
    "简历管理": ("简历", "附件"),
    "问候词": ("问候", "招呼"),
    "投递流程": ("投递", "申请记录"),
    "向量检索": ("向量", "qdrant"),
    "模型集成": ("模型", "langchain", "codex"),
    "配置管理": ("配置", "settings"),
    "权限控制": ("权限", "授权", "沙箱"),
    "分页查询": ("分页", "翻页", "游标"),
    "数据校验": ("校验", "字段约束"),
    "数据存储": ("数据库", "存储", "持久化"),
    "后端服务": ("后端", "backend"),
    "接口设计": ("接口", "api"),
    "界面展示": ("前端", "页面", "组件", "界面", "frontend"),
    "代码审查": ("审查", "评审", "review"),
    "测试用例": ("测试", "pytest"),
    "项目文档": ("文档", "说明书", "readme"),
}
_TOPICS = {
    "执行监测": ("执行监测", "执行监控", "执行超时", "开发超时", "进程", "事件通道"),
    "静默告警": ("静默", "只告警", "无新事件", "没有新事件"),
    **_LEGACY_TOPICS,
}
_MAX_TOPICS = 3
_PHRASES = {
    ("执行监测", "静默告警"): "执行监测和静默告警",
    ("需求摘要", "隐私脱敏"): "脱敏后的需求摘要",
    ("日志监测", "脱敏后的需求摘要"): "日志中的脱敏需求摘要",
    ("日志监测", "意图识别", "工具调用"): "意图识别和工具调用日志",
    ("日志监测", "工具调用"): "工具调用日志",
    ("日志监测", "意图识别"): "意图识别日志",
    ("日志监测", "界面展示"): "日志界面",
    ("分页查询", "接口设计"): "分页接口",
}
_REFERENCE = "上文方案"
_SUBJECTS = {*_TOPICS, *_PHRASES.values(), _REFERENCE, "当前方案"}
_FOLLOW_UP = re.compile(r"上面|上述|上文|刚才|之前的|按这个|这个方案|继续|接着|已有改动|直接改")
_NEGATION = re.compile(
    r"禁止|无需|请勿|(?<!能)不能|(?<!可)不可|不(?:要|用|必|需|再|得|允许|想|会|应|准)|"
    r"(?:不|别)(?:改|修改|动|修复|调整|继续|讨论|分析|检查|优化|实现|保存|保留|"
    r"记录|留存|存(?!在)|写|运行|执行|展示|显示|测试)"
)
_RAW_TEXT = re.compile(r"(?:存|保留|记录|写入).{0,8}(?:原文|原话|原始请求|请求正文)")
_FROM_HISTORY = "（承接上文）"
_NO_RETENTION = "，不留存原文"
_NO_CHANGES = "，暂不修改"
_UNKNOWN = "未识别主题"


def _select_topics(text: str) -> list[str]:
    # “由 Agent 继续”中的 Agent 是执行者，不是要修改的对象。
    text = re.sub(r"由\s*agent", "", text)
    topics = [topic for topic, words in _TOPICS.items() if any(word in text for word in words)]
    if "执行监测" in topics and "日志监测" in topics and "日志" not in text:
        topics.remove("日志监测")
    for parts, phrase in _PHRASES.items():
        if all(part in topics for part in parts):
            topics[topics.index(parts[0])] = phrase
            for part in parts[1:]:
                topics.remove(part)
    return topics[:_MAX_TOPICS]


def _select_action(text: str) -> str | None:
    if text.startswith("直接改为"):
        return "调整"
    return next(
        (name for name, words in _ACTIONS.items() if any(word in text for word in words)), None
    )


def _split_request(text: str) -> tuple[str, str]:
    positive: list[str] = []
    negative: list[str] = []
    for part in re.split(r"[，,。；;！!\n]|而是|但(?:是)?", text.casefold()):
        match = _NEGATION.search(part)
        if not match:
            positive.append(part)
        elif _select_action(part[: match.start()]):
            positive.append(part[: match.start()])
            negative.append(part[match.start() :])
        else:
            negative.append(part)
    return " ".join(positive).strip(), " ".join(negative).strip()


def summarize_request(text: str, *, previous_request: str = "") -> str:
    """分类前只用固定词表组句。指代上文时最多借用上一条用户消息的主题。"""
    positive, negative = _split_request(text)
    focus = positive or negative
    action = _select_action(focus)
    topics = _select_topics(focus)
    context = ""
    if not topics and _FOLLOW_UP.search(focus):
        previous_topics = _select_topics(_split_request(previous_request)[0])
        topics = previous_topics or [_REFERENCE]
        context = _FROM_HISTORY if previous_topics else ""
    has_privacy_limit = _RAW_TEXT.search(negative) is not None
    if not topics:
        if has_privacy_limit:
            return "不留存原文"
        if not action:
            return _UNKNOWN
        topics = ["当前方案"]
    prefix = "暂不" if not positive else ""
    limit = _NO_RETENTION if has_privacy_limit else ""
    if not limit and positive and action in ("讨论", "起草", "检查", "说明") and "改" in negative:
        limit = _NO_CHANGES
    verb = prefix + (action or "关注")
    subject = "、".join(topics)
    summary = f"{verb}{subject}{context}{limit}"
    # 简短请求可能恰好等于固定短语，避免整句原样出现在日志中。
    if summary == text.strip():
        return f"{verb}「{subject}」{context}{limit}"
    return summary


def is_legacy_request_summary(value: str) -> bool:
    """仅读取过渡版日志时接受原词表和精确分隔符。"""
    topics = value.split(" · ", _MAX_TOPICS)
    return (
        len(topics) <= _MAX_TOPICS
        and len(set(topics)) == len(topics)
        and all(topic in _LEGACY_TOPICS for topic in topics)
    )


def is_request_summary(value: str) -> bool:
    """逐段核对固定措辞、主题和数量，不接受任意前后缀。"""
    if value in (_UNKNOWN, "不留存原文"):
        return True
    body = value.removeprefix("暂不")
    for limit in (_NO_RETENTION, _NO_CHANGES):
        if body.endswith(limit):
            body = body.removesuffix(limit)
            break
    body = body.removesuffix(_FROM_HISTORY)
    for action in (*_ACTIONS, "关注"):
        if body.startswith(action):
            subject = body.removeprefix(action)
            if subject.startswith("「") and subject.endswith("」"):
                subject = subject[1:-1]
            topics = subject.split("、", _MAX_TOPICS)
            return (
                len(topics) <= _MAX_TOPICS
                and len(set(topics)) == len(topics)
                and all(topic in _SUBJECTS for topic in topics)
            )
    return False


_SHELL_OPTIONS = {
    "powershell": ("-command", "-c"),
    "pwsh": ("-command", "-c"),
    "bash": ("-c", "-lc"),
    "sh": ("-c", "-lc"),
    "zsh": ("-c", "-lc"),
    "cmd": ("/c",),
}
_COMMANDS = {
    name.casefold(): name
    for name in (
        *_SHELL_OPTIONS,
        "git",
        "rg",
        "uv",
        "python",
        "python3",
        "pytest",
        "ruff",
        "mypy",
        "node",
        "npm",
        "npx",
        "tsc",
        "Get-Content",
        "Get-ChildItem",
        "Get-Item",
        "Get-Location",
        "Select-String",
        "Test-Path",
        "Set-Content",
        "New-Item",
        "Remove-Item",
        "cat",
        "ls",
        "grep",
    )
}
_NAMED_TOOLS = {
    "exec_command",
    "write_stdin",
    "apply_patch",
    "view_image",
    "shell_command",
    "shell",
    "read_file",
    "list_directory",
    "search_files",
    "list_mcp_resources",
    "read_mcp_resource",
    "list_mcp_resource_templates",
    "web_search",
    "browser_snapshot",
    "browser_navigate",
    "browser_click",
    "browser_take_screenshot",
}
_TOOL_NAMES = {
    "command_execution": set(_COMMANDS.values()),
    "file_change": {"apply_patch"},
    "web_search": {"web_search"},
    "collab_tool_call": {"spawn_agent", "send_input", "wait", "close_agent", "resume_agent"},
    "mcp_tool_call": _NAMED_TOOLS,
    "dynamic_tool_call": _NAMED_TOOLS,
    "tool_call": _NAMED_TOOLS,
}
TOOL_TYPES = frozenset(_TOOL_NAMES)


def is_tool_name(tool: object, value: str) -> bool:
    return isinstance(tool, str) and value in _TOOL_NAMES.get(tool, set())


def _program_name(token: str) -> str | None:
    if "=" in token or "://" in token or token.endswith(("/", "\\")):
        return None
    name = PureWindowsPath(token).name.casefold().removesuffix(".exe")
    return _COMMANDS.get(name)


def _extract_program(command: str) -> str | None:
    """只认命令开头的程序及常见 shell 包装的首个程序，不搜索参数或展开脚本。"""
    if len(command) > 4096 or "\0" in command:
        return None
    lexer = shlex.shlex(command, posix=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        program = _program_name(next(lexer, "").strip("\"'"))
        if program and program in _SHELL_OPTIONS:
            option = next(lexer, "")
            if program in ("powershell", "pwsh", "cmd"):
                option = option.casefold()
                flags = (
                    ("/d", "/s")
                    if program == "cmd"
                    else ("-noprofile", "-nologo", "-noninteractive")
                )
                while option in flags:
                    option = next(lexer, "").casefold()
            if option in _SHELL_OPTIONS[program]:
                body = next(lexer, "").strip("\"'").split(maxsplit=1)
                if body:
                    return _program_name(body[0]) or program
        return program
    except ValueError:
        # CLI 未提供完整的可识别命令时仍保留工具类型和结果。
        return None


def extract_tool_name(tool: str, item: dict[str, object]) -> str | None:
    """不接收服务器名、自由格式的标识符、调用参数或工具输出。"""
    if tool == "command_execution":
        command = item.get("command")
        return _extract_program(command) if isinstance(command, str) else None
    names = [item[key] for key in ("tool", "name", "tool_name") if key in item]
    if not names or not isinstance(names[0], str) or not is_tool_name(tool, names[0]):
        return None
    return names[0] if all(name == names[0] for name in names) else None
