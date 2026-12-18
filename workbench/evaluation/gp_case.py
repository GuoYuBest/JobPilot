"""独立的 GP 后端评测。与 JP-001 共用起点，答案和验收各自冻结。"""

import io
from pathlib import Path
from zipfile import ZipFile

from .swe_dataset import TASKS, Task, base_commit, checks, command

GP_TASK = Task(
    id="GP-001",
    title="答卷备注字段",
    reference=TASKS[0].reference,  # 只用第一父提交定位起点，参考解为单独的补丁。
    suite="TestRunNote",
    files=("quiz_models.py",),
    requirement=(
        "先梳理答卷模型 Run 的定义、调用方和现有校验，拆分后端开发和独立测试任务。"
        "在 Run 增加一个字符串备注字段 note，缺省为空字符串。沿用现有去首尾空白规则，"
        "处理后最多 80 个字符，拒绝 null 和非字符串。JSON 写出须包含 note 并支持回读。"
        "保留原有校验。新增独立离线测试覆盖正常、边界及失败场景，执行测试并审查改动。"
    ),
    workbench_layout=True,
)
GP_HIDDEN = Path(__file__).with_name("gp_checks.py.txt")
GP_REFERENCE = Path(__file__).with_name("gp_reference.patch")
GP_LIMIT_TASK = Task(
    id="GP-002",
    title="答卷 SDK 版本号上限与边界验证",
    reference=TASKS[0].reference,
    suite="TestRunSdkVersion",
    files=("quiz_models.py",),
    requirement=(
        "先梳理答卷模型 Run 的定义、构造和回读调用方，从相关代码和测试中定位受影响的逻辑，"
        "说明哪些相似字段应保持原样，拆分后端开发和独立测试任务。"
        "将 Run 现有字段 sdk_version 的最大长度从 40 调整为 64 个字符。"
        "保留必填、严格字符串、去首尾空白后最少 1 个字符的规则，保留其他原有校验和 JSON 往返。"
        "新增独立离线测试，逐项覆盖普通短字符串、最短、原最大长度、首个新增合法长度、"
        "新最大长度、首个越界、带空白的最大长度、缺字段、纯空白、null 和整数。"
        "各输入互异。独立设计另一组用例核对边界，执行测试并审查改动，"
        "有可定位缺陷时修复后重新验证。"
    ),
    workbench_layout=True,
)
GP_LIMIT_HIDDEN = Path(__file__).with_name("gp_limit_checks.py.txt")
GP_LIMIT_REFERENCE = Path(__file__).with_name("gp_limit_reference.patch")


def gp_materials(task: Task) -> tuple[Path, Path]:
    """按完整冻结题目匹配独立验收和参考补丁。"""
    if task == GP_TASK:
        return GP_HIDDEN, GP_REFERENCE
    if task == GP_LIMIT_TASK:
        return GP_LIMIT_HIDDEN, GP_LIMIT_REFERENCE
    raise ValueError("未识别的 GP 题目")


def gp_checks(patch: bytes = b"", *, task: Task = GP_TASK) -> dict[str, bool]:
    """仅对已人工核查的生产补丁调用，按原始历史路径判分。"""
    hidden, _ = gp_materials(task)
    return checks(task, base_commit(task), patch, hidden_checks=hidden)


def _reference_patch(task: Task = GP_TASK) -> bytes:
    # git archive 的源码行尾由宿主决定，补丁头保留 LF，正文匹配冻结副本。
    _, reference = gp_materials(task)
    target = "core/monitor/backend/quiz_models.py"
    archive = command(
        reference.parents[2],
        "git",
        "archive",
        "--format=zip",
        base_commit(task),
        "--",
        target,
    )
    with ZipFile(io.BytesIO(archive)) as files:
        source = files.read(target)
    patch = reference.read_bytes().replace(b"\r\n", b"\n")
    if b"\r\n" in source:
        patch = b"".join(
            line if line.startswith((b"diff ", b"--- ", b"+++ ", b"@@ ")) else line[:-1] + b"\r\n"
            for line in patch.splitlines(keepends=True)
        )
    return patch


def calibrate_gp(*, task: Task = GP_TASK) -> dict[str, bool]:
    """回放原始起点和独立参考解，拒绝缺测、无法区分或参考解失败的轮次。"""
    baseline = gp_checks(task=task)
    reference = gp_checks(_reference_patch(task), task=task)
    if (
        set(baseline.values()) != {False, True}
        or reference.keys() != baseline.keys()
        or not all(reference.values())
    ):
        raise ValueError(f"{task.id} 校准失败")
    return baseline
