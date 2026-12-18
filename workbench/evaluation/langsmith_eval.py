"""用 LangSmith 本地评测已执行的模拟工作流。只接收固定场景和白名单状态。"""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from uuid import NAMESPACE_URL, uuid5

from langsmith import Client, tracing_context
from langsmith.evaluation.evaluator import EvaluationResult, EvaluationResults
from langsmith.schemas import Example, LangSmithInfo

from workbench.evaluation.evaluation_store import CaseScore, WorkflowSample


@contextmanager
def local_client() -> Iterator[Client]:
    """覆盖环境中的远程端点、鉴权和追踪配置，禁用批处理、服务发现与 HTTP。"""
    client = Client(
        api_url="http://127.0.0.1:1",
        api_key="local-only",
        info=LangSmithInfo(),
        tracing_mode="langsmith",
        auto_batch_tracing=False,
        omit_traced_runtime_info=True,
        disable_prompt_cache=True,
    )
    with closing(client), tracing_context(enabled=False, client=client):
        client.session.adapters.clear()
        yield client


def _score_workflow(
    outputs: dict[str, object], reference_outputs: dict[str, object]
) -> EvaluationResults:
    return {
        "results": [
            EvaluationResult(key="assertions", score=int(outputs["assertions"] is True)),
            EvaluationResult(
                key="matched", score=int(outputs["states"] == reference_outputs["states"])
            ),
        ]
    }


def evaluate_cases(suite: str, samples: list[WorkflowSample]) -> list[CaseScore]:
    """在内存中比较各分支的状态序列，不再运行角色或读取历史请求。"""
    dataset = uuid5(NAMESPACE_URL, f"jobpilot/{suite}")
    cases = {sample.name: sample for sample in samples}
    if not cases or len(cases) != len(samples):
        raise ValueError("评测集为空或场景重复")
    examples = [
        Example(
            id=uuid5(dataset, row.name),
            dataset_id=dataset,
            inputs={"case": row.name},
            outputs={"states": row.expected},
        )
        for row in samples
    ]

    def replay(inputs: dict[str, str]) -> dict[str, object]:
        sample = cases[inputs["case"]]
        return {"assertions": sample.assertions, "states": sample.observed}

    with local_client() as client:
        results = client.evaluate(
            replay,
            data=examples,
            evaluators=[_score_workflow],
            upload_runs=False,
            disable_evaluator_tracing=True,
            max_concurrency=0,
            blocking=True,
        )
        remaining = {example.id: sample for example, sample in zip(examples, samples, strict=True)}
        scores = {}
        for row in results:
            sample = remaining.pop(row["example"].id, None)
            if sample is None or not row["run"] or row["run"].error:
                raise ValueError("本地评测返回未知、重复或失败的场景")
            feedback = row["evaluation_results"].get("results", [])
            values = {score.key: score.score for score in feedback}
            if (
                len(feedback) != 2
                or values.keys() != {"assertions", "matched"}
                or values["assertions"] != int(sample.assertions)
                or values["matched"] not in (0, 1)
            ):
                raise ValueError("本地评测分数缺失或异常")
            scores[sample.name] = CaseScore(**sample.model_dump(), matched=bool(values["matched"]))
        if remaining:
            raise ValueError("本地评测未返回全部场景")
    return [scores[sample.name] for sample in samples]
