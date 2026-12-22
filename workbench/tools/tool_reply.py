"""沙箱输出边界。校验两层 JSON，不改写已交给 CLI 核对的正文。"""

import json
import re
from collections.abc import Collection
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from workbench.logger.tool_names import TOOL_ERROR_CODES

from .continuation import Ticket
from .read_pages import Page
from .tool_cache import ReadObservation, content_digest

TEXT_LIMIT = 4000
SEARCH_LIMIT = 6000
BATCH_LIMIT = 8000
TRUNCATION_MARKER = re.compile(r"(?m)^(?:\[\d+ truncated\]|… \[truncated\])")
_CHECKS = {"check_diff", "run_tests", "run_lint", "type_check", "verify_python", "verify_frontend"}
FRONTEND_STEPS = {
    "tests": r"Node OK: ([1-9][0-9]*) files, ([1-9][0-9]*) passed",
    "types": r"tsc OK",
    "build": (
        r"Vite OK: (?P<assets>[1-9][0-9]{0,8}) assets, "
        r"(?P<size>[1-9][0-9]{0,15}) bytes, sha256=[a-f0-9]{64}"
    ),
}


def _check_frontend(text: str, step: str | None) -> None:
    if step is None:
        pattern = "\n".join(FRONTEND_STEPS.values())
    elif step in FRONTEND_STEPS:
        pattern = FRONTEND_STEPS[step] + r"\nsource=[a-f0-9]{64}"
    else:
        raise ValueError
    match = re.fullmatch(pattern, text)
    if not match or (step in (None, "tests") and int(match[1]) > int(match[2])):
        raise ValueError
    if step in (None, "build") and not 2 <= int(match["assets"]) <= int(match["size"]):
        raise ValueError


def get_text_limit(name: str) -> int:
    """由宿主的工具名决定正文上限，沙箱与接收端使用同一规则。"""
    if name in {"read_batch", "inspect_code"}:
        return BATCH_LIMIT
    return SEARCH_LIMIT if name == "search_code" else TEXT_LIMIT


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class ReadGap(_Record):
    section: int = Field(ge=1, le=8)
    reason: Literal["file", "batch", "search", "line"]
    total_chars: int = Field(ge=0, le=8 * 1024**2)
    returned_chars: int = Field(ge=0, le=BATCH_LIMIT)
    first_line: int | None = Field(default=None, ge=1)
    last_line: int | None = Field(default=None, ge=1)
    missing_start: int | None = Field(default=None, ge=1)
    missing_end: int | None = Field(default=None, ge=1)


class NextRead(Ticket):
    section: int = Field(ge=1, le=8)


class ToolBody(_Record):
    status: Literal["ok", "empty", "error"]
    text: str = Field(max_length=BATCH_LIMIT)
    truncated: bool
    review_bundle: bool | None = None
    gaps: list[ReadGap] | None = Field(default=None, min_length=1, max_length=8)
    next_reads: list[NextRead] | None = Field(default=None, min_length=1, max_length=8)
    error: str | None = None
    exit_code: int | None = Field(default=None, ge=-(2**31), lt=2**32)


class _Block(_Record):
    type: Literal["inputText"]
    text: str = Field(max_length=64 * 1024)


class _Reply(_Record):
    success: bool
    blocks: list[_Block] = Field(alias="contentItems", min_length=1, max_length=1)


type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _Stamp(_Record):
    manifest: _Digest
    content: _Digest
    # tool_scope 最多接受一万条 Git 记录。复用时仍在沙箱内核对实际清单长度。
    positions: list[Annotated[int, Field(ge=0, lt=10000)]] = Field(max_length=1024)


class _BatchParts(_Record):
    lengths: list[Annotated[int, Field(gt=0, le=BATCH_LIMIT)]] = Field(min_length=1, max_length=8)
    digests: list[_Digest] = Field(min_length=1, max_length=8)


def batch_texts(body: ToolBody, lengths: list[int]) -> list[str]:
    """仅按沙箱回报的逐段长度切分，逐项复核标签、分隔和总长。"""
    if body.status != "ok" or body.truncated or "[redacted]" in body.text:
        raise ValueError
    offset = 0
    parts = []
    for i, length in enumerate(lengths, 1):
        label = ("\n" if i > 1 else "") + f"[{i} ok]\n"
        if not body.text.startswith(label, offset):
            raise ValueError
        offset += len(label)
        parts.append(body.text[offset : offset + length])
        offset += length
    if offset != len(body.text):
        raise ValueError
    return parts


def _parse_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _validate_body(name: str, reply: _Reply, body: ToolBody, *, allow_review_bundle: bool) -> None:
    limit = get_text_limit(name)
    if "review_bundle" in body.model_fields_set:
        if (
            not allow_review_bundle
            or name != "git_diff"
            or body.review_bundle is not True
            or not reply.success
            or body.status != "ok"
            or body.truncated
        ):
            raise ValueError
        limit = BATCH_LIMIT
    if len(body.text) > limit:
        raise ValueError
    if body.model_fields_set & {"gaps", "next_reads"}:
        if not reply.success or name not in {"read_batch", "inspect_code", "search_code"}:
            raise ValueError
        if body.gaps and not body.truncated or name == "search_code" and body.next_reads:
            raise ValueError
    # 达到返回上限时，即使没有段内标记，也可能在最外层发生了截断。
    has_marker = bool(TRUNCATION_MARKER.search(body.text))
    if body.truncated != has_marker and not (body.truncated and len(body.text) == limit):
        raise ValueError
    if reply.success:
        if (
            body.status != ("ok" if body.text else "empty")
            or (name in _CHECKS and not body.text.strip())
            or body.model_fields_set & {"error", "exit_code"}
        ):
            raise ValueError
        return
    if body.status != "error" or body.error not in TOOL_ERROR_CODES:
        raise ValueError
    # pytest 退出 0 也可能没有逐项通过证据。其余检查只在非零时提供退出码。
    if body.error == "check_failed":
        if (
            name not in _CHECKS
            or body.exit_code is None
            or (not body.exit_code and name not in {"run_tests", "verify_python"})
        ):
            raise ValueError
    elif "exit_code" in body.model_fields_set:
        if (
            body.error != "git_failed"
            or not body.exit_code
            or name not in {"git_status", "git_diff", "check_diff", "verify_python"}
        ):
            raise ValueError


def decode_reply(
    name: str,
    reply: dict[str, Any],
    *,
    frontend_step: str | None = None,
    allow_review_bundle: bool = False,
) -> ToolBody:
    """取出已核对工具状态的正文，不让底层反序列化错误泄漏正文。"""
    try:
        envelope = _Reply.model_validate(reply)
        data = json.loads(envelope.blocks[0].text, object_pairs_hook=_parse_fields)
        body = ToolBody.model_validate(data)
        _validate_body(name, envelope, body, allow_review_bundle=allow_review_bundle)
        if name == "verify_frontend" and envelope.success:
            _check_frontend(body.text, frontend_step)
        return body
    except (ValueError, RecursionError):
        raise ValueError("工具回执无效") from None


_PAGES = TypeAdapter(Annotated[list[Page], Field(min_length=1, max_length=8)])


def _check_pages(job: dict[str, Any], raw: object, body: ToolBody) -> None:
    name = job["name"]
    if (
        not body.truncated
        or body.status != "ok"
        or name not in ("inspect_code", "read_batch", "search_code")
    ):
        raise ValueError
    pages = _PAGES.validate_python(raw, strict=True)
    if len({page.section for page in pages}) != len(pages):
        raise ValueError
    for page in pages:
        search = name == "search_code" or (name == "inspect_code" and page.section == 1)
        if search != (page.reason == "search"):
            raise ValueError
        if not search and page.section - int(name == "inspect_code") > len(
            job.get("arguments", {}).get("items", [])
        ):
            raise ValueError
        if more := job.get("resume"):
            if page.snapshot != more["snapshot"] or not (
                more["start"] <= page.first_line <= page.last_line <= more["end"]
            ):
                raise ValueError


def _validate_item(job: dict[str, Any], item: dict[str, Any], cacheable: Collection[str]) -> None:
    name = job["name"]
    if "reused" in item:
        if item.keys() != {"reused"} or item["reused"] is not True or "stamp" not in job:
            raise ValueError
        stamp = _Stamp.model_validate(job["stamp"])
    else:
        keys = item.keys() - {"observation", "pages"}
        if keys not in ({"reply"}, {"reply", "stamp"}, {"reply", "stamp", "parts"}):
            raise ValueError
        # 只读预检只执行 check_diff。汇总回执才可能包含 pytest 零退出码失败。
        body = decode_reply(
            "check_diff" if name == "verify_python" else name,
            item["reply"],
            frontend_step=job.get("frontend_step"),
        )
        # 续读编号只由角色宿主生成，不允许沙箱自带编号、路径或补查指令。
        if body.model_fields_set & {"gaps", "next_reads"}:
            raise ValueError
        if "pages" in item:
            _check_pages(job, item["pages"], body)
        if "observation" in item:
            if name not in cacheable or body.status == "error" or "stamp" not in item:
                raise ValueError
            observed = ReadObservation.model_validate(item["observation"])
            if observed.retained_ranges > len(job.get("arguments", {}).get("items", [])):
                raise ValueError
            if observed.manifest_changes and "stamp" not in job:
                raise ValueError
        if item.get("stamp") is None:
            if "parts" in item:
                raise ValueError
            return
        if body.status == "error":
            raise ValueError
        stamp = _Stamp.model_validate(item["stamp"])
        if "parts" in item:
            parts = _BatchParts.model_validate(item["parts"])
            if (
                name != "read_batch"
                or len(parts.lengths) != len(job.get("arguments", {}).get("items", []))
                or len(parts.digests) > len(parts.lengths)
                or len(parts.digests) != len(stamp.positions)
                or content_digest(parts.digests) != stamp.content
            ):
                raise ValueError
            batch_texts(body, parts.lengths)
    if (
        name not in cacheable
        or (name == "search_files") != (not stamp.positions)
        or stamp.positions != sorted(set(stamp.positions))
    ):
        raise ValueError


def parse_replies(
    raw: bytes, jobs: list[dict[str, Any]], *, cacheable: Collection[str]
) -> list[dict[str, Any]]:
    """严格校验整批回执。任一项不可确认时丢弃整批，异常不携带原文。"""
    try:
        items = json.loads(raw.decode("utf-8"), object_pairs_hook=_parse_fields)
        if not isinstance(items, list) or not jobs or len(items) != len(jobs):
            raise ValueError
        for job, item in zip(jobs, items, strict=True):
            if not isinstance(item, dict):
                raise ValueError
            _validate_item(job, item, cacheable)
        return items
    except (ValueError, RecursionError):
        raise ValueError("工具回执无效") from None
