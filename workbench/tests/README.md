# 工作台测试

[辅助题库测试](test_assist_bank.py)核验[六组题源](../evaluation/README.md#gemma-辅助题库)与当前工作台公开源码的对应关系，核实内层路由调用、最小正确选材的关键行送达及错误调用层级拒绝，并以虚构输入检查分卷冲突、重复题、无效交接候选、搜索长度及关键行失效。使用 `uv run --locked pytest workbench/tests/test_assist_bank.py`，不启动模型。

[test_evidence_eval.py](test_evidence_eval.py) 用虚构源码和模拟响应验证分卷隔离、候选和角色选择、关键行判定、用量与完整报告发布。覆盖初排第六、最终多选第二命中、空池、未入围、调用失败、交接题排除、旧卷缺数兼容与异常名次拒收，不运行真实评测。

[工作台目录](../README.md) · [现有测试说明](../../tests/README.md)和[验收清单](../../tests/acceptance.md)

存放新增工作台模块的单元测试、接口契约测试和离线回归测试。

从仓库根目录运行 `uv run --locked pytest workbench/tests`。默认 pytest 同时收集此处和根目录的 `tests/`，共用[隔离与清理钩子](../../conftest.py)。测试使用虚构数据与模拟渠道。

- [迁移回归](test_migration_scope.py)核对工具和检索允许的路径，拒绝旧目录和未授权文件。
- [静态分析](test_search.py)核对同名、导入别名、直接调用、普通引用与测试预算。
- [检索与接入](test_retriever.py)覆盖授权清单、范围限制、失败降级、快照变化和原角色补查。
- [文件内混合召回](test_file_retrieval.py)用模拟向量分数和本机答复核对点名与预检索两条路径、静态漏检、空选、失败回退和跨角色限次。
- [同名建议](test_candidate_cards.py)核对候选原词、主建议和备选坐标、歧义回退与多角色复用。
- [本机调用](test_gemma.py)核对主定义、限定名和搜索的提示隔离、用途冲突拒绝、并列搜索、单选、多选、空选、异常回退及用量统计。[评测判分](test_retrieval_eval.py)验证标注、重复字段拒绝、空题和坐标。

真实仓库的[检索对照](../evaluation/README.md)单独运行，pytest 不启动真实模型。
