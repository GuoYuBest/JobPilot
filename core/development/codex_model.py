"""将 LangChain 的单次聊天调用交给本机已登录的 Codex CLI。"""

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, override

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, get_buffer_string
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import ensure_config

from backend.config import DevelopmentSettings
from core.intent import ExecutionReport, WorkProposal
from core.logger import is_current_request, is_request_tracked, log_event
from core.logger.codex_events import CodexEvents
from core.roles import ROLE_REGISTRY, Role

from .event_stream import read_event_stream
from .execution_monitor import run_execution

CHILD_MARKER = "JOBPILOT_CODEX_CHILD"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_INSTRUCTIONS = (
    "你是 JobPilot 分派的单次子调用，不是入口主 Codex。下方 System 是角色指令，"
    "最后一条 Human 是本次用户原话。此前消息只用于理解指代，不继承执行授权。"
    "禁止再次调用 JobPilot、Codex、其他 Agent 或外部服务。禁止提交或推送。"
)


def _build_child_environment() -> dict[str, str]:
    """保留本机登录环境，不沿用 API 凭据或桌面父会话。"""
    env = os.environ.copy()
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CODEX_TOOL_CALL_ID",
        "CODEX_APP_TOOLS_PIPE_PATH",
        "CODEX_PERMISSION_PROFILE",
    ):
        env.pop(key, None)
    env[CHILD_MARKER] = "1"
    return env


class CodexChatModel(BaseChatModel):
    """未绑定角色的实例只能分类。执行权限取自 LangChain 本次调用的配置。"""

    settings: DevelopmentSettings
    role: Role | None = None

    @property
    @override
    def _llm_type(self) -> str:
        return "codex-cli"

    @override
    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if stop:
            raise ValueError("Codex CLI 不支持 stop 参数")
        if not self.settings.enabled or CHILD_MARKER in os.environ:
            raise RuntimeError("开发调用未启用或禁止递归调用")
        config = ensure_config().get("configurable", {})
        request_id = config.get("jobpilot_request_id")
        if not is_current_request(request_id):
            log_event("request.tracking.failed", "开发请求编号缺失或不一致", level=logging.ERROR)
            raise RuntimeError("无法核对本次 JobPilot 请求编号")
        executable = shutil.which(self.settings.codex_executable)
        if (
            not executable
            or not Path(executable).is_absolute()
            or (os.name == "nt" and Path(executable).suffix.lower() != ".exe")
        ):
            raise RuntimeError("未找到可用的 Codex CLI")

        granted = config.get("jobpilot_execution_role")
        can_write = (
            self.role is not None
            and ROLE_REGISTRY[self.role].can_execute
            and self.settings.allow_writes
            and granted is self.role
        )
        # 启用受管权限配置时，单独设置 --sandbox 可能仍沿用默认的只读权限。
        sandbox, profile = (
            ("workspace-write", ":workspace") if can_write else ("read-only", ":read-only")
        )
        command = [
            executable,
            "exec",
            "--ephemeral",
            "--json",
            "--color",
            "never",
            "--cd",
            str(_PROJECT_ROOT),
            "--sandbox",
            sandbox,
            "-c",
            f'default_permissions="{profile}"',
            "--disable",
            "apps",
            "--disable",
            "multi_agent",
            "-c",
            'approval_policy="never"',
            "-c",
            'web_search="disabled"',
            "-c",
            f'shell_environment_policy.set.{CHILD_MARKER}="1"',
        ]
        if self.role is None:
            command.extend(["--disable", "shell_tool", "-c", "project_doc_max_bytes=0"])
            instructions = "仅分类，不读取项目或调用工具。只返回完整 JSON。"
            model = self.settings.intent_model
        else:
            instructions = (
                "本次仅执行工作区内原始需求中属于本角色的部分，遵守实际沙箱限制。"
                "返回执行回执。实际完成才填 completed，权限或前置条件不足填 blocked，"
                "失败填 failed。message 写明实际改动、验证及未完成项。"
                "completed 必须在 reuse_review.checks 逐项列出来源 source、具体接口 interface、"
                "取舍 decision（reused 直接复用、extended 仅补缺口、rejected 不采用）、"
                "理由或缺口 reason、实际验证依据 verification（代码位置、测试及结果等）。"
                "LangChain 及其集成用 source=langchain，langchain_not_applicable_reason 填 null。"
                "确无适用场景时该字段写明原因，仍须列出核对过的项目、标准库或依赖接口。"
                "只运行测试可列出复用的测试入口和结果。禁止虚构依据。"
                "受阻或失败且依据不全时 reuse_review 填 null。"
                "若工作区只读，不尝试绕过，说明原因并给出具体修改建议。"
                if can_write
                else "本次只读，仅作分析或提供草案，禁止改动文件或运行测试。"
            )
            model = self.settings.role_model
        if model is not None:
            command.extend(["--model", model])
        prompt = _INSTRUCTIONS + instructions + "\n" + get_buffer_string(messages, format="xml")
        with TemporaryDirectory(prefix="jobpilot-codex-") as directory:
            output = Path(directory) / "reply.txt"
            is_analysis = (
                self.role is Role.PROJECT_MANAGER and config.get("jobpilot_work_plan") is True
            )
            if can_write or is_analysis:
                output_model = ExecutionReport if can_write else WorkProposal
                schema = Path(directory) / (
                    "execution-report.json" if can_write else "work-plan.json"
                )
                schema.write_text(
                    json.dumps(output_model.model_json_schema(mode="serialization")),
                    encoding="utf-8",
                )
                command.extend(["--output-schema", str(schema)])
            role = self.role
            log_event(
                "codex.requested",
                "请求调用 Codex CLI",
                stage="agent" if role else "intent",
                role=role,
                sandbox=sandbox,
            )
            command.extend(["--output-last-message", str(output), "-"])
            events = CodexEvents(role)
            payload = prompt.encode("utf-8")
            env = _build_child_environment()
            try:
                if can_write:
                    if not is_request_tracked(request_id):
                        log_event(
                            "request.tracking.failed", "执行前开发日志不可用", level=logging.ERROR
                        )
                        raise RuntimeError("无法核对本次 JobPilot 执行记录")
                    run_execution(
                        command,
                        prompt=payload,
                        cwd=_PROJECT_ROOT,
                        env=env,
                        events=events,
                        warning_seconds=self.settings.execution_silence_warning_seconds,
                    )
                else:
                    with read_event_stream(events.handle_line) as stream:
                        subprocess.run(
                            command,
                            input=payload,
                            cwd=_PROJECT_ROOT,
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
            answer = output.read_text(encoding="utf-8-sig").strip()
        if not answer:
            raise RuntimeError("Codex CLI 未返回答复")
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=answer))])
