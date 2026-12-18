"""把本机 GP 终态回执发布到代码评测历史，不重跑评测或执行补丁。"""

import json
import os
import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from workbench.monitor.backend.json_body import parse_unique_json
from workbench.monitor.backend.swe_api import (
    _REPORT_BYTES,
    Outcome,
    SweCase,
    SweReport,
    load_report,
)
from workbench.tools.file_snapshot import read_snapshot

from .gp_actions import read_gp_actions
from .gp_report import _CHECKS, _read, _read_checks, _validate_receipt
from .swe_dataset import Task
from .swe_eval import _archive_path, _write_report

# 仅供离线导入。完整清单摘要绑定题面、起点、文档、验收、参考补丁及基线。
_RETRY = "55a16d62cdfd25bbed7d4f8216b733a2993f01ac6dde0e97f92598c21f771a08"
_LEGACY = {
    _RETRY: (
        "GP-001",
        "答卷重试次数与父编号校验",
        "先梳理答卷模型 Run 的定义、调用方和现有校验，拆分后端实现与测试任务。"
        "在 Run 增加 attempt 和 retry_of。attempt 缺省为 1，严格接受 1 到 5 的整数，"
        "拒绝布尔、浮点、字符串及空值。retry_of 复用 Identifier | None，默认 None。"
        "首轮（attempt=1）父编号须缺省或为 null。重试（2 到 5）必须有有效父编号，"
        "按现有规则去首尾空白后与本次 id 相同则拒绝。兼容旧答卷，两个字段均须写出并支持 "
        "JSON 往返。保留 UTC 时间、答案唯一性、评分一致性及拒绝额外字段等规则。"
        "新增独立离线测试覆盖正常、边界及失败场景，执行验证并审查改动。",
    ),
    "888a06c6e791a7b3b0d87d25f1b7fdb65723312199036a16faa7029cc6819318": (
        "GP-002",
        "放宽答卷 SDK 版本号长度上限",
        "先梳理答卷模型 Run 的定义、调用方和现有校验，拆分后端开发和独立测试任务。"
        "将 Run 现有字段 sdk_version 的最大长度从 40 调整为 64 个字符。"
        "保留必填、严格字符串、去首尾空白后最少 1 个字符的规则，保留其他原有校验和 JSON 往返。"
        "新增独立离线测试覆盖正常、边界及失败场景，执行测试并审查改动。",
    ),
}
_REASONS = {
    "resolved": "全部隐藏验收通过",
    "unresolved": "部分隐藏验收未通过",
    "blocked": "执行受阻，未判分",
    "error": "执行异常，未判分",
}


def _outcome(folder: Path, task: Task, baseline: dict[str, bool], materials: str) -> Outcome | None:
    path = folder / "receipt.json"
    if not os.path.lexists(path):
        return None
    raw = _read(path)
    if not isinstance(raw, dict):
        raise ValueError("回执格式不符")
    if raw.get("status") == "pending":
        return None
    if materials == _RETRY and folder.name == "gemma":
        raw.setdefault("side", "gemma")
    receipt = _validate_receipt(folder, task.id, raw)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}", receipt.model):
        raise ValueError("无法核实模型标识")
    checks = _read_checks(folder / "checks.json", receipt, baseline)
    fixed = retained = None
    if receipt.status in ("resolved", "unresolved"):
        if checks is None:
            raise ValueError("缺少独立验收记录")
        patch = read_snapshot(folder / "candidate.patch", 1024**2)
        if not patch or sha256(patch).hexdigest() != raw.get("patch_sha256"):
            raise ValueError("候选补丁与判分回执不符")
        fixed = sum(checks[key] for key, ok in baseline.items() if not ok)
        retained = sum(checks[key] for key, ok in baseline.items() if ok)

    actions = None
    metrics = {}
    if folder.name == "direct" and os.path.lexists(folder / "metrics.json"):
        extra = parse_unique_json(read_snapshot(folder / "metrics.json", _REPORT_BYTES).decode())
        if not isinstance(extra, dict) or extra.keys() - {
            "tool_counts",
            "tool_trace",
            "stages",
            "cache_calls",
        }:
            raise ValueError("直连计量字段无效")
        metrics = extra
    if receipt.request_id and receipt.stages and all(s.tools is not None for s in receipt.stages):
        actions = read_gp_actions(receipt.request_id, sum(s.tools or 0 for s in receipt.stages))
    return Outcome.model_validate(
        dict(
            status=receipt.status,
            reason=_REASONS[receipt.status],
            request_id=receipt.request_id,
            elapsed_ms=receipt.elapsed_ms,
            input_tokens=receipt.input_tokens,
            output_tokens=receipt.output_tokens,
            fixed=fixed,
            retained=retained,
            gp=dict(
                model=receipt.model,
                assisted=receipt.has_padding_assist,
                phases=[stage.model_dump() for stage in receipt.stages],
                diagnostics=receipt.diagnostics,
                repair_rounds=receipt.repair_rounds,
                actions=actions,
            ),
            **metrics,
        )
    )


def archive_gp(
    folder: Path, directory: Path, case: Task, identity: dict[str, str], *, historical: bool = False
) -> SweReport:
    if not re.fullmatch(case.id.lower() + r"-[a-z0-9-]{1,48}", folder.name):
        raise ValueError("GP 轮次与题号不符")
    raw = read_snapshot(folder / "baseline.json", 1024**2)
    baseline = _CHECKS.validate_python(parse_unique_json(raw.decode()))
    manifest = _read(folder / "manifest.json")
    digest = sha256(raw).hexdigest()
    if not isinstance(manifest, dict) or manifest.get("baseline") != digest:
        raise ValueError("基线与清单不符")
    materials = sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    title, requirement = case.title, case.requirement
    if manifest != dict(identity, baseline=digest):
        legacy = _LEGACY.get(materials)
        if not historical or not legacy or legacy[0] != case.id:
            raise ValueError("GP 轮次材料未识别")
        _, title, requirement = legacy
    direct = _outcome(folder / "direct", case, baseline, materials)
    platform = _outcome(folder / "gemma", case, baseline, materials)
    if not direct and not platform:
        raise ValueError("没有可归档的 GP 终态回执")
    item = SweCase(
        id=case.id,
        title=title,
        requirement=requirement,
        base=manifest["base"],
        reference=manifest["reference"],
        materials=materials,
        red=len(baseline) - sum(baseline.values()),
        green=sum(baseline.values()),
        direct=direct,
        platform=platform,
    )
    times = [
        (folder / side / "receipt.json").stat().st_mtime
        for side, result in (("direct", direct), ("gemma", platform))
        if result
    ]
    report = SweReport(
        id="swe-" + folder.name,
        version=1,
        created=datetime.fromtimestamp(max(times), UTC).isoformat(),
        model=" / ".join(o.gp.model for o in (direct, platform) if o and o.gp),
        cases=[item],
    )
    path = _archive_path(directory, report)
    if os.path.lexists(path):
        old = load_report(path)
        previous = old.cases[0]
        if old.id != report.id or previous.materials != materials:
            raise ValueError("GP 归档材料冲突")
        for before, after in ((previous.direct, direct), (previous.platform, platform)):
            if before and before.gp and after and after.gp:
                # 日志轮转保留已核实明细，日志恢复只允许补齐原先未知的明细。
                if after.gp.actions is None:
                    after.gp.actions = before.gp.actions
                elif before.gp.actions is None:
                    prior = before.gp.model_copy(update={"actions": after.gp.actions})
                    before = before.model_copy(update={"gp": prior})
            if before and before != after:
                raise ValueError("同一轮次已有不同结果")
        if previous == item:
            return old
    text = report.model_dump_json()
    if len(text.encode()) > _REPORT_BYTES:
        raise ValueError("GP 归档超过单份报告上限")
    _write_report(path, text)
    return report
