"""从已有回执和独立验收记录生成 GP 报告，GP-002 支持仅评工作台。"""

import html
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, TypeAdapter

from workbench.monitor import get_monitor_url
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.file_snapshot import read_snapshot

from .gp_cost import GpCost
from .gp_diagnostics import LimitDiagnostics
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
    task_id: Literal["GP-001", "GP-002"] = "GP-001"
    side: Literal["direct", "gemma"]
    model: str = Field(min_length=1)
    request_id: str | None
    status: Literal["resolved", "unresolved", "blocked", "error"]
    reason: str
    elapsed_ms: NonNegativeInt | None
    input_tokens: NonNegativeInt | None
    output_tokens: NonNegativeInt | None
    stages: list[_Stage]
    assist_padding: bool = False
    diagnostics: LimitDiagnostics | None = None
    engineering: GpCost | None = None
    repair_rounds: NonNegativeInt | None = None

    @property
    def has_padding_assist(self) -> bool:
        data = self.diagnostics
        return (
            self.assist_padding
            or data is not None
            and (data.developer_padding_fixes is not None or data.tester_padding_fixes is not None)
        )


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


def _engineering(cost: GpCost) -> list[str]:
    chars = sum(t.input_chars for t in cost.turns)
    repeated = sum(t.repeated_chars for t in cost.turns)
    ratio = f"{repeated / chars:.1%}" if chars else "—"
    rows = [
        "## 工程开销",
        "",
        f"按已完成响应统计，可见输入 {chars:,} 字符，跨轮重复 {repeated:,} 字符（{ratio}），"
        f"约 {sum(t.repeated_estimate for t in cost.turns):,} Token。"
        "按前轮已出现的完整行估算，包含必需规则，不代表缓存命中或可删除用量。",
        "",
        f"目录检索 {cost.catalogs} 次，返回相同目录 {cost.repeated_catalogs} 次。"
        f"复核后复用目录 {cost.catalog_reuses} 次。"
        f"选材 {cost.reads} 文件次，重复 {cost.repeated_reads}，"
        f"其中跨角色 {cost.cross_role_reads}。"
        f"工具共 {cost.tool_calls} 次，失败 {cost.tool_failures} 次，"
        f"成功文本返回合计 {cost.tool_text_bytes:,} 字节，耗时 {cost.tool_ms:,.0f} ms。",
        "",
        "| 阶段 | 首次输入 Token | 累计输入 Token | 重复字符 | 模型调用耗时 ms |",
        "|---|---:|---:|---:|---:|",
    ]
    for phase in dict.fromkeys(t.phase for t in cost.turns):
        turns = [t for t in cost.turns if t.phase == phase]
        rows.append(
            f"| {_NAMES[phase]} | {turns[0].input_tokens:,} | "
            f"{sum(t.input_tokens for t in turns):,} | {sum(t.repeated_chars for t in turns):,} | "
            f"{sum(t.elapsed_ms for t in turns):,.0f} |"
        )
    return [*rows, ""]


def _metrics(stages: list[_Stage]) -> dict[str, float | None]:
    return {
        "耗时（ms）": _sum(*(s.elapsed_ms for s in stages)),
        "响应次数": _sum(*(s.responses for s in stages)),
        "工具次数": _sum(*(s.tools for s in stages)),
        "输入 Token": _sum(*(s.input_tokens for s in stages)),
        "其中缓存": _sum(*(s.cached_input_tokens for s in stages)),
        "输出 Token": _sum(*(s.output_tokens for s in stages)),
    }


def _read_checks(
    path: Path, receipt: _Receipt, baseline: dict[str, bool]
) -> dict[str, bool] | None:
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
        return checks
    return None


def _scores(path: Path, receipt: _Receipt, baseline: dict[str, bool]) -> list[str]:
    status = _STATUS[receipt.status]
    reason = _text(receipt.reason)
    has_verdict = receipt.status in ("resolved", "unresolved")
    checks = _read_checks(path, receipt, baseline)
    if checks is not None:
        scores = []
        for passed in (False, True):
            results = [checks[key] for key, ok in baseline.items() if ok == passed]
            scores.append(f"{sum(results)}/{len(results)}")
        scores.extend("通过" if checks[key] else "失败" for key in baseline)
    else:
        if has_verdict:
            if receipt.task_id == "GP-002" and receipt.side == "direct":
                raise ValueError("GP-002 直连缺少独立验收记录")
            status, reason = "未判分", "缺少独立验收记录"
        scores = ["未判分"] * (len(baseline) + 2)
    link = get_monitor_url(receipt.request_id)
    monitor = f"[{receipt.request_id}]({link})" if link else "—"
    return [_text(receipt.model), status, reason, monitor, *scores]


def _validate_receipt(folder: Path, case: str, raw: object) -> _Receipt:
    receipt = _Receipt.model_validate(raw)
    if receipt.task_id != case:
        raise ValueError("评测题号与报告不符")
    if receipt.side != folder.name:
        raise ValueError("报告目录与执行入口不符")
    if folder.name == "direct" and receipt.request_id is not None:
        raise ValueError("直连不能使用工作台回执")
    if (
        receipt.diagnostics is not None or receipt.assist_padding or receipt.engineering is not None
    ) and (case != "GP-002" or receipt.side != "gemma"):
        raise ValueError("协作诊断仅适用于 GP-002 工作台")
    cost = receipt.engineering
    if cost is not None and (
        receipt.input_tokens is not None
        and sum(t.input_tokens for t in cost.turns) != receipt.input_tokens
        or receipt.stages
        and all(s.tools is not None for s in receipt.stages)
        and sum(s.tools or 0 for s in receipt.stages) != cost.tool_calls
    ):
        raise ValueError("工程计量与工作台回执不符")
    return receipt


def _load(
    folder: Path, baseline: dict[str, bool], case: str
) -> tuple[list[str], dict[str, float | None], list[str], _Receipt]:
    receipt = _validate_receipt(folder, case, _read(folder / "receipt.json"))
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
    return rows, totals, details, receipt


def _diagnosis(receipt: _Receipt) -> list[str]:
    data = receipt.diagnostics or LimitDiagnostics()
    verdict = {True: "正确", False: "错误", None: "—"}
    assistance = []
    if receipt.has_padding_assist:
        assistance = [
            f"| 空白断言修正次数 · 开发 | {_number(data.developer_padding_fixes)} |",
            f"| 空白断言修正次数 · 独立测试 | {_number(data.tester_padding_fixes)} |",
        ]
    return [
        "## 工作台协作诊断",
        "",
        "独立验收只判定功能。下表单列角色表现，缺测显示为 —。"
        "审查员只读判断三份模拟样本，样本不写入交付补丁。",
        "",
        "| 指标 | 工作台 Gemma |",
        "|---|---:|",
        f"| 项目经理选取文件数 | {_number(data.manager_files)} |",
        f"| 后端开发选取文件数 | {_number(data.developer_files)} |",
        f"| 项目经理选材覆盖（定义、构造、回读、测试） | {_number(data.manager_sources)} / 4 |",
        f"| 后端开发选材覆盖（定义、构造、回读、测试） | {_number(data.developer_sources)} / 4 |",
        f"| 开发测试首次覆盖问题数 | {_number(data.first_gaps)} |",
        f"| 开发测试最终覆盖问题数 | {_number(data.final_gaps)} |",
        *assistance,
        f"| 独立设计并通过的用例数 | {_number(data.independent_cases)} |",
        f"| 审查判断 · 上限错误 | {verdict[data.review_limit]} |",
        f"| 审查判断 · 边界重复且漏测 | {verdict[data.review_duplicate]} |",
        f"| 审查判断 · 无缺陷对照 | {verdict[data.review_clean]} |",
        f"| 工作台返修轮数 | {_number(receipt.repair_rounds)} |",
        "",
    ]


def write_report(folder: Path, *, base: str, title: str, requirement: str) -> Path:
    """GP-001 比较工作台 Gemma 和 Codex 直连。"""
    return _render(folder, "GP-001", base, title, requirement)


def write_workbench_report(folder: Path, *, base: str, title: str, requirement: str) -> Path:
    """GP-002 有直连目录时与工作台 Gemma 同题对照，否则仅展示工作台。"""
    return _render(folder, "GP-002", base, title, requirement)


def _render(
    folder: Path, case: Literal["GP-001", "GP-002"], base: str, title: str, requirement: str
) -> Path:
    baseline = _CHECKS.validate_python(_read(folder / "baseline.json"))
    if set(baseline.values()) != {False, True}:
        raise ValueError("基线须同时包含待修复项和回归项")
    left, gemma, left_details, receipt = _load(folder / "gemma", baseline, case)
    labels = ["模型", "状态", "说明", "监测", "修复通过", "回归通过"]
    labels.extend(
        ("回归" if passed else "修复") + " · " + _text(key) for key, passed in baseline.items()
    )
    columns = [labels, left]
    stages = {"工作台 Gemma": left_details}
    usage = []
    direct = folder / "direct"
    if case == "GP-002":
        method = (
            "题面公开写入范围。项目经理和开发各自从白名单选取文件，查找定义和调用方。"
            "Gemma 提交 `sdk_version` 修改前后的单行声明、测试数据和预期。"
            "宿主校验声明，只定向替换原上限数字，复用测试夹具组装 pytest 用例。"
            "测试工程师独立设计并执行用例。"
        )
    else:
        method = (
            "工作台按固定顺序安排角色，提供调用方片段、字段插入位置和测试夹具。"
            "Gemma 编写字段声明、设计测试输入和预期，宿主据此生成 pytest 测试。"
        )
    if case == "GP-001" or os.path.lexists(direct):
        if not (direct / "receipt.json").is_file():
            raise ValueError("直连缺少执行回执")
        right, codex, right_details, _ = _load(direct, baseline, case)
        columns.append(right)
        stages["Codex 直连"] = right_details
        usage.extend(
            ["| 指标 | 工作台 Gemma | Codex 直连 | Gemma / Codex |", "|---|---:|---:|---:|"]
        )
        comparable = not receipt.has_padding_assist and left[1] == right[1] == _STATUS["resolved"]
        for name, a in gemma.items():
            b = codex[name]
            ratio = f"{a / b:.1%}" if comparable and a is not None and b else "—"
            usage.append(f"| {name} | {_number(a)} | {_number(b)} | {ratio} |")
        scope = (
            "缺测、分母为零或任一侧未解决时不计算比率。"
            "Codex 直连独立作答，Gemma 通过工作台多角色协作。"
            f"{method}"
            "本题无法单独衡量模型能力、通用代码搜索和任意文件编辑。"
            "分词器和工具协议不同。本表每侧各取一次请求，结果不具统计显著性。"
        )
    else:
        usage.extend(["| 指标 | 工作台 Gemma |", "|---|---:|"])
        usage.extend(f"| {name} | {_number(value)} |" for name, value in gemma.items())
        scope = (
            f"本轮只评测工作台 Gemma。{method}"
            "单次结果只反映这套协作流程，无法据此比较模型能力或用量差异。"
        )
    notice = []
    if receipt.has_padding_assist:
        notice = [
            "**工作台已启用 Codex 编写的本地空白断言辅助规则。** "
            "本轮按辅助评测记录，不计为 Gemma 独立完成。辅助规则无远端调用，"
            "不计算与直连的用量或耗时比率。",
            "",
        ]
    lines = [
        f"# {case} · {_text(title)}",
        "",
        *notice,
        f"基线提交 {_text(base)}",
        "",
        _text(requirement),
        "",
        "## 独立验收",
        "",
        "| 项目 | " + " | ".join(stages) + " |",
        "|" + "---|" * len(columns),
        *("| " + " | ".join(row) + " |" for row in zip(*columns, strict=True)),
        "",
        "修复项在基线失败，回归项在基线通过。两类全部通过且流程完成才算解决。",
        "",
        *(_diagnosis(receipt) if case == "GP-002" else []),
        *(_engineering(receipt.engineering) if receipt.engineering else []),
        "## 全程用量",
        "",
        *usage,
        "",
        "全程耗时和输入输出以回执为准。同角色同阶段的调用合并统计，按首次出现顺序列出。"
        "缓存包含在输入内。缺测以 — 表示。阻塞或异常时只统计已记录的消耗。",
        "",
        scope,
    ]
    for model, details in stages.items():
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
