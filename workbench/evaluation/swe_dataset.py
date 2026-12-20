"""从可信历史提交及其父版本生成、校准 JobPilot 自建 SWE 题集。"""

import io
import os
import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from xml.etree import ElementTree

_ROOT = Path(__file__).resolve().parents[2]
# 判分始终使用冻结提交的路径。作答所用的工作台文档也固定版本。
_BACKEND = "core/monitor/backend/"
DOCUMENT_REVISION = "a9d34cc7ee1e4f8b31cd6bb5258f1efc5070e64c"
_DOCUMENTS = ("AGENTS.md", "workbench/ARCHITECTURE.md")
_PACKAGE_REFERENCE = re.compile(
    rb"(?<![.\w])core(?=[./](?:monitor|roles|intent|development|logger)\b)"
)
HIDDEN_CHECKS = Path(__file__).with_name("swe_checks.py.txt")


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    reference: str
    suite: str
    files: tuple[str, ...]
    requirement: str
    workbench_layout: bool = False

    @property
    def package(self) -> str:
        return "workbench" if self.workbench_layout else "core"

    @property
    def backend_guide(self) -> str:
        return f"{self.package}/monitor/backend/README.md"

    @property
    def production_paths(self) -> tuple[str, ...]:
        return tuple(f"{self.package}/monitor/backend/{name}" for name in self.files)

    @property
    def prompt(self) -> str:
        return self.build_prompt(native_agents=False)

    @property
    def change_request(self) -> str:
        """完整需求和生产改动范围，不含宿主执行说明。"""
        return self.requirement + " 生产改动限于 " + "、".join(self.production_paths) + "。"

    def build_prompt(self, *, native_agents: bool) -> str:
        delegation = "" if native_agents else "、调用其他代理"
        return (
            "请实际完成以下 JobPilot 后端代码修改并验证。仅在当前独立代码副本内操作。"
            + self.change_request
            + "可新增独立测试及更新相关目录 README.md。不得改已有测试、依赖、配置或其他源码。"
            "只执行本地离线验证，使用已同步的 .venv，限定相关测试即可。"
            f"不要启动服务、访问工作区外的项目或历史{delegation}、提交或推送。"
            "本轮仅交付代码补丁，由外部独立验收。"
        )


TASKS = (
    Task(
        "JP-001",
        "旧答卷兼容提示词版本",
        "3e100ffb3ff94d92e8dbdf57d618ed244058bccc",
        "TestPromptVersion",
        ("quiz_models.py",),
        "在答卷模型 Run 增加 prompt_version。历史记录缺字段时按 1 读取并写回；"
        "显式版本只接受正整数并能 JSON 往返。拒绝布尔、浮点、字符串、空值及非正数。"
        "保留 UTC 时间、答案唯一性等已有校验。",
        workbench_layout=True,
    ),
    Task(
        "JP-002",
        "分块 JSON 请求限长与重复字段保护",
        "5c68d41c44da56f19c1752b02233c68144fc4f10",
        "TestJsonBody",
        ("json_body.py",),
        "基于题库现有逻辑新增独立模块 json_body.py，暂不改调用方。提供 parse_unique_json(text)，"
        "拒绝任意层级重复键并抛 ValueError；提供异步 "
        "read_json_body(request, model, *, max_bytes, too_large, invalid)。"
        "对 FastAPI 请求按流累计原始字节，超限立即 HTTP 413 并用 too_large 作详情，"
        "恰好达到上限允许。支持 UTF-8 BOM，按传入 Pydantic 模型验证并返回实例。"
        "解码、重复键、JSON、递归深度和模型校验失败"
        "统一 HTTP 422，详情使用 invalid，不泄露原文。原题库预览不受影响。",
        workbench_layout=True,
    ),
    Task(
        "JP-003",
        "三模型对比与普通答卷分开留存",
        "bc319c503b53d22f8e041d89bcfabf1265755b8f",
        "TestRetention",
        ("quiz_models.py", "quiz_store.py"),
        "在 Run 加入可选 comparison_id，使用已有 Identifier 约束，缺省或 null 视为普通答卷。"
        "调整 quiz_store._trim_runs，普通记录保留最新 10 条及每个在用题库最新 1 条，取并集。"
        "所有带对比编号的记录另保留最新 24 条，互不挤占。_runs 按 seq 降序最多读取 54 条。"
        "兼容旧记录和空库，沿用现有事务，不改 API 或模型调用。",
        workbench_layout=True,
    ),
    Task(
        "JP-004",
        "开放题评审分档与原文保真",
        "d47467c616def5481522f92d533209a87c88fedd",
        "TestJudgeGrade",
        ("quiz_models.py",),
        "在 quiz_models.py 增加独立的 JudgeGrade Pydantic 模型，沿用 _Record 的严格校验和"
        "禁止额外字段。id 复用 Identifier，score 仅允许数值 0、0.5、1（拒绝布尔、字符串），"
        "reason 去首尾空白后 1 至 400 字且须含中文，evidence 为 1 至 300 字的原文，必须含"
        "非空白字符，首尾空格和换行须逐字保留。暂不修改 Run 和调用方，兼容历史答卷。",
        workbench_layout=True,
    ),
    Task(
        "JP-005",
        "识别按模型删除后保留的对比规模",
        "485ff3af8a8cc8bc663e7e25e05b5a7992319516",
        "TestComparisonSize",
        ("quiz_store.py",),
        "只实现读取端，不改删除或启动逻辑。在 quiz_store._store 创建单行标记表 "
        "comparison_remainder(id=1, comparison_id TEXT, size INTEGER)，size 仅允许 8 或 16。"
        "在 RunHistory 增加可选 comparison_size，read_runs 仅在标记轮次匹配最新一条带 "
        "comparison_id 的记录时返回此标记值。忽略普通记录，不以现有记录条数猜测完成情况。"
        "无标记、轮次不匹配或无对比时序列化结果省略该字段。保留历史记录顺序。",
        workbench_layout=True,
    ),
)


def command(root: Path, *args: str, timeout: int = 60) -> bytes:
    return subprocess.run(args, cwd=root, capture_output=True, check=True, timeout=timeout).stdout


def base_commit(task: Task) -> str:
    return command(_ROOT, "git", "rev-parse", task.reference + "^").decode().strip()


def export_snapshot(root: Path, commit: str) -> None:
    archive = command(_ROOT, "git", "archive", "--format=zip", commit)
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        files.extractall(root)


def _configure_snapshot_whitespace(root: Path) -> None:
    """保留历史副本的换行字节，仅在索引和工作区均为纯 CRLF 时按行尾解释 CR。"""
    entries = command(root, "git", "ls-files", "--eol", "-z")
    endings = {tuple(row.split(None, 2)[:2]) for row in entries.split(b"\0") if row}
    endings.discard((b"i/-text", b"w/-text"))
    endings.discard((b"i/none", b"w/none"))
    if endings != {(b"i/crlf", b"w/crlf")}:
        return
    # 保留继承的额外检查。cr-at-eol 不会放过 CR 之前的空格、制表符和空行。
    current = command(root, "git", "config", "--get", "--default", "", "core.whitespace")
    rules = current.decode("utf8").strip()
    updated = f"{rules},cr-at-eol" if rules else "cr-at-eol"
    command(root, "git", "config", "--local", "core.whitespace", updated)


def _workspace_documents() -> dict[str, bytes]:
    archive = command(_ROOT, "git", "archive", "--format=zip", DOCUMENT_REVISION, "--", *_DOCUMENTS)
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        return {name: files.read(name) for name in _DOCUMENTS}


def _prepare_workbench_layout(root: Path, task: Task) -> None:
    """仅在作答副本调整包名。冻结生产文件、依赖及判分副本不做文本转换。"""
    rules = (root / "AGENTS.md").read_bytes()
    newline = b"\r\n" if b"\r\n" in rules else b"\n"
    remainder = rules.replace(newline, b"")
    if b"\n" in remainder or b"\r" in remainder:
        raise ValueError("题目规则的行尾不一致")
    (root / "core").rename(root / "workbench")
    for path in root.rglob("*"):
        if path.suffix not in (".py", ".md") or not path.is_file():
            continue
        if path.relative_to(root).as_posix() in task.production_paths:
            continue
        original = path.read_bytes()
        updated = _PACKAGE_REFERENCE.sub(b"workbench", original)
        if updated != original:
            path.write_bytes(updated)

    # Git 归档行尾受宿主配置影响。只匹配样本的纯行尾，不改仓库或放宽空白检查。
    for name, content in _workspace_documents().items():
        (root / name).write_bytes(content.replace(b"\r\n", b"\n").replace(b"\n", newline))


def prepare(root: Path, base: str, task: Task) -> None:
    """只提供单一代码快照，没有远程、修复提交或评分文件。"""
    export_snapshot(root, base)
    if task.workbench_layout:
        _prepare_workbench_layout(root, task)
    command(root, "git", "init", "-q")
    command(root, "git", "config", "core.autocrlf", "false")
    command(root, "git", "add", ".")
    _configure_snapshot_whitespace(root)
    command(
        root,
        "git",
        "-c",
        "user.name=Benchmark",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "题目起点",
        "--no-gpg-sign",
    )
    command(root, "uv", "sync", "--locked", "--offline", "--link-mode", "copy", timeout=180)


def extract_patch(root: Path, task: Task) -> bytes:
    paths = task.production_paths
    command(root, "git", "add", "-A")
    changed = command(root, "git", "diff", "--cached", "--name-only", "-z", "--no-renames", "HEAD")
    for name in changed.decode().strip("\0").split("\0"):
        path = Path(name)
        if not name:
            continue
        if (root / name).is_symlink() or (root / name).resolve().parent != root / path.parent:
            raise ValueError("补丁包含重定向")
        if name in paths or name in (task.backend_guide, "tests/README.md"):
            continue
        if path.parent == Path("tests") and path.match("test_*.py"):
            if not command(root, "git", "ls-tree", "HEAD", "--", name):
                continue
        raise ValueError("补丁超出范围")
    # 由 Git 生成原题路径，避免文本替换误改补丁正文。
    return command(
        root,
        "git",
        "diff",
        "--cached",
        "--no-ext-diff",
        f"--relative={task.package}/",
        "--src-prefix=a/core/",
        "--dst-prefix=b/core/",
        "HEAD",
        "--",
        *paths,
    )


def checks(
    task: Task, commit: str, patch: bytes = b"", *, hidden_checks: Path = HIDDEN_CHECKS
) -> dict[str, bool]:
    parent = Path(gettempdir()) / "JobPilot"
    parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=parent, prefix="grade-") as folder:
        root = Path(folder)
        export_snapshot(root, commit)
        if patch:
            paths = (
                subprocess.run(
                    ["git", "apply", "--numstat", "-z", "-"],
                    input=patch,
                    cwd=root,
                    capture_output=True,
                    timeout=15,
                    check=True,
                )
                .stdout.decode()
                .rstrip("\0")
                .split("\0")
            )
            if any(
                row.split("\t", 2)[-1] not in {_BACKEND + f for f in task.files} for row in paths
            ):
                raise ValueError("评分补丁超出本题文件范围")
            subprocess.run(
                ["git", "apply", "--whitespace=nowarn", "-"],
                input=patch,
                cwd=root,
                capture_output=True,
                timeout=15,
                check=True,
            )
        hidden = root / "tests/test_swe_hidden.py"
        shutil.copyfile(hidden_checks, hidden)
        report = root / "results.xml"
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                f"tests/test_swe_hidden.py::{task.suite}",
                "--junitxml",
                str(report),
            ],
            cwd=root,
            capture_output=True,
            timeout=90,
            env={
                **os.environ,
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTHONPATH": "",
                "PYTEST_ADDOPTS": "",
                "LANGSMITH_TRACING": "false",
            },
        )
        if result.returncode not in (0, 1) or not report.is_file():
            raise RuntimeError("测试未正常结束")
        scores: dict[str, bool] = {}
        try:
            suite = ElementTree.parse(report)
        except ElementTree.ParseError as error:
            raise RuntimeError("验收报告损坏") from error
        for item in suite.iter("testcase"):
            key = item.attrib["name"]
            if key in scores or any(node.tag in ("error", "skipped") for node in item):
                raise RuntimeError("验收未完整运行")
            scores[key] = item.find("failure") is None
        if not scores or all(scores.values()) != (result.returncode == 0):
            raise RuntimeError("验收状态不一致")
        return scores
