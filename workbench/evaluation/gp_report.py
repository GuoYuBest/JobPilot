"""离线对照 GP-001 的两份工作台回执和独立验收结果。"""

import html
import re
from collections import defaultdict
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, TypeAdapter

from workbench.monitor import get_monitor_url
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.file_snapshot import read_snapshot

from .swe_eval import _write_report

_CHECKS = TypeAdapter(dict[str, bool], config=ConfigDict(strict=True, hide_input_in_errors=True))
_STATUS = {"resolved": "已解决", "unresolved": "未解决", "blocked": "阻塞", "error": "异常"}
_NAMES = {
    "direct": "直连",
    "intent": "意图识别",
    "project_manager": "项目经理",
    "backend_developer": "后端开发",
    "frontend_developer": "前端开发",
    "test_engineer": "测试工程师",
    "code_reviewer": "审查员",
    "document": "需求",
    "breakdown": "拆分",
    "task": "执行",
    "test": "测试",
    "review": "审查",
    "repair": "返修",
}


class _Stage(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, hide_input_in_errors=True)
    role: str = Field(min_length=1)
    phase: str | None = None
    responses: NonNegativeInt | None = None
    tools: NonNegativeInt | None = None
    elapsed_ms: float | None = Field(default=None, ge=0)
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cached_input_tokens: NonNegativeInt | None = None


class _Receipt(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    side: Literal["direct", "gemma"]
    model: str = Field(min_length=1)
    request_id: str | None
    status: Literal["resolved", "unresolved", "blocked", "error"]
    reason: str
    elapsed_ms: NonNegativeInt | None
    input_tokens: NonNegativeInt | None
    output_tokens: NonNegativeInt | None
    stages: list[_Stage]


def _read(path: Path) -> object:
    return parse_unique_json(read_snapshot(path, 1024**2).decode("utf-8-sig"))


def _text(value: str) -> str:
    return re.sub(r"([\\|\x60\[\]*])", r"\\\1", html.escape(" ".join(value.splitlines())))


def _sum(*values: float | None) -> float | None:
    if not values or None in values:
        return None
    return sum(n for n in values if n is not None)


def _number(n: float | None) -> str:
    if n is None:
        return "—"
    return f"{n:,.2f}".rstrip("0").rstrip(".") if isinstance(n, float) else f"{n:,}"


def _metrics(stages: list[_Stage]) -> dict[str, float | None]:
    return {
        "耗时（ms）": _sum(*(s.elapsed_ms for s in stages)),
        "响应次数": _sum(*(s.responses for s in stages)),
        "工具次数": _sum(*(s.tools for s in stages)),
        "输入 Token": _sum(*(s.input_tokens for s in stages)),
        "其中缓存": _sum(*(s.cached_input_tokens for s in stages)),
        "输出 Token": _sum(*(s.output_tokens for s in stages)),
    }


def _scores(path: Path, receipt: _Receipt, baseline: dict[str, bool]) -> list[str]:
    status = _STATUS[receipt.status]
    reason = _text(receipt.reason)
    has_verdict = receipt.status in ("resolved", "unresolved")
    if has_verdict and receipt.side == "gemma" and not get_monitor_url(receipt.request_id):
        raise ValueError("已判分的工作台回执需要有效编号")
    if path.exists():
        if not has_verdict:
            raise ValueError("未完成回执不能附带分数")
        checks = _CHECKS.validate_python(_read(path))
        if checks.keys() != baseline.keys():
            raise ValueError("隐藏检查项与基线不符")
        if has_verdict and all(checks.values()) != (receipt.status == "resolved"):
            raise ValueError("回执状态与验收结果不符")
        scores = []
        for passed in (False, True):
            results = [checks[key] for key, ok in baseline.items() if ok == passed]
            scores.append(f"{sum(results)}/{len(results)}")
        scores.extend("通过" if checks[key] else "失败" for key in baseline)
    else:
        if has_verdict:
            status, reason = "未判分", "缺少独立验收记录"
        scores = ["未判分"] * (len(baseline) + 2)
    link = get_monitor_url(receipt.request_id)
    monitor = f"[{receipt.request_id}]({link})" if link else "—"
    return [_text(receipt.model), status, reason, monitor, *scores]


def _load(
    folder: Path, baseline: dict[str, bool]
) -> tuple[list[str], dict[str, float | None], list[str]]:
    receipt = _Receipt.model_validate(_read(folder / "receipt.json"))
    if receipt.side != folder.name:
        raise ValueError("报告目录与执行入口不符")
    if folder.name == "direct" and receipt.request_id is not None:
        raise ValueError("直连不能使用工作台回执")
    rows = _scores(folder / "checks.json", receipt, baseline)
    groups: dict[tuple[str, str], list[_Stage]] = defaultdict(list)
    for stage in receipt.stages:
        if (
            stage.cached_input_tokens is not None
            and stage.input_tokens is not None
            and stage.cached_input_tokens > stage.input_tokens
        ):
            raise ValueError("缓存超过输入")
        groups[stage.role, stage.phase or "—"].append(stage)
    details = []
    for (role, phase), stages in groups.items():
        values = " | ".join(map(_number, _metrics(stages).values()))
        label = " | ".join(_text(_NAMES.get(key, key)) for key in (role, phase))
        details.append(f"| {label} | {len(stages)} | {values} |")
    totals = _metrics(receipt.stages)
    if receipt.input_tokens is None or receipt.input_tokens != totals["输入 Token"]:
        totals["其中缓存"] = None
    totals["耗时（ms）"] = receipt.elapsed_ms
    totals["输入 Token"] = receipt.input_tokens
    totals["输出 Token"] = receipt.output_tokens
    totals["总 Token"] = _sum(receipt.input_tokens, receipt.output_tokens)
    return rows, totals, details


def write_report(folder: Path, *, base: str, title: str, requirement: str) -> Path:
    """在本轮评测目录生成中文报告。只读取已留存的回执和判分。"""
    baseline = _CHECKS.validate_python(_read(folder / "baseline.json"))
    if set(baseline.values()) != {False, True}:
        raise ValueError("基线须同时包含待修复项和回归项")
    left, gemma, left_details = _load(folder / "gemma", baseline)
    right, codex, right_details = _load(folder / "direct", baseline)
    labels = ["模型", "状态", "说明", "监测", "修复通过", "回归通过"]
    labels.extend(
        ("回归" if passed else "修复") + " · " + _text(key) for key, passed in baseline.items()
    )
    lines = [
        f"# GP-001 · {_text(title)}",
        "",
        f"基线提交 {_text(base)}",
        "",
        _text(requirement),
        "",
        "## 独立验收",
        "",
        "| 项目 | 工作台 Gemma | Codex 直连 |",
        "|---|---|---|",
        *(f"| {name} | {a} | {b} |" for name, a, b in zip(labels, left, right, strict=True)),
        "",
        "修复项在基线失败，回归项在基线通过。两类全部通过且流程完成才算解决。",
        "",
        "## 全程用量",
        "",
        "| 指标 | 工作台 Gemma | Codex 直连 | Gemma / Codex |",
        "|---|---:|---:|---:|",
    ]
    comparable = left[1] == right[1] == _STATUS["resolved"]
    for name, a in gemma.items():
        b = codex[name]
        ratio = f"{a / b:.1%}" if comparable and a is not None and b else "—"
        lines.append(f"| {name} | {_number(a)} | {_number(b)} | {ratio} |")
    lines.extend(
        [
            "",
            "全程耗时和输入输出以回执为准。同角色同阶段的调用合并统计，按首次出现顺序列出。"
            "缓存包含在输入内。缺测、分母为零或任一侧未解决时不计算比率。",
            "",
            "Codex 通过 JP-001 的直连入口独立作答，Gemma 通过工作台多角色协作。"
            "工作台按固定顺序安排角色，提供调用方片段、字段插入位置和测试夹具。"
            "Gemma 编写字段声明、设计测试输入和预期，宿主据此生成 pytest 测试。"
            "本题无法单独衡量模型能力、通用代码搜索和任意文件编辑。"
            "分词器和工具协议不同。本表每侧各取一次请求，结果不具统计显著性。"
            "阻塞或异常时只统计已记录的消耗，不能据此判断完成任务的效率。",
        ]
    )
    for model, details in (("工作台 Gemma", left_details), ("Codex 直连", right_details)):
        lines.extend(["", f"## {model} 角色阶段明细", ""])
        if details:
            lines.extend(
                [
                    "| 角色 | 阶段 | 调用 | " + " | ".join(_metrics([])) + " |",
                    "|---|---|" + "---:|" * 7,
                    *details,
                ]
            )
        else:
            lines.append("无阶段记录。")
    output = folder / "report.md"
    _write_report(output, "\n".join(lines) + "\n")
    return output
