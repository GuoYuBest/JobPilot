"""只在开发入口启用的本地资料排序。"""

import sqlite3
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from workbench.agents import Role
from workbench.context.project_context import ProjectContext, load_project_context
from workbench.retrieval.project_ranking import retrieval_session, select_sections


@pytest.fixture
def context(tmp_path: Path) -> ProjectContext:
    (tmp_path / "AGENTS.md").write_text("完整根规则", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "README.md").write_text(
        "# 测试\n## 测试临时目录\n独立目录\n## 通用约束\n固定要求\n"
        "## 监测接口\n[账单测试](test_invoice.py) 校对金额。参见 [明细](acceptance.md#计算)。\n"
        "## 离线验证\n无关执行说明\n## 邮箱\n邮箱内容\n",
        encoding="utf-8",
    )
    (tests / "acceptance.md").write_text(
        "# 验收\n## 计算\n| A10 | 总额 |\n## 明细\n| A11 | 保留 A10 |\n## 联系\n| B12 | 无关 |\n",
        encoding="utf-8",
    )
    return ProjectContext(root=tmp_path)


def test_rank_body_keep_explicit_links_rules_and_exclusions(context: ProjectContext) -> None:
    text = (
        "修改 workbench/monitor/backend/invoice_models.py，核对账单，离线验证，排除邮箱，另查 A11"
    )
    with (
        patch(
            "workbench.retrieval.project_ranking.extract_features",
            return_value=("邮箱", "联系", "账单"),
        ) as gemma,
        retrieval_session(text, "gemma"),
    ):
        result = load_project_context(Role.TEST_ENGINEER, context, query=text)
        for expected in (
            "完整根规则",
            "独立目录",
            "固定要求",
            "test_invoice.py",
            "| A10 |",
            "| A11 |",
        ):
            assert expected in result
        assert "邮箱内容" not in result and "B12" not in result
        gemma.assert_called_once_with(text)


def test_confirmed_workbench_path_only_skips_unrelated_default(context: ProjectContext) -> None:
    directory = context.root / "backend"
    directory.mkdir()
    (directory / "README.md").write_text("另一个同名目录", encoding="utf-8")
    role = Role.BACKEND_DEVELOPER
    with retrieval_session("修改 workbench/monitor/backend/rules.py", "gemma"):
        assert "另一个" not in load_project_context(role, context)
        with retrieval_session("内层规则请求", "rules"):
            assert "另一个" in load_project_context(role, context)
        assert "另一个" not in load_project_context(role, context)
        required = context.model_copy(update={"modules": ("backend",)})
        assert "另一个" in load_project_context(role, required)
    for mixed in (
        "修改 core/monitor/backend/rules.py",
        "核对 workbench/monitor/backend/ 和 backend/config/",
        "排除 workbench/monitor/backend/，只改日志",
        "勿改 workbench/monitor/backend/，只看接口",
        "别改 workbench/monitor/frontend/，只查版本",
        "仅检查以下目录之外的实现：workbench/monitor/backend/",
        "核对 workbench/monitor/frontend/，同步招聘平台服务",
        "举例 workbench/monitor/backend/，模块待定",
        "请勿修改 workbench/monitor/frontend/，只看接口",
        "调整 workbench/monitor/backend/ 和业务后端日志",
        "调整 workbench/monitor/frontend/，同时修改根目录 backend 模块",
    ):
        with retrieval_session(mixed, "gemma"):
            assert "另一个" in load_project_context(role, context)
    assert "另一个" in load_project_context(role, context)


def test_refresh_after_change_and_clear_between_requests(context: ProjectContext) -> None:
    path = context.root / "tests/README.md"
    text = "修改账单，核对金额"
    with patch(
        "workbench.retrieval.project_ranking.extract_features",
        return_value=("账单", "金额", "无效"),
    ) as gemma:
        with retrieval_session(text, "gemma"):
            for i in range(2):
                result = load_project_context(Role.TEST_ENGINEER, context, query=text)
                assert "test_invoice.py" in result
                assert ("更新后" in result) == bool(i)
                if i == 0:
                    path.write_text(
                        path.read_text(encoding="utf-8").replace("校对", "更新后校对"),
                        encoding="utf-8",
                    )
            assert gemma.call_count == 1
        with retrieval_session(text, "gemma"):
            load_project_context(Role.TEST_ENGINEER, context, query=text)
        assert gemma.call_count == 2


@pytest.mark.parametrize("mode", ["hybrid", "rerank"])
def test_reuse_same_scores_and_degrade_once(mode: str) -> None:
    ranker = Mock()
    ranker.scores.return_value = [0.95, 0.1]
    ranker.rerank.side_effect = RuntimeError("模拟不可用")
    with (
        patch("workbench.retrieval.semantic_rank.open_ranker", return_value=nullcontext(ranker)),
        patch(
            "workbench.retrieval.project_ranking.extract_features",
            side_effect=RuntimeError("模拟失败"),
        ) as gemma,
        retrieval_session("检查票据归档", mode),
    ):
        for _ in range(2):
            assert select_sections({"票据", "归档"}, ["票据归档", "无关内容"]) == {0}
        ranker.scores.assert_called_once()
        assert ranker.rerank.call_count == int(mode == "rerank")
        gemma.assert_called_once()
        ranker.scores.side_effect = RuntimeError("停止语义模型")
        assert select_sections({"票据", "归档"}, ["票据归档一", "无关内容"]) == {0}
        assert select_sections({"票据", "归档"}, ["票据归档二", "无关内容"]) == {0}
        assert ranker.scores.call_count == 2
    assert not select_sections({"票据", "归档"}, ["票据归档", "无关内容"])


def test_index_unavailable_preserves_title_selection(context: ProjectContext) -> None:
    text = "核对邮箱"
    old = load_project_context(Role.TEST_ENGINEER, context, query=text)
    with (
        patch("workbench.retrieval.project_ranking.extract_features", return_value=("邮箱",)),
        patch("workbench.retrieval.project_ranking._bm25", side_effect=sqlite3.OperationalError),
        retrieval_session(text, "gemma"),
    ):
        assert load_project_context(Role.TEST_ENGINEER, context, query=text) == old
