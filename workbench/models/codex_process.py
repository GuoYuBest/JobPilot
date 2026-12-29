"""执行单次已核准的 Codex 调用，统一处理取消、监测、超时和结果不明。"""

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.config import DevelopmentSettings
from workbench.agents import Role
from workbench.context.context_compression import estimate_tokens
from workbench.logger import is_request_tracked, log_event
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_usage import TurnMeter, start_meter
from workbench.workflow.agent_settings import RoleEffort
from workbench.workflow.intent.task_state import MonitoringInterruptedError, UnconfirmedResultError
from workbench.workflow.intent.work_plan import DEVELOPERS
from workbench.workflow.task_store import check_cancellation

from .codex_workspace import build_child_environment, configured_codex_model, current_evaluation
from .event_stream import read_event_stream
from .execution_monitor import run_execution
from .swe_driver import (
    CODEX_EFFORT,
    PILOT_SANDBOX_MODE,
    PlanningStep,
    codex_effort,
    run_metered,
)


@dataclass(frozen=True, slots=True)
class CodexCall:
    settings: DevelopmentSettings
    request_id: str
    root: Path
    role: Role | None
    phase: str | None
    can_write: bool
    standard_tools: bool
    summarized: bool
    native_role: bool = False
    pilot_effort: RoleEffort | None = None

    def invoke(
        self,
        command: list[str],
        *,
        prompt: str,
        schema_text: str,
        shared: str,
        model: str | None,
        parts: dict[str, int] | None,
        metrics: dict[str, object] | None,
    ) -> str:
        request_id, root = self.request_id, self.root
        role, phase = self.role, self.phase
        can_write, standard_tools = self.can_write, self.standard_tools
        is_summarizer = phase == "summary"
        workspace = current_evaluation()
        evaluation = workspace is not None
        phased_role = self.native_role and phase is not None
        is_pilot = self.native_role and role is Role.PILOT
        sandbox = "workspace-write" if can_write else "read-only"
        if is_pilot:
            sandbox = PILOT_SANDBOX_MODE
        test_receipt_recovery = (
            phased_role
            and standard_tools
            and can_write
            and role is Role.TEST_ENGINEER
            and phase == "test"
            and not evaluation
        )
        with TemporaryDirectory(prefix="jobpilot-codex-") as directory:
            output = Path(directory) / "reply.txt"
            if schema_text:
                schema = Path(directory) / "output-schema.json"
                schema.write_text(schema_text, encoding="utf-8")
                command.extend(["--output-schema", str(schema)])
            check_cancellation(request_id)
            # 无显式参数时仅展示本机配置预期，不能据此更改命令、分派指标或用量。
            display_model = model
            if display_model is None:
                try:
                    display_model = configured_codex_model()
                except (OSError, ValueError, RuntimeError):
                    display_model = None
            log_event(
                "codex.requested",
                "请求调用 Codex CLI",
                model=display_model,
                model_source="requested" if model is not None else "configured",
                stage=None if is_summarizer else ("agent" if role else "intent"),
                role=role,
                sandbox=sandbox,
            )
            command.extend(["--output-last-message", str(output), "-"])
            events = CodexEvents(role)
            payload = prompt.encode("utf-8")
            if metrics is not None:
                metrics.update(
                    model=model,
                    effort=codex_effort(self.native_role, self.pilot_effort),
                    context_chars=len(prompt),
                )
            env = build_child_environment()
            try:
                if (
                    phase or can_write or self.summarized or standard_tools or is_pilot
                ) and not is_request_tracked(request_id):
                    log_event("request.tracking.failed", "开发流程监测中断", level=logging.ERROR)
                    raise MonitoringInterruptedError("无法核对本次开发流程记录")
                if evaluation or standard_tools or phased_role or is_pilot:
                    planning = None
                    if (
                        role is Role.PROJECT_MANAGER
                        and phase in ("document", "breakdown")
                        and not self.summarized
                        and shared
                        and not can_write
                    ):
                        planning = PlanningStep(
                            request_id,
                            phase,
                            estimate_tokens(prompt + schema_text),
                            self.settings.context.budget_tokens,
                        )
                    run_metered(
                        command,
                        standard_tools=standard_tools,
                        evaluation=evaluation,
                        native_role=self.native_role,
                        pilot_effort=self.pilot_effort,
                        runtime_root=(
                            workspace.root
                            if workspace and workspace.runtime_policy and standard_tools
                            else None
                        ),
                        evaluation_effort=CODEX_EFFORT,
                        prompt=payload,
                        shared=shared,
                        planning=planning,
                        cwd=root,
                        env=env,
                        events=events,
                        warning_seconds=self.settings.execution_silence_warning_seconds,
                        timeout=None if can_write else self.settings.timeout_seconds,
                        development_recovery_budget=(
                            self.settings.context.budget_tokens
                            if phased_role
                            and standard_tools
                            and (
                                test_receipt_recovery
                                or (
                                    can_write and role in DEVELOPERS and phase in ("task", "repair")
                                )
                                or (
                                    not can_write
                                    and role is Role.CODE_REVIEWER
                                    and phase == "review"
                                )
                            )
                            else None
                        ),
                        test_receipt_recovery=test_receipt_recovery,
                        meter=start_meter(
                            role.value if role else ("unknown" if is_summarizer else "intent"),
                            prompt,
                            parts=parts,
                        )
                        if evaluation
                        else TurnMeter(role.value if role else "unknown"),
                    )
                elif can_write:
                    run_execution(
                        command,
                        prompt=payload,
                        cwd=root,
                        env=env,
                        events=events,
                        warning_seconds=self.settings.execution_silence_warning_seconds,
                    )
                else:
                    with read_event_stream(events.handle_line) as stream:
                        subprocess.run(
                            command,
                            input=payload,
                            cwd=root,
                            env=env,
                            stdout=stream,
                            stderr=subprocess.DEVNULL,
                            timeout=self.settings.timeout_seconds,
                            check=True,
                            shell=False,
                        )
                if events.has_failed:
                    raise RuntimeError("Codex 本轮失败")
            except subprocess.TimeoutExpired:
                log_event("codex.timeout", "Codex CLI 调用超时", role=role, level=logging.WARNING)
                if is_summarizer or self.summarized:
                    raise UnconfirmedResultError("涉及摘要的模型调用超时，结果待核实") from None
                raise
            except subprocess.CalledProcessError as error:
                log_event(
                    "codex.failed",
                    "Codex CLI 异常退出",
                    role=role,
                    exit_code=error.returncode,
                    level=logging.ERROR,
                )
                raise
            try:
                answer = output.read_text(encoding="utf-8-sig").strip()
            except (OSError, UnicodeError) as error:
                raise UnconfirmedResultError("无法核实角色答复") from error
        if not answer:
            raise UnconfirmedResultError("Codex CLI 未返回答复")
        if phased_role or is_pilot:
            check_cancellation(request_id, in_flight=True)
        return answer
