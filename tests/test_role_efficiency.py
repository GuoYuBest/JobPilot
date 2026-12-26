"""检查角色提示中的自检边界与交接证据要求。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables.config import ensure_config

from workbench.agents.prompts.project_manager import REQUIREMENT_RULES
from workbench.agents.prompts.shared_rules import (
    CODE_QUALITY_RULES,
    SELF_CHECK_RULES,
    WORKBENCH_RULES,
)
from workbench.agents.role_prompts import Role, role_instructions
from workbench.context.project_context import ProjectContext, load_project_documents
from workbench.workflow.intent import role_dispatch
from workbench.workflow.intent.intent_recognition import IntentDecision, Target


def test_refactoring_stays_within_authorized_role_and_scope() -> None:
    assert "最简单实现" in CODE_QUALITY_RULES and "优先复用" in CODE_QUALITY_RULES
    assert "同一行为只保留一套逻辑" in CODE_QUALITY_RULES
    assert any(
        "避免" in sentence and "抽象" in sentence for sentence in CODE_QUALITY_RULES.split("。")
    )
    assert "范围外问题只报告" in CODE_QUALITY_RULES and "不为清理另行扫库" in CODE_QUALITY_RULES
    for phase in (None, "document", "breakdown"):
        manager = role_instructions(Role.PROJECT_MANAGER, phase)
        assert "界定必要的重构范围" in manager
        assert "不自行派发任务、修改代码或批准上线" in manager
    for role in Role:
        prompt = role_instructions(role, None)
        assert ("主动重构" in prompt) == (role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER))
        assert ("验证重构前后" in prompt) == (role == Role.TEST_ENGINEER)
        assert ("检查冗余" in prompt) == (role == Role.CODE_REVIEWER)
    assert "在授权范围内主动重构本次改动涉及的重复或违规实现" in SELF_CHECK_RULES
    assert "核实引用后清理无用代码" in SELF_CHECK_RULES
    assert "仅在影响本次交付时调整相关依赖" in SELF_CHECK_RULES
    review = role_instructions(Role.CODE_REVIEWER, "review")
    assert "有证据且能定位到原开发编号的阻断性代码问题" in review


def test_only_developers_receive_limited_self_check_guidance() -> None:
    for role in Role:
        is_developer = role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
        for phase in (None, "document", "breakdown", "task", "repair", "test", "review"):
            prompt = role_instructions(role, phase)
            assert prompt.count(SELF_CHECK_RULES) == int(is_developer)
    assert "首个补丁前对照验收与反例" in SELF_CHECK_RULES
    assert "核实目标原文、已有约束和调用方类型" in SELF_CHECK_RULES
    assert "摘录不全只补查缺口，不猜省略行" in SELF_CHECK_RULES
    assert "相关实现和必要用例合为最小完整补丁" in SELF_CHECK_RULES
    assert "按诊断和实际差异区分代码、参数及环境问题" in SELF_CHECK_RULES
    assert "只修已定位的本项缺陷，不放宽断言或类型检查" in SELF_CHECK_RULES
    assert "同次自检已确认个别检查用错参数" in SELF_CHECK_RULES
    assert "代码、环境、依赖和范围未变" in SELF_CHECK_RULES
    assert "只补失败和未执行项" in SELF_CHECK_RULES
    assert "结果未知不重试" in SELF_CHECK_RULES
    assert "自检不替代独立测试，返修后全部重测" in SELF_CHECK_RULES


def test_concise_reports_preserve_independent_evidence() -> None:
    assert "等价输入合列并写清每项预期" in REQUIREMENT_RULES
    for role in Role:
        prompt = role_instructions(role, None)
        assert "已核实路径和符号" in prompt
        assert "各字段保留所需证据，摘要不复述明细" in prompt
        assert "无执行证据不得声称已操作" in prompt
    assert "实际运行并全部通过" in role_instructions(Role.TEST_ENGINEER, "test")
    assert "不得执行修复、运行测试" in role_instructions(Role.CODE_REVIEWER, "review")


def test_verified_workbench_rules_only_reduce_repeated_shared_instructions() -> None:
    context = ProjectContext(
        workbench=True, modules=(), include_architecture=False, include_acceptance=False
    )
    rules = load_project_documents(Role.PROJECT_MANAGER, context)[0].replace("\r\n", "\n")
    for role, phase in (
        (Role.PROJECT_MANAGER, "document"),
        (Role.PROJECT_MANAGER, "breakdown"),
        (Role.BACKEND_DEVELOPER, "task"),
        (Role.FRONTEND_DEVELOPER, "repair"),
        (Role.TEST_ENGINEER, "test"),
        (Role.CODE_REVIEWER, "review"),
    ):
        original = role_instructions(role, phase)
        concise = role_instructions(role, phase, workbench_rules=rules)
        assert len(concise) < len(original)
        for section in original.split("\n\n"):
            if section not in WORKBENCH_RULES:
                assert concise.count(section) == 1
        assert "修改或测试须宿主本次明确授权" in concise
        assert "无执行证据不得声称已操作" in concise
        assert ("CRITICAL" in original) == ("CRITICAL" in concise)
        assert (
            role_instructions(role, phase, workbench_rules=rules.replace("\n", "\r\n")) == concise
        )
        for other in (
            rules.replace("禁止重复或改名转发", "规则变更"),
            rules.partition("## 日志规则")[0],
            rules + "\n## 未核实的新增章节\n",
        ):
            assert role_instructions(role, phase, workbench_rules=other) == original
        assert role_instructions(role, None, workbench_rules=rules) == role_instructions(role, None)


@pytest.mark.parametrize(
    "restriction", [None, "posix", "read_only", "warm", "fork", "evaluation", "exclusive"]
)
def test_windows_frontend_checks_require_an_authorized_stage(
    monkeypatch: pytest.MonkeyPatch, restriction: str | None
) -> None:
    from workbench.models import role_contract

    platform = "posix" if restriction == "posix" else "nt"
    monkeypatch.setattr(role_contract, "os", SimpleNamespace(name=platform))
    monkeypatch.setattr(role_contract, "in_evaluation", lambda: restriction == "evaluation")
    evidence = object() if restriction == "exclusive" else None
    monkeypatch.setattr(role_contract, "current_evidence", lambda: evidence)
    for role, phase, is_eligible in (
        (Role.FRONTEND_DEVELOPER, "task", True),
        (Role.FRONTEND_DEVELOPER, "repair", True),
        (Role.TEST_ENGINEER, "task", True),
        (Role.TEST_ENGINEER, "test", True),
        (Role.FRONTEND_DEVELOPER, "test", False),
        (Role.FRONTEND_DEVELOPER, None, False),
        (Role.TEST_ENGINEER, "repair", False),
        (Role.BACKEND_DEVELOPER, "task", False),
        (Role.PROJECT_MANAGER, "document", False),
        (Role.CODE_REVIEWER, "review", False),
    ):
        rules, _ = role_contract.build_role_contract(
            role,
            phase,
            can_write=restriction != "read_only",
            standard_tools=True,
            fork=restriction == "fork",
            warm=restriction == "warm",
            single_development=True,
        )
        is_expected = is_eligible and restriction is None
        assert rules.count("--test-isolation=none") == int(is_expected), (role, phase)
        if is_expected:
            assert "仅在授权范围内" in rules and "tsc --noEmit" in rules
            assert "不替代交付隔离测试或 Vite 构建" in rules
            assert "EPERM 报 blocked" in rules


def test_role_instructions_fit_actual_inputs_and_permissions() -> None:
    from workbench.models.role_contract import build_role_contract

    for role, phase, writable in (
        (Role.TEST_ENGINEER, "task", True),
        (Role.TEST_ENGINEER, "test", True),
        (Role.CODE_REVIEWER, "review", False),
        (Role.BACKEND_DEVELOPER, "task", False),
        (Role.BACKEND_DEVELOPER, "task", True),
        (Role.FRONTEND_DEVELOPER, "task", True),
        (Role.BACKEND_DEVELOPER, "repair", True),
    ):
        rules, schema = build_role_contract(
            role,
            phase,
            can_write=writable,
            standard_tools=True,
            fork=False,
            warm=False,
            single_development=True,
        )
        assert ("defects[].task_id 取自 development[].id" in rules) == (phase in ("test", "review"))
        assert ("status=defects" in rules) == (phase in ("test", "review"))
        assert ("环境异常或未知不算缺陷" in rules) == (phase == "test")
        assert ("显式列出每个失败节点" in rules) == (writable and role is Role.BACKEND_DEVELOPER)
        assert ("修改用原生补丁" in rules) == (
            writable and role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
        )
        check_shell = role is Role.CODE_REVIEWER or (
            writable and role is not Role.FRONTEND_DEVELOPER
        )
        assert ("结束所有原生 shell 命令" in rules) == check_shell
        warm_rules, _ = build_role_contract(
            role,
            phase,
            can_write=writable,
            standard_tools=True,
            fork=True,
            warm=True,
            single_development=True,
        )
        assert "结束所有原生 shell 命令" not in warm_rules
        for contract in (rules, warm_rules):
            assert ("新增需逐项复验的场景用独立测试函数" in contract) == (
                writable and role is Role.BACKEND_DEVELOPER
            )
            if writable and role is Role.BACKEND_DEVELOPER:
                assert "参数化失败提示仅供排查" in contract
                assert "勿为复验改写既有测试" in contract
            assert ("能共同验收则合并" in contract) == (
                writable and role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
            )
            assert ("单跑 Ruff、mypy 或 pytest" in contract) == ("verify_python" in contract)
            assert ("path 传 .py，tests 传 tests/ 下的 test_*.py" in contract) == (
                writable and role in (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER)
            )
        if not writable:
            assert "verify_python" not in rules and "修改、验证分开" not in rules
        if role is Role.FRONTEND_DEVELOPER:
            assert "pytest" not in rules
        if role is Role.TEST_ENGINEER and phase == "task":
            assert "handoff 填 null" in rules and "head_hunks" not in rules
        if phase == "review":
            assert "reuse_review" not in rules + schema and "git_diff" in rules


@pytest.mark.parametrize(
    ("role", "phase", "writable", "is_evaluation", "expected"),
    [
        (Role.TEST_ENGINEER, "test", True, False, True),
        (Role.TEST_ENGINEER, "test", True, True, False),
        (Role.TEST_ENGINEER, "test", False, False, False),
        (Role.TEST_ENGINEER, "task", True, False, False),
        (Role.BACKEND_DEVELOPER, "repair", True, False, False),
        (Role.CODE_REVIEWER, "review", False, False, False),
    ],
)
def test_missing_required_regression_is_attributable_only_in_daily_independent_test(
    monkeypatch: pytest.MonkeyPatch,
    role: Role,
    phase: str,
    writable: bool,
    is_evaluation: bool,
    expected: bool,
) -> None:
    from workbench.models import role_contract

    monkeypatch.setattr(role_contract, "in_evaluation", lambda: is_evaluation)
    rules, _ = role_contract.build_role_contract(
        role,
        phase,
        can_write=writable,
        standard_tools=True,
        fork=False,
        warm=False,
        single_development=True,
    )
    assert ("本轮必验项缺少用例或关键断言" in rules) is expected
    if expected:
        assert "status=defects、passed=false" in rules
        assert "原 task_id 和关联 case_ids" in rules
        assert "缺失的断言及预期结果，勿编造失败节点" in rules
        assert "尚未核实覆盖、归属不明或缺少外部执行条件时，不适用此规则" in rules


@pytest.mark.parametrize(
    "role,phase,can_write,planning_authorized,kind",
    [
        (Role.PROJECT_MANAGER, "document", False, True, "document"),
        (Role.PROJECT_MANAGER, "breakdown", False, True, "breakdown"),
        (Role.PROJECT_MANAGER, "document", False, False, None),
        (Role.PROJECT_MANAGER, "breakdown", False, False, None),
        (Role.PROJECT_MANAGER, None, False, True, None),
        (Role.BACKEND_DEVELOPER, "task", True, False, "backend"),
        (Role.FRONTEND_DEVELOPER, "task", True, False, "frontend"),
        (Role.BACKEND_DEVELOPER, "task", False, False, None),
        (Role.BACKEND_DEVELOPER, None, True, False, None),
        (Role.BACKEND_DEVELOPER, "repair", True, False, None),
        (Role.TEST_ENGINEER, "task", True, False, None),
        (Role.TEST_ENGINEER, "test", True, False, None),
        (Role.CODE_REVIEWER, "review", False, False, None),
    ],
)
@pytest.mark.parametrize("mode", ["standard", "no_standard_tools", "evaluation", "fork", "warm"])
def test_preflight_only_applies_to_authorized_daily_workbench_stages(
    monkeypatch: pytest.MonkeyPatch,
    role: Role,
    phase: str | None,
    can_write: bool,
    planning_authorized: bool,
    kind: str | None,
    mode: str,
) -> None:
    from workbench.models import role_contract

    monkeypatch.setattr(role_contract, "in_evaluation", lambda: mode == "evaluation")
    rules, schema = role_contract.build_role_contract(
        role,
        phase,
        can_write=can_write,
        standard_tools=mode != "no_standard_tools",
        fork=mode == "fork",
        warm=mode == "warm",
        single_development=True,
        planning_execution_authorized=planning_authorized,
        planning_development=role is Role.PROJECT_MANAGER,
    )
    _, original_schema = role_contract.build_role_contract(
        role,
        phase,
        can_write=can_write,
        standard_tools=False,
        fork=False,
        warm=False,
        single_development=True,
        planning_execution_authorized=planning_authorized,
        planning_development=role is Role.PROJECT_MANAGER,
    )
    daily_document = mode == "standard" and role is Role.PROJECT_MANAGER and phase == "document"
    assert (schema != original_schema) is daily_document
    assert ('"verification_phase"' in schema) is daily_document
    assert ("verification_phase=host_delivery" in rules) is daily_document
    is_developer = role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
    expects_self_check_recovery = can_write and is_developer and phase in ("task", "repair")
    assert ("首次运行相关测试前，核对验收、实际调用契约和断言" in rules) is (
        expects_self_check_recovery
    )
    if expects_self_check_recovery:
        assert "本轮已明确授权改变某项契约" in rules
        assert "保留仍适用的断言和覆盖" in rules
        assert "若验收要求开工验证，仍须在生产补丁前实际到达业务断言" in rules
        assert "对已定位且在授权内的缺陷，同轮修补并复验" in rules
        assert "已有宿主签收的断言失败按原复验限制处理" in rules
    if mode != "standard":
        kind = None
    assert (
        "仅当必须在改动生产实现前核实跨环境、执行身份、权限或测试夹具所影响的旧行为时" in rules
    ) is (kind in ("document", "breakdown"))
    assert ("仅当交接中的 requires_preflight=true 时" in rules) is (kind in ("backend", "frontend"))
    if role is Role.PROJECT_MANAGER and phase in ("document", "breakdown"):
        assert "当前项目经理只读规划，禁止改动文件或运行测试" in rules
    if kind == "document":
        assert "在 feasibility 记录核实的实际运行入口、夹具位置和改动前的业务现象" in rules
        assert "验收 when 写明所需环境、执行身份、权限及夹具前提" in rules
        assert "在 expected 写明可观察的验收结果" in rules
    elif kind == "breakdown":
        assert "在对应开发项 acceptance 和案例引用中保留已定稿的运行入口" in rules
    elif kind in ("backend", "frontend"):
        assert "改动生产实现前必须实跑一个已获准的最小节点" in rules
        assert "可先写最小回归测试或夹具" in rules
        assert "权限、初始化、工具异常或定位不足时停止" in rules
        assert "不据此断言旧业务行为" in rules
        assert "handoff.verification 记录同轮实测节点、结果及核实位置" in rules
        assert "受阻或失败时在 message 写已核实部分和缺口" in rules
        assert "最后一次改动后的自检或独立测试" in rules
        if kind == "backend":
            assert "用 run_tests 的 path 指定一个已获准的测试节点" in rules
        else:
            assert "没有已获准的单节点验证入口时填 blocked" in rules
            assert "勿用全量验证代替" in rules


@pytest.mark.parametrize("has_developer", [True, False])
def test_manager_preflight_requires_a_matched_development_role(
    monkeypatch: pytest.MonkeyPatch, has_developer: bool
) -> None:
    from workbench.models.role_contract import build_role_contract
    from workbench.workflow.intent.intent_router import match_roles

    manager = Role.PROJECT_MANAGER
    targets = [Target(role=Role.TEST_ENGINEER, capability="testing", optional=False)]
    if has_developer:
        targets.append(Target(role=Role.BACKEND_DEVELOPER, capability="backend", optional=False))
    decision = IntentDecision(intent="execution", summary="示例请求", targets=targets)
    roles = match_roles(decision)
    dispatch = role_dispatch.RoleDispatch(
        decision=decision,
        roles=roles,
        request_id="b" * 32,
        models={},
        text="执行示例请求",
        history=(),
        context=None,
        recorder=None,
        prepare_only=False,
        planning_execution_authorized=True,
    )

    def model(state: dict[str, object], *, context: ProjectContext | None) -> dict[str, object]:
        assert state["messages"] == [HumanMessage(content=dispatch.text)]
        config = ensure_config()["configurable"]
        assert config["jobpilot_execution_role"] is None
        assert config["jobpilot_planning_execution_authorized"] is True
        assert config["jobpilot_planning_development"] is has_developer
        rules, _ = build_role_contract(
            manager,
            config["jobpilot_phase"],
            can_write=False,
            standard_tools=True,
            fork=False,
            warm=False,
            single_development=True,
            planning_execution_authorized=config["jobpilot_planning_execution_authorized"],
            planning_development=config["jobpilot_planning_development"],
        )
        return {"messages": [AIMessage(content=rules)]}

    monkeypatch.setattr(role_dispatch, "is_request_tracked", lambda _: True)
    dispatch._agents[manager] = Mock(invoke=model)
    rules = dispatch.invoke(manager, "document")
    assert "宿主已核验本轮请求的执行授权" in rules
    assert "当前项目经理只读规划，禁止改动文件或运行测试" in rules
    assert ("在 feasibility 记录核实的实际运行入口" in rules) is has_developer
