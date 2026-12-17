import type { Todo } from './todos.ts'

function group(category: string, tasks: Omit<Todo, 'category'>[]): Todo[] {
  return tasks.map((task) => ({ ...task, category }))
}

// 仅收录人工核对过的项目问题。浏览器按 id 合并修改，改标题或调整分组时保留原 id。
export const projectTodos: Todo[] = [
  ...group('任务执行与恢复', [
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
  ...group('工具与环境', [
    {
      id: 'permissions', priority: 'P0', status: 'active',
      title: '减少 Windows 工具权限错误',
      note: '已减少不必要的写入。还需在执行前检查工作目录、可写路径和工具可用性。',
    },
    {
      id: 'baseline', priority: 'P1', status: 'open',
      title: '为独立测试保留修改前的对照文件',
      note: '变更前记录原始文件版本，避免测试时缺少可比较的输入。',
    },
    {
      id: 'tool-results', priority: 'P1', status: 'done',
      title: '区分工具异常、检索无匹配和校验失败',
      note: '工具与返工分析已分开统计，结果未确认的调用不计入异常率。',
    },
    {
      id: 'temp-paths', priority: 'P1', status: 'done',
      title: '隔离测试临时目录并在退出时清理',
      note: '已兼容旧测试命令，默认写入系统临时目录下的 JobPilot 文件夹。',
    },
  ]),
  ...group('监测台与交互', [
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
      id: 'stages', priority: 'P1', status: 'open',
      title: '按阶段合并开发流程和执行流程',
      note: '在同一条流程里查看需求、开发、测试、审查和交付，减少上下对照。',
    },
    {
      id: 'stage-details', priority: 'P1', status: 'active',
      title: '从阶段展开 Agent、工具调用和节点详情',
      note: '已有工具分组和节点详情，尚需把每次调用关联到对应的开发阶段。',
    },
    {
      id: 'authorization', priority: 'P0', status: 'done',
      title: '分开处理需求澄清和执行授权',
      note: '确认澄清后仅继续规划，执行前单独核对当前版本和授权范围。',
    },
  ]),
  ...group('需求分析与返工', [
    {
      id: 'repeat', priority: 'P1', status: 'open',
      title: '识别多轮退回中重复出现的缺陷',
      note: '当前只能统计描述完全相同的重复项，还需核对换了表述的同一根因。',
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
  ...group('上下文与 Token', [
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
  ...group('并行开发', [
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
  ...group('质量评估', [
    {
      id: 'benchmark', priority: 'P2', status: 'open',
      title: '建立可重复运行的工作台评测集',
      note: '用固定需求比较交付成功率、首轮通过率、返工轮次、耗时和 Token 成本。',
    },
    {
      id: 'trends', priority: 'P2', status: 'open',
      title: '按版本对比工具异常率与返工成本',
      note: '区分日志不完整的请求，用相同口径比较优化前后的实际效果。',
    },
    {
      id: 'metrics', priority: 'P1', status: 'done',
      title: '展示首轮通过率和退回后的模型用量',
      note: '监测台已基于当前可见请求统计，缺少必要记录时标注未知。',
    },
  ]),
]
