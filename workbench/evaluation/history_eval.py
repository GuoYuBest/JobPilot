"""显式运行一次虚构会话的本机 Gemma 摘要评测，不启动 Codex。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from langchain_core.callbacks import get_usage_metadata_callback
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, get_buffer_string

from backend.config import DevelopmentLogSettings, get_development_settings
from workbench.context.context_compression import estimate_tokens
from workbench.context.context_session import load_chat_history, save_chat_reply
from workbench.context.context_store import ContextStore
from workbench.logger import (
    configure_llm_logging,
    log_event,
    request_context,
    shutdown_llm_logging,
)
from workbench.models.codex_model import CodexChatModel
from workbench.models.material_selection import use_gemma_material
from workbench.workflow.chat_request import ChatRequest

_QUESTION = "核对离线导入任务 JP-472。约束为只读，禁止写入。请保留任务编号和明确限制。"
_ANSWER = (
    "JP-472 只读检查已完成，禁止写入。关键结果为发现 17 条重复记录，待核实来源字段。"
    "检查在虚构的本地样本中进行。重复记录只是候选，尚未执行合并，"
    "后续核实需要查明来源字段的生成步骤和采集批次。"
    "已核对样本中的表头和列顺序，未发现缺列。"
    "本次检查只覆盖给定样本，不能由此推断全部历史记录的质量。"
    "复核时仍应以原始来源字段为准，无法确定的记录继续保留。"
)
_CURRENT = "本轮只解释处理建议，保留原始样本。"


def _measure(folder: Path) -> dict[str, object]:
    if folder.resolve() != Path.home().resolve() or not folder.name.startswith("history-"):
        raise RuntimeError("评测任务库未隔离")
    settings = get_development_settings()
    if not settings.context.enabled:
        return {"status": "disabled"}
    configure_llm_logging(DevelopmentLogSettings(directory=folder))
    try:
        store = ContextStore(session_id="history-eval")
        with request_context() as prior:
            load_chat_history(
                store,
                ChatRequest(session_id=store.session_id, text=_QUESTION),
                prior,
                is_resume=False,
            )
            save_chat_reply(store, prior, _ANSWER)
        with (
            request_context() as current,
            use_gemma_material(True),
            get_usage_metadata_callback() as usage,
        ):
            log_event("request.started", "历史摘要评测开始")
            history = load_chat_history(
                store,
                ChatRequest(session_id=store.session_id, text=_CURRENT),
                current,
                is_resume=False,
            )
            messages: list[BaseMessage] = [
                SystemMessage("仅讨论，不使用工具。"),
                *history,
                HumanMessage(_CURRENT),
            ]
            before = estimate_tokens(get_buffer_string(messages, format="xml"))
            try:
                prepared = CodexChatModel(settings=settings, cache=False)._prepare_input(
                    messages, request_id=current, prefix="", schema_text=""
                )
            except (RuntimeError, ValueError, OSError) as error:
                return {
                    "status": "error",
                    "error": type(error).__name__,
                    "tokens_before": before,
                    "usage": usage.usage_metadata or None,
                }
            summary = store.get_summary()
            if not summary or prepared.summary_id != summary.summary_id:
                return {"status": "missing_summary", "tokens_before": before}
            facts = {key: key in summary.content for key in ("JP-472", "只读", "17", "来源字段")}
            verified = (
                store.messages_for_summary(summary.summary_id) == store.list_messages()[:2]
                and not store.usages_for_summary(summary.summary_id)
                and _CURRENT in prepared.prompt
                and summary.tokens_after == prepared.tokens
            )
            return {
                "status": "passed"
                if verified and all(facts.values()) and prepared.tokens < before
                else "failed",
                "model": summary.model,
                "facts": facts,
                "verified": verified,
                "tokens_before": before,
                "tokens_after": prepared.tokens,
                "usage": usage.usage_metadata or None,
            }
    finally:
        shutdown_llm_logging()


def evaluate_history() -> dict[str, object]:
    """任务库和日志为进程单例，用独立 Python 进程隔离，结果未知时不重发。"""
    parent = Path(gettempdir()) / "JobPilot"
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent, prefix="history-") as folder:
        run = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-c",
                "import json,sys; from pathlib import Path; "
                "from workbench.evaluation.history_eval import _measure; "
                "print(json.dumps(_measure(Path(sys.argv[1]))))",
                folder,
            ],
            env={**os.environ, "USERPROFILE": folder, "HOME": folder},
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            check=False,
        )
        if run.returncode:
            return {"status": "unconfirmed", "exit_code": run.returncode}
        try:
            report = json.loads(run.stdout)
        except ValueError:
            return {"status": "unconfirmed"}
        return report if isinstance(report, dict) else {"status": "unconfirmed"}
