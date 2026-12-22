"""从请求和 CLI 条目生成固定标签。日志与监测接口共用同一份词表。"""

import re

from .command_labels import COMMAND_NAMES, command_actions, is_simple_search, parse_command
from .tool_names import TOOL_SUBTYPES, standard_tool_name

# 只展示可识别的型号。配置允许自定义别名，别名不一定适合写入日志。
_CODEX_MODEL = re.compile(
    r"(?:gpt-\d{1,2}(?:\.\d{1,2})?o?|o[1-9]|codex)"
    r"(?:-(?:codex|mini|nano|max|pro|spark|astra|latest|preview)){0,3}"
    r"(?:-20\d\d-\d\d-\d\d)?",
    re.ASCII,
)
_GEMMA_MODEL = re.compile(
    r"gemma(?:\d{1,2}(?:\.\d{1,2})?)?"
    r"(?::(?:latest|e?\d{1,3}(?:\.\d)?b(?:-it)?(?:-(?:fp16|bf16|q[2-8](?:_[0-9kms]){1,2}))?))?",
    re.ASCII | re.I,
)


def is_model_label(event: str, model: object, model_source: object) -> bool:
    """仅模型请求可携带型号与来源。配置推断仅适用于未显式选型的 Codex。"""
    if type(model) is not str or type(model_source) is not str:
        return False
    if event == "codex.requested":
        return model_source in ("requested", "configured") and bool(_CODEX_MODEL.fullmatch(model))
    return (
        event == "gemma.requested"
        and model_source == "requested"
        and bool(_GEMMA_MODEL.fullmatch(model))
    )


# 只概括诉求，不能用于判断授权、角色或执行结果。
_ACTIONS = {
    "讨论": ("讨论", "分析", "如何", "怎么", "为什么", "是否", "能否", "风险", "只读"),
    "说明": ("解释", "说明一下"),
    "起草": ("草稿", "草案", "示例"),
    "继续处理": ("继续", "接着"),
    "排查": ("排查", "定位", "调试"),
    "检查": ("检查", "核对", "审查", "评审", "查看", "查一下", "review"),
    "修复": ("修复", "修正", "解决", "修好"),
    "移除": ("删除", "移除", "去掉"),
    "保留": ("保留", "沿用", "复用"),
    "优化": ("优化", "改进", "改善", "不够直观"),
    "展示": ("展示", "显示"),
    "补充": ("补充", "补上", "增加", "添加", "新增"),
    "实现": ("实现", "开发", "接入"),
    "调整": ("改", "调整", "更新", "重构"),
    "验证": ("验证", "核验", "测试", "pytest"),
}
_TOPICS = {
    "执行监测": ("执行监测", "执行监控", "执行超时", "开发超时", "进程", "事件通道"),
    "静默告警": ("静默", "只告警", "无新事件", "没有新事件"),
    "开发工作台": ("开发工作台", "独立工作台"),
    "需求增强": ("需求增强", "需求理解", "口语化", "否定条件"),
    "合理性验证": ("合理性", "可行性", "反例", "冲突检查"),
    "需求文档": ("需求文档", "结构化需求"),
    "任务拆分": ("拆分", "分解任务", "子任务"),
    "优先级与依赖": ("优先级", "任务依赖", "前置任务"),
    "执行进度": ("执行进度", "开发进度", "阶段进度", "实时展示", "进度更新"),
    "事件流": ("事件流", "sse 推送"),
    "空结果": ("空结果", "无匹配", "无结果", "空列表"),
    "城市筛选": ("城市筛选", "按城市", "指定城市", "目标城市"),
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
_MAX_TOPICS = 3
_PHRASES = {
    ("需求文档", "项目文档"): "需求文档",
    ("城市筛选", "岗位收集"): "岗位城市筛选",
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
_TOOL_NAMES: dict[str, set[str] | frozenset[str]] = {
    "command_execution": COMMAND_NAMES,
    "file_change": {"apply_patch"},
    "web_search": {"web_search"},
    "collab_tool_call": {"spawn_agent", "send_input", "wait", "close_agent", "resume_agent"},
    "mcp_tool_call": _NAMED_TOOLS,
    "dynamic_tool_call": _NAMED_TOOLS.union(TOOL_SUBTYPES),
    "tool_call": _NAMED_TOOLS,
}
TOOL_TYPES = frozenset(_TOOL_NAMES)


def is_tool_name(tool: object, value: str) -> bool:
    return isinstance(tool, str) and value in _TOOL_NAMES.get(tool, set())


def extract_tool_name(tool: str, item: dict[str, object]) -> str | None:
    """不接收服务器名、自由格式的标识符、调用参数或工具输出。"""
    if tool == "command_execution":
        return parse_command(item.get("command"))[0]
    names = [item[key] for key in ("tool", "name", "tool_name") if key in item]
    if not names or not isinstance(names[0], str) or not is_tool_name(tool, names[0]):
        return None
    if tool == "dynamic_tool_call" and names[0] not in _NAMED_TOOLS:
        return standard_tool_name(item)
    return names[0] if all(name == names[0] for name in names) else None


# 只输出下列常量，避免路径、命令、测试输出和第三方错误详情进入日志。
_FAILURE_PATTERNS = {
    # 测试名和断言也可能含错误关键词，同一段输出优先采信明确的失败汇总。
    "测试未通过": r"\b[1-9]\d* failed(?:,| in |\s*=+)|^failed [^\n]+::|测试失败",
    "代码检查未通过": r"found [1-9]\d* errors?\b|would reformat:|error ts\d+:",
    "权限不足": r"\bpermission(?:error|[ _]denied)\b|access (?:is |to .{1,256} is )?denied|"
    r"\b(?:unauthorizedaccessexception|eacces|eperm)\b|\[winerror 5\]|拒绝访问|访问被拒绝|权限不足",
    "未找到命令": r"\bcommandnotfoundexception\b|command[ _]not[ _]found|is not recognized as|"
    r"不是内部或外部命令|无法将.{1,128}识别为|找不到命令",
    "文件或路径不存在": r"\bfilenotfounderror\b|no such file or directory|cannot find path|"
    r"cannot find the (?:file|path)|\b(?:pathnotfound|enoent)\b|找不到路径|系统找不到指定的文件|"
    r"文件不存在",
    "执行超时": r"timed? out|\btimeouterror\b|deadline exceeded|timeout expired|"
    r"^(?:timeout|etimedout)$|执行超时|请求超时|操作超时",
    "缺少依赖": r"\bmodulenotfounderror\b|no module named|cannot find module|未找到模块",
    "语法错误": r"\b(?:parsererror|syntaxerror):|syntax error|语法错误",
    "连接失败": r"\bconnection(?:refusederror|error| refused| reset)\b|failed to connect|"
    r"连接失败|连接被拒绝",
    "补丁应用失败": r"failed to apply patch|apply_patch verification failed|patch does not apply",
}
_INTERRUPTED = "调用已中断"
_NO_MATCH = "检索无匹配"
_UNKNOWN_FAILURE = "原因未识别"
FAILURE_REASONS = frozenset((*_FAILURE_PATTERNS, _INTERRUPTED, _NO_MATCH, _UNKNOWN_FAILURE))

# 只描述宿主观察到的失败环节，不传模型文本、服务错误或实际返回的型号。
MATERIAL_FAILURES = {
    "preflight": "调用前检查失败",
    "service": "模型调用未取得响应",
    "response": "响应校验失败",
    "model": "响应模型身份无法核实",
    "truncated": "答复达到长度上限",
    "empty": "空白答复",
    "unexpected": "响应含非预期工具调用或推理内容",
    "json": "JSON 格式错误",
    "duplicate": "编号重复",
    "range": "编号越界",
    "schema": "输出不符合约束",
    "unknown": "选材失败原因未知",
}

RECEIPT_ISSUES = {
    "schema": "回执格式或字段无效",
    "assignment": "原计划或缺陷归属无效",
    "development": "开发自检或返修依据无效",
    "proof": "宿主验证凭据无效",
}


# git diff --check 可在同一行列出多项诊断。只认完整的文件、行号和固定诊断格式。
_GIT_SPACE = (
    r"(?:trailing whitespace|space before tab in indent|new blank line at eof|"
    r"indent with spaces|tab in indent)"
)
_GIT_CHECK = re.compile(rf"^[^\r\n]+:[1-9][0-9]*: {_GIT_SPACE}(?:, {_GIT_SPACE})*\.\r?$", re.M)


def classify_tool_failure(item: dict[str, object]) -> str:
    """工具已判失败时才归类。优先看错误字段，缺少证据时不从退出码猜原因。"""
    if item.get("status") == "interrupted":
        return _INTERRUPTED
    error = item.get("error")
    diagnostics: tuple[object, ...] = (
        (error.get("code"), error.get("message")) if isinstance(error, dict) else (error,)
    )
    if item.get("type") == "command_execution":
        diagnostics += (item.get("stderr"), item.get("aggregated_output"))
        if (
            type(item.get("exit_code")) is int
            and item["exit_code"] == 1
            and error is None
            and item.get("status") in ("completed", "failed")
            and item.get("aggregated_output") == ""
            and item.get("stderr") in (None, "")
            and item.get("stdout") in (None, "")
            and is_simple_search(item.get("command"))
        ):
            return _NO_MATCH
    for value in diagnostics:
        if isinstance(value, str):
            tail = value[-4096:].casefold()
            for reason, pattern in _FAILURE_PATTERNS.items():
                if re.search(pattern, tail, re.MULTILINE):
                    return reason
            if (
                item.get("type") == "command_execution"
                and _GIT_CHECK.search(tail)
                and "git diff --check" in command_actions(item.get("command"))
            ):
                return "代码检查未通过"
    return _UNKNOWN_FAILURE
