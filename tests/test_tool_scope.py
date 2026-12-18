"""路径定位只扩大项目内合法写法，不扩大工具可读文件集合。"""

import subprocess
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.tools.tool_cache import make_stamp, record_reads
from workbench.tools.tool_scope import (
    ToolError,
    check_path,
    list_sources,
    normalize_path,
    read_locked_versions,
    read_text,
    require_source,
    resolve_paths,
    source_scope,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "backend/lib").mkdir(parents=True)
    (tmp_path / "backend/empty").mkdir()
    (tmp_path / "backend/a.py").write_bytes(b"class A:\r\n    pass\r")
    (tmp_path / "backend/lib/b.py").write_text("x = 1\n", encoding="utf8")
    (tmp_path / "backend/lib/secret.py").write_text("private", encoding="utf8")
    (tmp_path / "README.md").write_text("demo", encoding="utf8")
    return tmp_path


def test_relative_absolute_and_directory_selections(root: Path) -> None:
    paths = ["backend/a.py", "backend/lib/b.py"]
    with source_scope(), patch("subprocess.run", wraps=subprocess.run) as git:
        for name in (
            "backend/a.py",
            r".\backend\a.py",
            "backend/./a.py",
            str(root / "backend/a.py"),
        ):
            assert normalize_path(root, name) == "backend/a.py"
            assert check_path(root, name).startswith("backend/a.py readable")
            assert require_source(root, name) == root / "backend/a.py"
            assert resolve_paths(root, name) == paths[:1]
        assert resolve_paths(root, ".") == ["README.md", *paths]
        for directory in (r".\backend", "backend/", "./backend", str(root / "backend")):
            assert check_path(root, directory) == "backend directory files=2"
            assert resolve_paths(root, directory) == paths
        assert resolve_paths(root, "backend/**/*.py") == paths
        assert resolve_paths(root, "backend/*.py") == paths[:1]
        assert resolve_paths(root, "backend/?*.py") == paths[:1]
        assert resolve_paths(root, "backend/*/*.py") == paths[1:]
        assert resolve_paths(root, "**/lib/**/b.py") == paths[1:]
        assert resolve_paths(root, r"backend\lib\?.py") == paths[1:]
        assert check_path(root, "**/b.py") == "matched files=1"
        assert check_path(root, "backend/empty") == "backend/empty directory files=0"
        assert git.call_count == 1


def test_missing_probe_is_normal_but_explicit_read_fails(root: Path) -> None:
    with source_scope():
        for missing in (
            "tests",
            "tests/example.py",
            "backend/none",
            "backend/none/*.py",
            "backend/no*.py",
        ):
            assert check_path(root, missing) == ""
            assert resolve_paths(root, missing) == []
        with pytest.raises(ToolError, match="not_found") as absent:
            read_text(root, "backend/none.py")
        assert absent.value.detail and "backend/none" not in absent.value.detail
        with pytest.raises(ToolError, match="invalid_path"):
            require_source(root, "backend")


def test_lexical_scope_and_private_paths(root: Path) -> None:
    outside = str(root.parent / "elsewhere.py")
    with (
        patch("subprocess.run", side_effect=AssertionError),
        patch("os.scandir", side_effect=AssertionError),
    ):
        for path in (
            "",
            " ",
            "../backend/a.py",
            r"backend\..\backend\a.py",
            str(root / ".." / "x.py"),
            outside,
            "C:relative.py",
            r"\\host\share\file.py",
            r"\\?\C:\foo.py",
            r"\\.\NUL",
            "backend/nul.txt",
            "backend/COM2.py",
            "backend/a.py:data",
            "backend/a.py.",
            "backend/a.py ",
            "backend/\0x",
            ".env",
            ".git/HEAD",
            "backend/.private/*",
            "backend/lib/secret.py",
            "workbench/evaluation/swe_checks.py.txt",
            "tests/test_swe_hidden.py",
            "backend/config/settings.json",
            "output/tests/log.txt",
            "backend/venv/lib",
        ):
            with pytest.raises(ToolError, match="invalid_path") as caught:
                check_path(root, path)
            assert "elsewhere" not in caught.value.detail and "secret.py" not in caught.value.detail


def test_link_and_exclusion_cannot_become_a_search_miss(root: Path) -> None:
    (root / "backend/alias.py").hardlink_to(root / "backend/a.py")
    with source_scope():
        assert list_sources(root) == ["README.md", "backend/lib/b.py"]
        for path in ("backend/a.py", "backend/alias.py", "backend/ali*.py", "backend/lib/sec*.py"):
            for probe in (check_path, resolve_paths):
                with pytest.raises(ToolError, match="access_denied"):
                    probe(root, path)


def test_manifest_is_per_batch_and_content_is_refreshed(root: Path) -> None:
    with source_scope():
        assert "backend/a.py" in list_sources(root)
        with record_reads() as reads:
            text = read_text(root, r".\backend\a.py")
            assert text == "class A:\n    pass\n"
            assert reads == {"backend/a.py": sha256(text.encode()).hexdigest()}
            (root / "backend/a.py").write_text("changed", encoding="utf8")
            assert read_text(root, "backend/a.py") == "changed"
            assert reads == {"backend/a.py": ""}
        (root / "backend/new.py").write_text("new", encoding="utf8")
        (root / "backend/alias.py").hardlink_to(root / "backend/a.py")
        with pytest.raises(ToolError, match="access_denied"):
            resolve_paths(root, "backend/a.py")
    with source_scope():
        assert "backend/new.py" in list_sources(root)
        assert "backend/a.py" not in list_sources(root)


def _track_lock(root: Path, content: str) -> Path:
    path = root / "uv.lock"
    path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "--", "uv.lock"], cwd=root, check=True)
    return path


def test_lock_summary_is_separate_from_sources_and_cache(root: Path) -> None:
    _track_lock(
        root,
        """
[[package]]
name = "demo-lib"
version = "1.0"
source = { registry = "https://example.invalid/" }
dependencies = [{ name = "hidden" }]
[[package]]
name = "demo_lib"
version = "1.0"
source = { editable = "../local" }
[[package]]
name = "demo-lib"
version = "1.2.3+cu130"
extra = "private-value"
""",
    )
    with source_scope(), patch("subprocess.run", wraps=subprocess.run) as git:
        files = list_sources(root)
        assert "uv.lock" not in files
        with record_reads() as reads:
            summary = read_locked_versions(root)
            assert summary.splitlines() == [
                'name = "demo-lib" version = "1.0"',
                'name = "demo-lib" version = "1.2.3+cu130"',
            ]
            assert reads == {"uv.lock": sha256(summary.encode()).hexdigest()}
            assert make_stamp(files, reads) is None
        with pytest.raises(ToolError, match="invalid_path"):
            read_text(root, "uv.lock")
        for path in ("uv.lock", "*.lock", "**/*.lock"):
            with pytest.raises(ToolError, match="access_denied"):
                resolve_paths(root, path)
        assert git.call_count == 1


def test_only_tracked_regular_root_lock_accepted(root: Path) -> None:
    content = '[[package]]\nname = "demo"\nversion = "1"'
    (root / "backend/uv.lock").write_text(content, encoding="utf-8")
    with pytest.raises(ToolError, match="not_found"):
        read_locked_versions(root)
    (root / "uv.lock").write_text(content, encoding="utf-8")
    with pytest.raises(ToolError, match="access_denied"):
        read_locked_versions(root)
    path = _track_lock(root, content)
    with source_scope():
        assert read_locked_versions(root) == 'name = "demo" version = "1"'
        path.write_bytes(b" " * (2 * 1024 * 1024 + 1))
        with pytest.raises(ToolError, match="read_failed"):
            read_locked_versions(root)
        (root / "alias.txt").hardlink_to(path)
        with pytest.raises(ToolError, match="access_denied"):
            read_locked_versions(root)


def test_invalid_lock_has_no_empty_or_partial_success(root: Path) -> None:
    valid = b'[[package]]\nname = "demo"\nversion = "1"\n'
    path = _track_lock(root, "")
    with source_scope(), record_reads() as reads:
        for raw in (
            b"",
            b"\xff",
            b"package = []",
            b"package = [1]",
            b'package = "private-value"',
            valid + b"[[package]]",
            valid + b'[[package]]\nname = "private-value"\nversion = 1',
            valid + b'[[package]]\nname = "../private-value"\nversion = "1"',
            valid + b'[[package]]\nname = "demo"\nversion = "https://example.invalid/"',
            valid + b"invalid = private-value",
        ):
            path.write_bytes(raw)
            with pytest.raises(ToolError, match="parse_failed") as error:
                read_locked_versions(root)
            assert not error.value.detail and not reads
