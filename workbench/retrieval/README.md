# 代码检索

[工作台目录](../README.md) · [代码定位](../../core/roles/code_search.py)和 [AST 索引](../../core/roles/code_index.py)

在授权范围内定位实现、接口、直接调用方和相关测试，标出同名定义和缺失证据。

## 调用

在仓库根目录运行。示例只做静态查询，改用 `use_gemma=True` 可启用本机辅助。使用者须先按角色和任务核准输入快照。

```python
from pathlib import Path

from core.development.retrieval_scope import load_sources
from workbench.retrieval import CodeRetriever, RetrievalRequest

sources = load_sources(Path.cwd())
result = CodeRetriever(sources).retrieve(
    RetrievalRequest(
        task="定位 Run 答卷模型与相关调用",
        role="backend_developer",
        scope=tuple(sources),
        max_results=10,
        use_gemma=False,
    )
)
print(result.status, result.matches, result.missing)
```

## 数据和权限

1. [宿主](../../core/development/retrieval_scope.py)复用 [Git 工具清单](../../core/development/tool_scope.py)和[快照校验](../../core/file_snapshot.py)，只取普通已跟踪的 `core/` Python 模块和根目录 `tests/test_*.py`。排除敏感文件、隐藏测试、SWE、题库代码和评测模块，保留答卷执行模块及其测试。单文件上限 256 KiB，共计至多 512 份、8 MiB。新评测题库与答案不在候选范围内。
2. [请求](models.py)的范围须与索引快照一致。角色标识不授予权限。模型只接触本轮任务和候选的限定名、形参或类型及引用编号。模型生成的词不能指定文件、触发工具或排除宿主限制。
3. [检索入口](retriever.py)按快照建立[索引](index.py)，[静态搜索](search.py)复用现有 Python AST、标识符匹配、SQLite FTS5 BM25 和源码行号。唯一精确命中和同名歧义跳过推理。其他任务可由 [Gemma](../models/README.md)先扩展检索词，再从最多 8 个候选中[选择](selector.py)至多 3 个主定义。模型有效空选保留为空，异常时按原文静态检索，不自动重试。LangChain 的通用检索器和 Python 文本切分器无法核实作用域、直接调用和原始行号。
4. 为主定义扩展直接调用、测试及普通引用。总上限 1 至 20 项。返回 `name`（相对路径与限定名）、`line`、`end` 和 `relation`。测试文件内的辅助函数也可作为线索，仅 `test_` 用例计入完整性。静态引用不能证明测试执行通过，动态调用、跨层转发和运行时绑定可能漏检。

## 结果与补查

| 状态 | 含义 |
| --- | --- |
| `found` | 已返回的主定义均有直接调用和测试线索，仍须核实语义 |
| `partial` | 命中部分定义、缺少调用或测试、存在解析缺口或主候选截断 |
| `ambiguous` | 存在同名定义，保留歧义 |
| `not_found` | 在当前快照中未选出定义，无法据此判定项目中不存在 |
| `failed` | 索引失败或输入文件全部解析失败 |

后四种状态均设置 `needs_codex`。当前角色收到范围概述、坐标与缺口，自行决定补查方式，不另起角色。结果对象另含已解析路径、检索耗时、模型调用尝试、失败次数和已知 Token 用量。索引构建、清单核验与下游补查耗时单独核算。

## 工作台接入

已监测的标准工具角色在需求分析、开发、修复、独立测试和审查阶段可使用预检索。模式为 `static` 或 `gemma_code`，宿主沿用输入预算，摘要调用、任务拆分、[未通过预检的原话](query.py)均跳过。显式路径继续走原定位流程。检索结果只供当前调度使用，每个角色重新核对清单和内容指纹。文件变化后静态重查，扫描期间变化就放弃该批坐标。

见[模拟集成测试](../tests/test_retriever.py)、[角色提示验证](../../tests/test_development.py)和[真实仓库评测](../evaluation/README.md)。
