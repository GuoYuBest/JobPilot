"""本机模型的岗位检索小样本检查。仅手动运行，全部岗位及查询均为虚构样例。"""

from __future__ import annotations

import os
from contextlib import closing
from typing import TYPE_CHECKING
from unittest.mock import patch

from langsmith import tracing_context
from qdrant_client import QdrantClient

from backend.config import load_settings
from backend.database import QdrantStore

if TYPE_CHECKING:
    from backend.retrieval import JobRetriever

# 两地均有客户现场交付岗位，每个城市另有五个干扰项。
_JOBS: tuple[tuple[int, str, str, str], ...] = (
    (1, "前沿部署工程师", "深圳", "驻厂对接制造系统，将大模型助手接入产线并上线验收。"),
    (2, "AI 售前架构师", "深圳", "面向制造客户演示方案，负责招投标、报价和技术答疑。"),
    (3, "知识库算法工程师", "深圳", "做企业文档切分、向量召回和重排，改进检索增强问答。"),
    (4, "移动游戏客户端开发", "深圳", "使用 Unity 和 C# 实现角色技能、战斗逻辑与动画。"),
    (5, "支付后端工程师", "深圳", "负责收银接口、交易幂等、退款和商户对账。"),
    (6, "语音算法工程师", "深圳", "优化会议语音识别、说话人分离与实时转写。"),
    (7, "前沿部署工程师", "上海", "常驻零售客户现场，打通门店系统，部署智能导购并验收。"),
    (8, "平台运维工程师", "上海", "维护 Kubernetes 集群，建设服务监控、告警和故障自愈。"),
    (9, "计算机视觉工程师", "上海", "训练工业相机图像检测模型，定位零件表面缺陷。"),
    (10, "数据仓库工程师", "上海", "用 Spark 开发离线数据管道，整合报表指标和分层数据。"),
    (11, "游戏图形工程师", "上海", "编写着色器，降低移动设备 GPU 渲染开销。"),
    (12, "推荐算法工程师", "上海", "优化信息流个性化排序，利用用户点击行为预测兴趣。"),
)

# 查询、城市约束、预期首位岗位编号。运行前指定，不根据检索结果调整。
_QUERIES: tuple[tuple[str, str | None, int], ...] = (
    ("FDE，去客户现场把 AI 应用接入现有业务并负责落地", "深圳", 1),
    ("Forward Deployed Engineer，负责客户现场系统集成和交付", "上海", 7),
    ("提高 RAG 问答质量，优化知识检索和 rerank", None, 3),
    ("想用 C# 开发手游里的人物招式和打斗玩法", None, 4),
    ("处理重复扣款、退钱和核对账单的服务端工作", None, 5),
    ("把多人开会的录音转成文字，区分是谁在发言", None, 6),
    ("负责 K8s 线上稳定性，服务出问题时能自动恢复", None, 8),
    ("用机器视觉找出工厂产品上的划痕和瑕疵", None, 9),
)


def _check_city_filter(retriever: JobRetriever) -> None:
    query = "前线部署工程师，驻场交付"
    for city in ("深圳", "上海", "成都"):
        expected = {job_id for job_id, _, location, _ in _JOBS if location == city}
        results = retriever.search(query, city=city, limit=len(_JOBS))
        if (
            len(results) != len(expected)
            or {job.id for job in results} != expected
            or any(job.city != city for job in results)
        ):
            raise AssertionError(f"{city}过滤结果与样本不符")
        print(f"{city}过滤通过，返回 {len(results)} 个岗位")


def _report_ranking(retriever: JobRetriever) -> None:
    first_misses: list[str] = []
    top_three_misses: list[str] = []
    titles = {job_id: title for job_id, title, _, _ in _JOBS}
    for index, (query, city, expected_id) in enumerate(_QUERIES, start=1):
        sample = f"Q{index:02}"
        results = retriever.search(query, city=city, limit=3)
        ids = [job.id for job in results]
        if len(ids) > 3 or len(set(ids)) != len(ids) or any(job_id not in titles for job_id in ids):
            raise AssertionError(f"{sample} 返回数量、编号或去重异常")
        if city and any(job.city != city for job in results):
            raise AssertionError(f"{sample} 混入异地岗位")
        if not ids or ids[0] != expected_id:
            first_misses.append(sample)
        if expected_id not in ids:
            top_three_misses.append(sample)
        ranked = "、".join(f"{job.id} {job.title}" for job in results) or "空结果"
        expected = f"{expected_id} {titles[expected_id]}"
        print(f"{sample} {city or '不限城市'}，预期 {expected}，实际 {ranked}")
    total = len(_QUERIES)
    for label, misses in (("首位", first_misses), ("前三", top_three_misses)):
        hits = total - len(misses)
        missed = "、".join(misses) or "无"
        print(f"{label}命中 {hits}/{total}（{hits / total:.1%}），未命中样本 {missed}")


def main() -> None:
    settings = load_settings()
    embedding = settings.embedding
    if not embedding.model or embedding.dimension is None or embedding.base_url is not None:
        raise ValueError("请配置本机嵌入模型和向量维度，验收不调用远程服务")

    # 在导入模型库之前启用离线模式，不改变用户的持久配置。
    with (
        patch.dict(os.environ, HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1"),
        tracing_context(enabled=False),
    ):
        from backend.embedding import open_embeddings
        from backend.retrieval import JobDocument, JobRetriever

        with closing(QdrantClient(":memory:")) as client, open_embeddings(settings) as embeddings:
            print(f"模型加载后已核对推理设备类型 {embedding.device}")
            store = QdrantStore(client, "job_retrieval_check", vector_size=embedding.dimension)
            retriever = JobRetriever(store, embeddings, model=embedding.model)
            print(f"模型 {embedding.model}，{embedding.dimension} 维，{len(_JOBS)} 个虚构岗位")
            if retriever.search("前线部署工程师", limit=3):
                raise AssertionError("空集合返回了岗位")
            print("空集合检查通过")
            for job_id, title, city, description in _JOBS:
                retriever.add(
                    JobDocument(id=job_id, title=title, city=city, description=description)
                )
            _check_city_filter(retriever)
            _report_ranking(retriever)


if __name__ == "__main__":
    main()
