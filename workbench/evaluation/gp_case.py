"""独立的 GP-001 后端评测。与 JP-001 共用起点，答案和验收各自冻结。"""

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


def gp_checks(patch: bytes = b"") -> dict[str, bool]:
    """仅对已人工核查的生产补丁调用，按原始历史路径判分。"""
    return checks(GP_TASK, base_commit(GP_TASK), patch, hidden_checks=GP_HIDDEN)


def _reference_patch() -> bytes:
    # git archive 的源码行尾由宿主决定，补丁头保留 LF，正文匹配冻结副本。
    target = "core/monitor/backend/quiz_models.py"
    archive = command(
        GP_REFERENCE.parents[2],
        "git",
        "archive",
        "--format=zip",
        base_commit(GP_TASK),
        "--",
        target,
    )
    with ZipFile(io.BytesIO(archive)) as files:
        source = files.read(target)
    patch = GP_REFERENCE.read_bytes().replace(b"\r\n", b"\n")
    if b"\r\n" in source:
        patch = b"".join(
            line if line.startswith((b"diff ", b"--- ", b"+++ ", b"@@ ")) else line[:-1] + b"\r\n"
            for line in patch.splitlines(keepends=True)
        )
    return patch


def calibrate_gp() -> dict[str, bool]:
    """回放原始起点和独立参考解，拒绝缺测、无法区分或参考解失败的轮次。"""
    baseline = gp_checks()
    reference = gp_checks(_reference_patch())
    if (
        set(baseline.values()) != {False, True}
        or reference.keys() != baseline.keys()
        or not all(reference.values())
    ):
        raise ValueError("GP-001 校准失败")
    return baseline
