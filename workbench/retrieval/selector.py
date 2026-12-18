"""仅将候选的编号、限定名、签名与引用关系交给本地模型。"""

from workbench.models.gemma import GemmaSession
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import build_candidate_cards


def select_definitions(session: GemmaSession, task: str, pool: list[Symbol]) -> list[Symbol]:
    # 直接调用和测试另由索引扩展，模型只判断主定义。
    focus = "只选直接实现任务目标的最小定义集合，单一目标只选一个。调用方和测试另查。\n"
    return [pool[i - 1] for i in session.select(focus + task, build_candidate_cards(pool))]
