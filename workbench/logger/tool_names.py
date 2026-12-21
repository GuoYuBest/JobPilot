"""工作台动态 固定工具与 SWE 分类。只在内存中核对结果信封。"""

import json

TOOL_SUBTYPES: dict[str, tuple[str, ...]] = {
    "search_files": ("file_search",),
    "search_code": ("text_search",),
    "find_symbol": ("text_search",),
    "inspect_code": ("file_read", "text_search"),
    "read_file": ("file_read",),
    "read_batch": ("file_read",),
    "read_lines": ("file_read",),
    "read_symbol": ("source",),
    "read_docs": ("document",),
    "find_references": ("text_search",),
    "get_dependencies": ("source",),
    "check_path": ("path_check",),
    "git_status": ("git_read",),
    "git_diff": ("git_read",),
    "check_diff": ("diff_check",),
    "run_tests": ("tests",),
    "run_lint": ("lint",),
    "type_check": ("typecheck",),
    "verify_python": ("diff_check", "lint", "typecheck", "tests"),
    "verify_frontend": ("tests", "typecheck", "build"),
}

_ERROR_LABELS = {
    "invalid_arguments": "工具参数无效",
    "invalid_path": "工具路径无效",
    "invalid_test": "测试目标无效",
    "unsupported_file": "不支持的文件",
    "ambiguous_symbol": "符号不唯一",
    "ambiguous_heading": "章节不唯一",
    "parse_failed": "解析失败",
    "scan_limit": "扫描超限",
    "out_of_range": "读取范围无效",
    "unavailable": "工具不可用",
    "timeout": "执行超时",
    "output_limit": "输出超限",
    "git_failed": "Git 操作失败",
    "access_denied": "权限不足",
    "not_found": "文件或路径不存在",
    "read_failed": "读取失败",
    "internal_error": "工具内部错误",
}
DYNAMIC_FAILURE_REASONS = frozenset(_ERROR_LABELS.values())
TOOL_ERROR_CODES = frozenset(_ERROR_LABELS) | {"check_failed"}


def standard_tool_name(item: dict[str, object]) -> str | None:
    """协议名、命名空间与工具需同时匹配，不从参数或自由文本推断。"""
    if (
        item.get("type") not in ("dynamicToolCall", "dynamic_tool_call")
        or item.get("namespace") != "jobpilot"
    ):
        return None
    tool = item.get("tool")
    if not isinstance(tool, str) or tool not in TOOL_SUBTYPES:
        return None
    if any(item.get(key, tool) != tool for key in ("name", "tool_name")):
        return None
    return tool


def dynamic_failure_reason(item: dict[str, object]) -> str | None:
    """处理协议完成但工具返回错误的情况，空匹配仍是成功。"""
    if item.get("type") not in ("dynamicToolCall", "dynamic_tool_call"):
        return None
    unknown = "原因未识别"
    fallback = unknown if item.get("success") is False else None
    tool = standard_tool_name(item)
    blocks = item.get("contentItems")
    if not tool or not isinstance(blocks, list) or len(blocks) != 1:
        return fallback
    block = blocks[0]
    if not isinstance(block, dict) or block.get("type") != "inputText":
        return fallback
    text = block.get("text")
    if not isinstance(text, str) or len(text) > 64 * 1024:
        return fallback
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return fallback
    if not isinstance(data, dict) or data.get("status") != "error":
        return fallback
    code = data.get("error")
    if code == "check_failed":
        if tool == "run_tests":
            return "测试未通过"
        if tool in ("check_diff", "run_lint", "type_check", "verify_python", "verify_frontend"):
            return "代码检查未通过"
    return _ERROR_LABELS.get(code, unknown) if isinstance(code, str) else unknown
