# 本机文本嵌入

[open_embeddings](bge_embeddings.py) 提供 LangChain `Embeddings` 接口，默认在 NVIDIA GPU 上运行中文模型 [BAAI/bge-small-zh-v1.5](https://huggingface.co/BAAI/bge-small-zh-v1.5)。面向中文岗位标题和短描述，输出 512 维单位向量。岗位检索用法见[检索模块](../retrieval/README.md)。

## 离线准备与调用

用 `uv sync --locked` 安装依赖。[项目依赖](../../pyproject.toml)在 Windows 上仅为 `torch` 指定 PyTorch 官方 cu130 索引，使用 `2.14.1+cu130`。默认 `embedding.device` 为 `"cuda"`，需兼容的 NVIDIA 驱动。CUDA 不可用或实际模型设备与指定设备不符时，加载抛出 `RuntimeError`，不会自动改用 CPU。需要 CPU 时，在[配置](../config/README.md)中明确设置 `"device": "cpu"` 并重启进程。

将已核验的模型缓存预置在本机，修订固定为 `7999e1d3359715c523056ef9478215996d62a620`。保留 Hugging Face Hub 缓存结构、文件清单、模型及分词器 JSON、池化配置、`vocab.txt` 和 `model.safetensors`。权重不在 Git 中。使用默认缓存，或将 `embedding.path` 指向包含 `models--BAAI--bge-small-zh-v1.5` 的 Hub 缓存根目录。

```python
from backend.config import get_settings
from backend.embedding import open_embeddings
from backend.logger import request_context

with request_context(), open_embeddings(get_settings()) as embeddings:
    documents = embeddings.embed_documents(["前沿部署工程师\n对接客户系统并上线验收"])
    query = embeddings.embed_query("客户现场系统集成")
    assert len(documents[0]) == len(query) == 512
```

读取配置不会加载模型。`snapshot_download` 按固定修订且仅从缓存定位文件，`HuggingFaceEmbeddings` 使用本地目录、`local_files_only=True`、`trust_remote_code=False` 和 Safetensors。缺文件、依赖不可用或模型不匹配时抛出 `RuntimeError`，不会尝试下载或切换服务。模型名、维度或远程地址配置不符合要求时抛出 `ValueError`。

同一进程中重叠的上下文按 `settings.embedding` 复用模型。活动期间配置冲突会抛出 `RuntimeError`。调用方应在应用生命周期内保持外层上下文，分词和推理按批次串行执行。最后一个使用者退出时等待正在执行的推理完成，清除模型及分词器引用，旧句柄不可继续使用。

## 复用与校验

- 加载时先用 `torch.cuda.is_available()` 检查所请求的 CUDA，再通过 `HuggingFaceEmbeddings.model_kwargs` 传入设备。官方集成不公开实际设备，加载后核对其 `_client.device.type`。Sentence Transformers 的 `encode` 默认沿用模型设备，岗位文档和查询共用该模型。只切换设备无需重建岗位集合。
- 官方集成的 `encode_kwargs` 和 `query_encode_kwargs` 启用归一化，查询额外添加“为这个句子生成表示以用于检索相关文章：”。调用方传原始文本。文档不加指令。
- Sentence Transformers 默认截断超长文本。锁定的 LangChain 集成未公开分词器，预检从 `_client` 复制模型实际加载的 Tokenizers 分词器，保留大小写规则，单独关闭截断和填充。按官方集成的换行处理方式，连同查询前缀和特殊符号计算长度。升级依赖时应重验该接口。超过 512 个 token、空白或非字符串输入抛出 `ValueError`，整批在推理前拒绝，空列表返回空列表。
- 推理失败、条数不符、向量维度错误、非实数、非有限值、零向量或未归一化均抛出 `RuntimeError`。与 Qdrant 共用[向量校验](../vector_validation.py)。`Embeddings` 无独立的 Runnable 生命周期回调，加载和推理用[统一日志](../logger/README.md)计时，记录事件、数量和耗时，加载成功时记录是否使用 CUDA。

[离线测试](../../tests/test_embedding.py)使用模拟模型。真实缓存和检索排序用[独立脚本](../../tests/check_job_retrieval.py)检查。
