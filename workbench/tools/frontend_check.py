"""在受限验证进程中核对固定前端目录、工具链及各阶段的输入版本。"""

import hashlib
import json
import shutil
import stat
from pathlib import Path

from .check_tools import _execute
from .tool_scope import ToolError, require_repository

_FRONTEND = Path("workbench/monitor/frontend")
_SCRIPTS = {
    "test": "node --experimental-strip-types --test src/*.test.ts",
    "check": "tsc --noEmit",
    "build": "npm run check && vite build",
}


def _check_tree(directory: Path, *, top_level: bool = True, dependencies: bool = False) -> bytes:
    """本项目使用本地 npm 安装。链接、特殊文件及不完整的树不能按普通目录解析。"""
    digest = hashlib.sha256()
    for path in sorted(directory.iterdir()):
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ToolError("invalid_path")
        if stat.S_ISDIR(info.st_mode):
            if top_level and path.name == "dist":
                continue
            content = _check_tree(
                path,
                top_level=False,
                dependencies=dependencies or (top_level and path.name == "node_modules"),
            )
        elif stat.S_ISREG(info.st_mode):
            if not dependencies and info.st_nlink != 1:
                raise ToolError("invalid_path")
            if dependencies:
                content = f"{info.st_size}/{info.st_mtime_ns}".encode()
            else:
                with path.open("rb") as stream:
                    content = hashlib.file_digest(stream, "sha256").digest()
        else:
            raise ToolError("invalid_path")
        digest.update(path.name.encode() + b"\0" + content + b"\0")
    return digest.digest()


def _check_project(frontend: Path) -> None:
    for path in frontend.iterdir():
        if path.name.lower().startswith((".env", "vite.config.", "postcss.config.", ".postcssrc")):
            raise ToolError("unsupported_file")
    if (frontend / "public").exists():
        raise ToolError("unsupported_file")
    package = json.loads((frontend / "package.json").read_text("utf-8"))
    config = json.loads((frontend / "tsconfig.json").read_text("utf-8"))
    lock = json.loads((frontend / "package-lock.json").read_text("utf-8"))["packages"]
    if (
        package["name"] != "jobpilot-monitor"
        or package["scripts"] != _SCRIPTS
        or "postcss" in package
        or config["compilerOptions"]["strict"] is not True
        or not (frontend / "verify-build.ts").is_file()
        or not (frontend / "index.html").is_file()
    ):
        raise ToolError("unsupported_file")
    for name in ("typescript", "vite", "esbuild"):
        key = f"node_modules/{name}"
        installed = json.loads((frontend / key / "package.json").read_text("utf-8"))
        if installed["name"] != name or installed["version"] != lock[key]["version"]:
            raise ToolError("unavailable")


def verify_frontend(root: Path, *, step: str) -> str:
    """步骤由宿主单独注入，调用者不指定命令、目标或环境。"""
    from .frontend_build import build_frontend
    from .frontend_tests import check_frontend_types, run_frontend_tests

    action = {"tests": run_frontend_tests, "types": check_frontend_types, "build": build_frontend}
    if step not in action or root != Path(__file__).resolve().parents[2]:
        raise ToolError("access_denied")
    require_repository(root)
    frontend = root / _FRONTEND
    if frontend.resolve() != frontend or not frontend.is_dir():
        raise ToolError("invalid_path")
    executable = shutil.which("node")
    if not executable or not Path(executable).is_absolute():
        raise ToolError("unavailable")
    node = Path(executable).resolve()
    if node.is_relative_to(root) or node.name.lower() not in ("node", "node.exe"):
        raise ToolError("unavailable")
    before = _check_tree(frontend)
    try:
        _check_project(frontend)
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise ToolError("unsupported_file") from error
    code, version = _execute(frontend, [str(node), "--version"], git=False, timeout_seconds=5)
    if code or not version.startswith("v24."):
        raise ToolError("unavailable")
    result = action[step](frontend, node)
    if _check_tree(frontend) != before:
        raise ToolError("internal_error")
    return result + "\nsource=" + before.hex()
