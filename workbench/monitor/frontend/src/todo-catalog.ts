import type { Todo, TodoStage } from './todos.ts'

function group(category: string, stage: TodoStage, tasks: Omit<Todo, 'category'>[]): Todo[] {
  return tasks.map((task) => ({ category, stage, ...task }))
}

// 仅收录人工核对过的项目问题。浏览器按 id 合并修改，改标题或调整分组时保留原 id。
export const projectTodos: Todo[] = [
  ...group('迭代一优化', 'collection', [
    {
      id: 'iteration-one-code-search', priority: 'P0', status: 'open',
      title: '自动检索任务相关代码',
      note: '在 Agent 启动前，由程序定位授权范围内的源码、接口、直接调用方和相关测试。遇到同名定义或缺失信息时标明待核实项。',
    },
    {
      id: 'iteration-one-context', priority: 'P0', status: 'open',
      title: '建立任务级共享上下文',
      note: '同一任务的各角色按权限复用已核实的代码和定位。文件修改后刷新受影响的定义、引用和测试，避免复用旧版本。',
    },
  ]),
  ...group('迭代一优化', 'scheduling', [
    {
      id: 'iteration-one-tool-plan', priority: 'P1', status: 'open',
      title: '自动规划并执行工具调用',
      note: '由程序选择工具、校验参数和结果，按依赖安排顺序，合并或并行独立查询。简单任务目标为最多 9 次工具调用，同时核对底层操作和 Token 消耗。',
    },
    {
      id: 'iteration-one-agent', priority: 'P1', status: 'open',
      title: '让 Agent 按信息缺口申请补查',
      note: '由程序提供已有资料，Agent 负责方案、实现和判断。资料不足时说明缺什么，由程序补查。保留开发自检、独立测试和只读审查。',
    },
  ]),
  ...group('迭代一优化', 'simplification', [
    {
      id: 'iteration-one-routing', priority: 'P2', status: 'open',
      title: '分流简单任务和复杂任务',
      note: '目标唯一、验收明确时减少重复规划和探索。跨模块、依赖不明或存在歧义时保留完整核查，比较两类任务的耗时与验收结果。',
    },
    {
      id: 'iteration-one-local-model', priority: 'P2', status: 'open',
      title: '按需使用本地大模型辅助判断',
      note: '仅在确定性规则难以判断相关性时，用本地模型辅助语义匹配和排序。对比静态规则的命中率、耗时和 Token 消耗，再决定是否启用。',
    },
  ]),
  ...group('工具与环境', 'delivery', [
    {
      id: 'permissions', priority: 'P0', status: 'active',
      title: '执行前检查环境、依赖和 Windows 工具权限',
      note: 'Windows 子角色已禁用登录脚本，受限 pytest 启动前检查临时目录写入能力，按次隔离并清理。后续核对依赖、工具和服务版本，按新样本复查权限失败率。',
    },
    {
      id: 'baseline', priority: 'P0', status: 'open',
      title: '保存代码快照、核对改动范围并支持安全回退',
      note: '为独立测试保留修改前的对照文件，区分已有改动与本次差异。标出越界修改，回退前预览并确认，只撤销本次变更。',
    },
    {
      id: 'agent-skills', priority: 'P2', status: 'open', stage: 'learning',
      title: '建立 Agent Skills 技能库',
      note: '将高频且已验证的操作整理成可复用技能，标明适用场景、输入、权限和验收步骤。用新任务复测并支持版本回退。',
    },
    {
      id: 'tool-results', priority: 'P1', status: 'done', stage: 'evaluation',
      title: '区分工具异常、检索无匹配和校验失败',
      note: '工具与返工分析已分开统计，结果未确认的调用不计入异常率。',
    },
    {
      id: 'temp-paths', priority: 'P1', status: 'done',
      title: '隔离测试临时目录并在退出时清理',
      note: '已兼容旧测试命令，默认写入系统临时目录下的 JobPilot 文件夹。',
    },
  ]),
  ...group('任务执行与恢复', 'delivery', [
    {
      id: 'worker-health', priority: 'P0', status: 'open',
      title: '识别长时间无进展的开发任务',
      note: '结合进程心跳和最后一次有效回执，区分仍在执行、已退出和结果待核实。',
    },
    {
      id: 'resume', priority: 'P0', status: 'active',
      title: '中断后从原任务恢复',
      note: '已保存任务快照和完成回执。还需验证宿主退出后能否跳过已完成步骤，避免重复执行。',
    },
    {
      id: 'run-budget', priority: 'P0', status: 'open',
      title: '控制单次任务总成本并识别无效循环',
      note: '跨角色累计 Token、耗时和工具调用次数，包含返工开销。接近预算时预警，达到上限或反复调用无进展时暂停后续步骤并保留现场。',
    },
    {
      id: 'manual-takeover', priority: 'P1', status: 'open',
      title: '支持人工接管并生成 Codex 交接材料',
      note: '列出原任务编号、授权范围、已改文件、验证结果、未确认调用和下一步。人工核对后再继续，避免重复执行或重置修复次数。',
    },
    {
      id: 'cleanup', priority: 'P1', status: 'open',
      title: '回收超时后残留的子进程',
      note: '核对进程归属和未确认的调用，避免影响其他请求。',
    },
    {
      id: 'cancel', priority: 'P0', status: 'done',
      title: '取消生效后停止启动下一步',
      note: '在摘要返回后再次检查取消状态，已发出但结果不明的调用保留待核实状态。',
    },
    {
      id: 'receipt', priority: 'P1', status: 'done',
      title: '追溯记录写入失败时保留执行回执',
      note: '单独处理追溯写入异常，避免丢失已完成步骤的结果。',
    },
  ]),
  ...group('监测台与交互', 'delivery', [
    {
      id: 'task-read', priority: 'P0', status: 'open',
      title: '排查原任务进度读取失败',
      note: '同一条任务的详情接口在 8766 返回 503，在 8768 正常。需核对服务版本和快照兼容性。',
    },
    {
      id: 'ports', priority: 'P1', status: 'open',
      title: '区分不同端口运行的监测服务',
      note: '显示服务版本与启动时间，方便识别仍在使用旧代码的实例。',
    },
    {
      id: 'stages', priority: 'P1', status: 'done',
      title: '按阶段合并开发流程和执行流程',
      note: '已合并到执行流程。角色节点显示当前进度和阶段依据，拖动保留序号、连线和工具分组。',
    },
    {
      id: 'stage-details', priority: 'P1', status: 'active',
      title: '从阶段展开 Agent、工具调用和节点详情',
      note: '有编号的调用已按执行顺序分轮展示，工具和日志可双向定位。下一步完善单次调用的耗时、Token 和缓存明细。',
    },
    {
      id: 'todo-storage', priority: 'P1', status: 'open', stage: 'evaluation',
      title: '将项目待办统一保存到项目后端',
      note: '迁移浏览器中的新增项和修改，处理跨端口编辑冲突。按任务关联请求编号、测试结果和 Git 提交，重启后可核对交付依据。',
    },
    {
      id: 'authorization', priority: 'P0', status: 'done',
      title: '分开处理需求澄清和执行授权',
      note: '确认澄清后仅继续规划，执行前单独核对当前版本和授权范围。',
    },
  ]),
  ...group('需求分析与返工', 'delivery', [
    {
      id: 'delivery-checks', priority: 'P0', status: 'active',
      title: '逐项自动核对交付验收条件',
      note: '已逐项核对开发自检、修复、独立测试和只读审查，入口核实全部子任务并绑定提交后可确认交付。待补需求案例与改动文件、测试用例之间的逐条映射。',
    },
    {
      id: 'repeat', priority: 'P1', status: 'open', stage: 'evaluation',
      title: '按根因归类失败经验并识别重复缺陷',
      note: '区分工具故障、需求遗漏与代码缺陷。关联已验证的解决方案和复测结果，识别多轮退回中描述不同但根因相同的问题。',
    },
    {
      id: 'cases', priority: 'P1', status: 'done',
      title: '拆分任务前核对验收案例',
      note: '需求分析已覆盖正常场景及边界或失败场景，并向后续角色传递案例。',
    },
    {
      id: 'split', priority: 'P1', status: 'done',
      title: '合并同一交付物的重复开发项',
      note: '减少同一角色跨模块重复交接，同时保留独立测试和审查。',
    },
    {
      id: 'handoff', priority: 'P1', status: 'done',
      title: '修复时带上开发自检和历次退回原因',
      note: '已校验自检依据，并按依赖和原开发项传递修复记录。',
    },
  ]),
  ...group('上下文与 Token', 'efficiency', [
    {
      id: 'prompt-versions', priority: 'P1', status: 'open', stage: 'evaluation',
      title: '管理角色提示词版本、效果对比和回退',
      note: '记录各角色使用的提示词版本，用固定样本比较漏约束率、首次通过率和用量。保留历史版本，验证切换后可恢复原配置。',
    },
    {
      id: 'compression', priority: 'P1', status: 'active',
      title: '验证长任务的上下文压缩效果',
      note: '已实现历史摘要与追溯。需要用真实任务核对摘要成功率、约束保留情况和 Token 用量。',
    },
    {
      id: 'repeat-context', priority: 'P1', status: 'open',
      title: '定位跨角色重复传入的资料',
      note: '分开统计固定规则、项目资料和历史回执的用量，优先减少重复占用较多的内容。',
    },
    {
      id: 'sections', priority: 'P1', status: 'done',
      title: '按章节检索项目资料',
      note: '已处理中文否定条件和章节引用。模拟独立测试的输入估算从 32,329 降至 24,345 Token。',
    },
    {
      id: 'budget', priority: 'P1', status: 'done',
      title: '调整开发上下文预算',
      note: '开发输入预算已调至 100,000 Token，保留必需的需求和验收条件。',
    },
  ]),
  ...group('并行开发', 'efficiency', [
    {
      id: 'task-dependencies', priority: 'P1', status: 'open', stage: 'delivery',
      title: '展示任务依赖、阻塞原因和关键路径',
      note: '从计划和执行回执绘制依赖关系，标明前置任务、阻塞点和可并行项。遇到循环依赖或文件冲突时给出具体原因。',
    },
    {
      id: 'workspaces', priority: 'P1', status: 'open',
      title: '隔离并行任务的工作目录',
      note: '让不同任务的临时文件、代码变更和测试结果互不覆盖。',
    },
    {
      id: 'overlap', priority: 'P1', status: 'open',
      title: '安排有文件冲突的任务按顺序执行',
      note: '开发前识别共享文件和依赖，合并后统一测试和审查。',
    },
  ]),
  ...group('质量评估', 'evaluation', [
    {
      id: 'eval-accounting', priority: 'P0', status: 'done',
      title: '修正分阶段耗时、Token 和调用次数统计',
      note: '逐次核对同一角色的多次调用。分别展示累计耗时与端到端耗时，避免重复计算链和模型用量，缺失记录标为未知。',
    },
    {
      id: 'eval-store', priority: 'P0', status: 'done',
      title: '建立本地评测数据库',
      note: '按版本、样本和运行编号保存脱敏指标。重复导入不增加记录，重启后能查到历史结果。',
    },
    {
      id: 'benchmark', priority: 'P0', status: 'active',
      title: '建立可重复运行的 JobPilot 工作台评测集',
      note: '已建立 workflow-v1，离线覆盖 12 个模拟工作流场景。下一步固定代码起点和验收条件，验证真实需求、开发、测试和交付，每次只改变一个变量。',
    },
    {
      id: 'trends', priority: 'P0', status: 'active',
      title: '开发评测看板，按版本对比工具异常率与返工成本',
      note: '已按日期和版本展示首轮结果、工具异常、退回、耗时与交付证据。按已核验交付计算开发 Token 成本，计入失败尝试。待用同一真实评测集对比，保留缺证据提示。',
    },
    {
      id: 'eval-langsmith', priority: 'P1', status: 'active',
      title: '接入 LangSmith 评测与实验对比',
      note: '已接入本地评测和同套件实验对比，使用虚构数据核对断言与状态变化。云端数据集和调用链未启用，外发范围及费用另行确认。',
    },
    {
      id: 'eval-llm-judge', priority: 'P1', status: 'active',
      title: '用 LLM-as-a-Judge 评估需求、方案和交付质量',
      note: '已接入 Codex 评审题库开放题，可查看语义分、原文证据和通过判定分歧。真实需求、方案及交付质量评估和人工标注校准尚未完成。代码正确性仍由独立测试和审查确认。',
    },
    {
      id: 'eval-swe-bench', priority: 'P1', status: 'active',
      title: '接入 SWE-bench 代码修复评测',
      note: '已接入 JobPilot 自建中文代码评测，分别记录 Codex 与工作台的验收、回归、耗时与 Token。官方 SWE-bench 题集和执行环境尚未接入。',
    },
    {
      id: 'eval-regression', priority: 'P2', status: 'open',
      title: '自动运行回归评测并对比历史基线',
      note: '在模型、工具或流程调整后复跑固定样本，列出新增失败、质量下降和成本上升的案例，保留可复查的版本与结果。',
    },
    {
      id: 'metrics', priority: 'P1', status: 'done',
      title: '展示首轮通过率和退回后的模型用量',
      note: '监测台已基于当前可见请求统计，缺少必要记录时标注未知。',
    },
  ]),
  ...group('MCP 工具接入', 'efficiency', [
    {
      id: 'mcp-langchain-docs', priority: 'P1', status: 'open',
      title: '接入 LangChain Docs MCP',
      note: '按项目锁定版本查询官方文档，核对接口参数和返回值，附上可复查的来源。无法确认版本时明确标注。',
    },
    {
      id: 'mcp-playwright', priority: 'P1', status: 'open',
      title: '接入 Playwright MCP 验证桌面页面',
      note: '用同一组桌面场景对比 MCP 和现有 CLI 的通过率、耗时、操作步数及人工介入次数。',
    },
    {
      id: 'mcp-jobpilot', priority: 'P1', status: 'open',
      title: '接入 JobPilot 监测 MCP',
      note: '只读查询任务进度、失败原因和待核实状态，逐项与监测台核对。禁止通过该工具重试、取消或授权。',
    },
    {
      id: 'mcp-langsmith', priority: 'P2', status: 'open',
      title: '接入 LangSmith MCP 查询评测记录',
      note: '在评测数据可用后，只读核对同一实验的调用顺序、各步结果和费用明细。费用缺失时显示未知。',
    },
    {
      id: 'mcp-knowledge', priority: 'P2', status: 'open',
      title: '接入开发知识库 MCP',
      note: '让不同模型检索已验证的解决方案，核对来源、适用版本和复用效果，隔离求职数据和保留评测样本。',
    },
  ]),
  ...group('Agent 推理强度分配', 'efficiency', [
    {
      id: 'agent-profile', priority: 'P1', status: 'open', stage: 'evaluation',
      title: '建立按任务类型区分的 Agent 能力画像',
      note: '按角色、模型和任务类型统计样本量、通过率、返工率、耗时和成本。样本不足时标明不确定，为后续分配提供依据。',
    },
    {
      id: 'routing-difficulty', priority: 'P1', status: 'open',
      title: '按子任务评估难度和风险',
      note: '根据需求歧义、涉及模块、依赖关系和验证难度分级，单独标注操作风险。用人工标注的简单、复杂和高风险案例检查误判。',
    },
    {
      id: 'routing-effort', priority: 'P1', status: 'open',
      title: '按任务难度为 Agent 分配推理强度',
      note: '简单整理、常规开发和复杂排错分别匹配模型支持的推理档位。记录分配理由、请求档位和实际生效情况，无法核实时标为未知。',
    },
    {
      id: 'routing-escalation', priority: 'P1', status: 'open',
      title: '为低置信度和高风险任务设置升级规则',
      note: '遇到需求冲突、跨模块依赖或证据不足时交给更强的 Agent 复核。保留原授权、独立测试和审查，结果未知的调用不得重跑。',
    },
    {
      id: 'routing-eval', priority: 'P2', status: 'open', stage: 'learning',
      title: '对模型、推理强度、提示词和 RAG 策略做 A/B 测试',
      note: '用固定任务每次只改变一个变量，先比较动态分配与固定推理强度。按难度对比首轮通过率、返工率、耗时与 Token 成本，计入升级开销。',
    },
  ]),
  ...group('本地模型与训练数据', 'learning', [
    {
      id: 'local-codex-feedback', priority: 'P1', status: 'open',
      title: '由 Codex 在任务结束后整理正反例',
      note: '记录脱敏任务、处理方法、验证证据和适用条件。对已确认的错误补充失败原因、正确做法和复测结果，证据不足的案例留待核实。',
    },
    {
      id: 'local-dataset', priority: 'P1', status: 'open',
      title: '建立可追溯的本地模型训练集与独立评测集',
      note: '核对 Codex 标注与测试、审查结果，分歧交人工复核。脱敏、去重后按原任务分组切分，隔离同源样本和保留评测题，支持按版本撤回。',
    },
    {
      id: 'local-shadow', priority: 'P1', status: 'open', stage: 'efficiency',
      title: '用本地模型试做意图识别、摘要和简单需求整理',
      note: '先让本地 Qwen 在不改变实际分派的情况下生成候选结果。对照已核验样本检查误判、遗漏、虚构要求和耗时，重点核对否定条件与权限。',
    },
    {
      id: 'local-delegate', priority: 'P1', status: 'open', stage: 'efficiency',
      title: '将验证通过的低难度、低风险任务交给本地模型',
      note: '按任务类型逐步启用。输出格式错误或关键约束遗漏时交给 Codex 复核，统计实际完成率、升级比例和总成本。模型判断不得代替执行授权。',
    },
    {
      id: 'local-corrections', priority: 'P1', status: 'open',
      title: '把本地模型的错误和 Codex 纠正结果持续补入数据集',
      note: '关联原答案、纠正方案与验收结果。错误答案只作反例，验证通过的纠正答案才作示范。按错误类型追踪后续版本是否重复犯错。',
    },
    {
      id: 'local-fine-tuning', priority: 'P2', status: 'open',
      title: '按数据集版本试验本地模型微调与回退',
      note: '用审核后的样本离线微调，在未参与训练的评测集上对比原模型。检查正确率、重复错误率和延迟，达标后再切换并保留旧版。日常收集样本不自动更新权重。',
    },
  ]),
  ...group('开发知识库 RAG', 'efficiency', [
    {
      id: 'rag-sources', priority: 'P1', status: 'open',
      title: '整理项目文档和已验证的纠错案例',
      note: '按章节或问题切分项目规则、接口文档和已确认的解决方案。每条保留来源、适用版本与验证依据，排除敏感信息、求职数据和保留评测题。',
    },
    {
      id: 'rag-index', priority: 'P1', status: 'open',
      title: '建立独立的开发知识向量索引',
      note: '复用已有的本地向量模型与 Qdrant 接口，使用独立集合。按内容和版本增量更新，验证重复导入、文档变更和过期案例撤回。',
    },
    {
      id: 'rag-retrieval', priority: 'P1', status: 'open',
      title: '结合关键词和向量检索，重排候选资料',
      note: '以现有章节检索为基线，用接口名、错误现象和同义提问检查召回。过滤不适用版本，去重后按相关度和上下文预算选取片段。',
    },
    {
      id: 'rag-agent', priority: 'P1', status: 'open',
      title: '让 Codex 和本地模型引用检索到的项目证据',
      note: '按当前子任务提供必要片段和来源链接。资料不足或互相冲突时标明不确定，检索内容不得改变用户要求、工具权限或执行范围。',
    },
    {
      id: 'rag-evaluation', priority: 'P2', status: 'open',
      title: '验证 RAG 能否减少重复排错和返工',
      note: '用未入库的相似任务对比启用前后的检索命中率、引用准确率、重复错误率、返工轮次、耗时和 Token 用量。',
    },
  ]),
]
