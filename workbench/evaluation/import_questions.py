"""显式导入 LangChain Docs Q&A 公开样例，独立于本地评测和 Web 请求。"""

import argparse
import sys
from contextlib import closing
from datetime import UTC, datetime
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter
from uuid import UUID

from langsmith import Client, tracing_context
from langsmith.schemas import LangSmithInfo
from langsmith.utils import LangSmithError
from urllib3.util import Retry

from backend.config import get_development_settings
from workbench.evaluation.question_bank import (
    DATASET_NAME,
    MAX_BANK_BYTES,
    SHARE_ID,
    SOURCE_URL,
    Question,
    QuestionBank,
    get_question_path,
)
from workbench.logger.llm_log import get_llm_log_directory

_DATASET_ID = UUID("3f29798f-5939-4643-bd99-008ca66b72ed")


def _fetch_questions() -> list[Question]:
    # 空串显式禁用环境和个人配置中的认证。禁止重定向、.netrc 和会话 Cookie。
    with (
        tracing_context(enabled=False),
        closing(
            Client(
                api_url="https://api.smith.langchain.com",
                api_key="",
                workspace_id="",
                info=LangSmithInfo(),
                tracing_mode="langsmith",
                auto_batch_tracing=False,
                disable_prompt_cache=True,
                timeout_ms=(5_000, 15_000),
                retry_config=Retry(total=0),
            )
        ) as client,
    ):
        client.session.trust_env = False
        client.session.max_redirects = 0
        client.session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        dataset = client.read_shared_dataset(SHARE_ID)
        count = dataset.example_count
        if dataset.id != _DATASET_ID or dataset.name != DATASET_NAME:
            raise ValueError("公开题库身份不符")
        if count is None or count <= 0:
            raise ValueError("无法核实公开题库")

        questions = []
        # SDK 自动分页。多取一条以识别计数落后或分页重复。
        for row in client.list_shared_examples(SHARE_ID, limit=count + 1):
            if row.dataset_id != dataset.id:
                raise ValueError("题目不属于目标题库")
            questions.append(
                Question(
                    id=row.id,
                    question=(row.inputs or {}).get("question", ""),
                    answer=(row.outputs or {}).get("answer"),
                )
            )
        if len(questions) != count:
            raise ValueError("公开题库数量不符")
        return questions


def import_questions(directory: Path) -> int:
    """完整校验后同目录原子替换，失败时不覆盖上次快照。"""
    path = get_question_path(directory)
    bank = QuestionBank(
        name=DATASET_NAME,
        source_url=SOURCE_URL,
        questions=_fetch_questions(),
        imported_at=datetime.now(UTC),
    )
    data = bank.model_dump_json().encode("utf-8")
    if len(data) > MAX_BANK_BYTES:
        raise ValueError("题库过大")
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return len(bank.questions)


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    start = perf_counter()
    print("开始导入 LangChain Docs Q&A 公开题库。")
    try:
        count = import_questions(get_llm_log_directory(get_development_settings().logging))
    except (LangSmithError, OSError, RuntimeError, ValueError, TypeError) as error:
        elapsed = perf_counter() - start
        print(f"题库导入失败（{type(error).__name__}），耗时 {elapsed:.2f} 秒。", file=sys.stderr)
        return 1
    print(f"导入完成，共 {count} 题，耗时 {perf_counter() - start:.2f} 秒。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
