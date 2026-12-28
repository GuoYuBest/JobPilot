import tomllib
from pathlib import Path

import pytest

from workbench.agents.prompts import sync_pilot_manager

_ROOT = Path(__file__).resolve().parents[1]


def test_registered_manager_loads_synced_prompt() -> None:
    project_config = _ROOT / ".codex" / "config.toml"
    manager = tomllib.loads(project_config.read_text(encoding="utf-8"))["agents"]["pilot_manager"]
    role_file = (project_config.parent / manager["config_file"]).resolve()
    assert role_file == _ROOT / "workbench" / "agents" / "pilot-manager.toml"
    role = tomllib.loads(role_file.read_text(encoding="utf-8"))
    prompt = role_file.parent / "prompts" / "pilot-manager.md"
    assert role["developer_instructions"] == prompt.read_text(encoding="utf-8")
    assert role["features"] == {
        "shell_tool": False,
        "apps": False,
        "plugins": False,
        "memories": False,
        "request_permissions_tool": False,
    }
    assert sync_pilot_manager.main(["--check"]) == 0


def test_registered_developer_loads_scoped_execution_prompt() -> None:
    project_config = _ROOT / ".codex" / "config.toml"
    roles = tomllib.loads(project_config.read_text(encoding="utf-8"))["agents"]
    role_file = (project_config.parent / roles["pilot_developer"]["config_file"]).resolve()
    assert role_file == _ROOT / "workbench" / "agents" / "pilot-developer.toml"
    role = tomllib.loads(role_file.read_text(encoding="utf-8"))
    assert role["features"] == {
        "apps": False,
        "plugins": False,
        "memories": False,
        "request_permissions_tool": False,
    }
    prompt = role["developer_instructions"]
    fields = ("task_id", "call_id", "changed_paths", "checks", "reuse_review")
    assert all(field in prompt for field in fields)
    assert "自检不能代替独立测试与只读审查" in prompt


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_manager_prompt_drift_check_is_read_only_and_sync_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    newline: str,
) -> None:
    prompt = '# 范围 📄\n\n写出 `C:\\temp\\report.md` 和 `"""引号"""`，保留 \u0085\u2028\u2029。\n'
    source = tmp_path / "pilot-manager.md"
    source.write_text(prompt, encoding="utf-8")
    target = tmp_path / "pilot-manager.toml"
    original = (
        "# 手写设置\n"
        "# BEGIN GENERATED INSTRUCTIONS\n"
        'developer_instructions = "旧正文"\n'
        "# END GENERATED INSTRUCTIONS\n"
        "\n[features]\n"
        "shell_tool = false # 保留注释\n"
    )
    target.write_bytes(original.replace("\n", newline).encode("utf-8"))
    monkeypatch.setattr(sync_pilot_manager, "_SOURCE", source)
    monkeypatch.setattr(sync_pilot_manager, "_TARGET", target)

    initial_bytes = target.read_bytes()
    assert sync_pilot_manager.main(["--check"]) == 1
    assert "尚未同步" in capsys.readouterr().err
    assert target.read_bytes() == initial_bytes
    assert sync_pilot_manager.main([]) == 0
    updated = target.read_text(encoding="utf-8")
    assert tomllib.loads(updated) == {
        "developer_instructions": prompt,
        "features": {"shell_tool": False},
    }
    assert updated.startswith("# 手写设置\n")
    assert updated.endswith("shell_tool = false # 保留注释\n")
    assert target.read_bytes() == updated.replace("\n", newline).encode("utf-8")
    assert sync_pilot_manager.main(["--check"]) == 0
    timestamp = target.stat().st_mtime_ns
    assert sync_pilot_manager.main([]) == 0
    assert target.stat().st_mtime_ns == timestamp


def test_manager_prompt_sync_does_not_remove_settings_from_generated_area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "pilot-manager.md"
    source.write_text("项目经理\n", encoding="utf-8")
    target = tmp_path / "pilot-manager.toml"
    target.write_text(
        "# BEGIN GENERATED INSTRUCTIONS\n"
        'developer_instructions = "旧正文"\n'
        'model = "test-model"\n'
        "# END GENERATED INSTRUCTIONS\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sync_pilot_manager, "_SOURCE", source)
    monkeypatch.setattr(sync_pilot_manager, "_TARGET", target)

    initial_bytes = target.read_bytes()
    assert sync_pilot_manager.main([]) == 1
    assert "只允许单行提示词设置" in capsys.readouterr().err
    assert target.read_bytes() == initial_bytes


def test_manager_prompt_sync_repairs_invalid_generated_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "pilot-manager.md"
    source.write_text("项目经理\n", encoding="utf-8")
    target = tmp_path / "pilot-manager.toml"
    target.write_text(
        "# BEGIN GENERATED INSTRUCTIONS\n"
        'developer_instructions = "缺少结束引号\n'
        "# END GENERATED INSTRUCTIONS\n"
        "\n[features]\nshell_tool = false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sync_pilot_manager, "_SOURCE", source)
    monkeypatch.setattr(sync_pilot_manager, "_TARGET", target)

    initial_bytes = target.read_bytes()
    assert sync_pilot_manager.main(["--check"]) == 1
    assert target.read_bytes() == initial_bytes
    assert sync_pilot_manager.main([]) == 0
    assert tomllib.loads(target.read_text(encoding="utf-8")) == {
        "developer_instructions": "项目经理\n",
        "features": {"shell_tool": False},
    }
