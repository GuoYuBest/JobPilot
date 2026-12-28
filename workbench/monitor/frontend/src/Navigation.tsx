import { useEffect } from 'react'
import {
  Activity, ArrowRight, BookOpen, Bot, ChartColumn, Clock3, LayoutDashboard, Settings,
  type LucideIcon,
} from 'lucide-react'

type LivePage = {
  view: 'todos' | 'assist' | 'monitor' | 'overview' | 'questions' | 'quiz' | 'swe' | 'gemma' | 'rag-effects'
    | 'experiments' | 'compare' | 'settings' | 'cases' | 'datasets' | 'knowledge' | 'rag' | 'roles'
  href: string
  label: string
}
type PlannedPage = {
  view: 'planned'
  href: string
  label: string
  description: string
  related?: LivePage
}
type Page = LivePage | PlannedPage
type Section = { label: string; icon: LucideIcon; pages: Page[]; hideSectionNavigation?: true }

const todos: LivePage = { href: '#todos', view: 'todos', label: '项目待办' }
const monitor: LivePage = { href: '#', view: 'monitor', label: 'Agent 监测台' }
const overview: LivePage = { href: '#evaluation', view: 'overview', label: '质量概览' }
const questions: LivePage = { href: '#questions', view: 'questions', label: '评测题库' }
const experiments: LivePage = { href: '#experiments', view: 'experiments', label: '评测实验' }
const swe: LivePage = { href: '#swe', view: 'swe', label: '代码评测' }
const daily = { ...swe, href: '#swe-daily' }

function planned(href: string, label: string, description: string, related?: LivePage): PlannedPage {
  return { view: 'planned', href, label, description, related }
}

const sections: Section[] = [
  {
    label: '工作台', icon: LayoutDashboard, pages: [
      todos,
      { href: '#assist', view: 'assist', label: '辅助任务' },
      planned('#tasks', '开发任务', '集中查看开发需求、子任务分工、依赖关系和执行进度。', monitor),
      planned('#approvals', '人工确认', '集中查看等待答复的请求，分别处理需求澄清和执行授权。', monitor),
      planned('#deliveries', '交付记录', '按任务查看交付结果、验收证据和关联的代码提交。', overview),
    ],
  },
  {
    label: '运行监测', icon: Activity, hideSectionNavigation: true, pages: [
      monitor,
      planned('#logs', '运行日志', '跨请求检索角色和工具的运行记录。单个请求的日志可在监测台查看。', monitor),
      planned('#usage', '资源消耗', '按时间和角色汇总模型调用次数、Token 用量和耗时。', overview),
      planned('#health', '系统健康', '查看本机服务的连接状态、运行异常和最近一次检查结果。', monitor),
    ],
  },
  {
    label: '质量评测', icon: ChartColumn, pages: [
      overview, questions, { href: '#quiz', view: 'quiz', label: '答题评测' },
      swe,
      { href: '#gemma', view: 'gemma', label: 'Gemma 评测' },
      { href: '#rag-effects', view: 'rag-effects', label: 'RAG 效果' },
      planned('#scoring', '评分规则', '管理评测指标、判分条件和通过标准。已有实验的判定结果可在评测实验中查看。', experiments),
      experiments,
      { href: '#compare', view: 'compare', label: '实验对比' },
    ],
  },
  {
    label: 'Agent 管理', icon: Bot, hideSectionNavigation: true, pages: [
      { href: '#agents', view: 'roles', label: '角色管理' },
      planned('#models', '模型配置', '为不同角色配置模型、推理强度和上下文预算。'),
      planned('#prompts', '提示词', '管理角色提示词的版本，比较改动并回退到已验证的版本。'),
      planned('#workflows', '工作流', '配置任务分派、测试、审查和返工流程。'),
      planned('#mcp', 'MCP 工具', '查看接入的 MCP 服务、工具清单及各角色的访问范围。'),
      planned('#skills', 'Skills 技能库', '浏览可复用的开发技能，查看适用场景和使用条件。'),
    ],
  },
  {
    label: '知识与训练', icon: BookOpen, pages: [
      { href: '#knowledge', view: 'knowledge', label: '知识库' },
      { href: '#rag', view: 'rag', label: 'RAG 检索' },
      { href: '#cases', view: 'cases', label: '错误案例库' },
      { href: '#datasets', view: 'datasets', label: '训练样本' },
      planned('#training', '模型训练', '记录本地模型的微调任务、数据集版本和评测结果。'),
    ],
  },
]
const settings: LivePage = { href: '#settings', view: 'settings', label: '系统设置' }
const pages = [...sections.flatMap(section => section.pages), settings, daily]
const hiddenSectionLinks = new Set(['#rag', '#training'])

export function currentPage(): Page {
  // 未识别的片段由监测台继续校验，不能把损坏的请求链接当成最新请求。
  const hash = window.location.hash
  return pages.find(page => page.href === hash) ?? monitor
}

type NavProps = { page: Page; monitorHref: string }

export function MainNavigation({ page, monitorHref }: NavProps) {
  if (page === daily) page = swe
  return <nav className="monitor-tabs" aria-label="主导航">
    {sections.map(({ label, icon: Icon, pages }) => {
      const first = pages[0]
      const current = page === first && (page === monitor || page === todos) ? 'page'
        : pages.includes(page) ? 'true' : undefined
      return <a key={label} href={first === monitor ? monitorHref : first.href}
        aria-current={current} title={first.view === 'planned' ? label + '（规划中）' : first.label}>
        <Icon size={18} />{label}
      </a>
    })}
  </nav>
}

export function SettingsLink({ page }: { page: Page }) {
  return <a className="icon-button settings-link" href={settings.href}
    aria-current={page === settings ? 'page' : undefined} aria-label="设置" title={settings.label}>
    <Settings />
  </a>
}

export function SectionNavigation({ page }: { page: Page }) {
  if (page === daily) page = swe
  const section = sections.find(section => section.pages.includes(page))
  if (!section || section.hideSectionNavigation) return null
  const visible = section.pages.filter(item => !hiddenSectionLinks.has(item.href))
  const count = visible.filter(item => item.view === 'planned').length
  const allPlanned = count === visible.length
  return <nav className="section-tabs" aria-label={section.label + '导航'}>
    {visible.map(item => {
      const preview = item.view === 'planned'
      return <a key={item.href} href={item.href}
        title={preview ? item.label + '（规划中）' : undefined}
        aria-description={preview ? '规划中' : undefined}
        aria-current={item === page ? 'page' : undefined}>
        {item.label}{preview && !allPlanned && <Clock3 size={13} />}
      </a>
    })}
    {count > 0 && <span className="planned-key">
      <Clock3 size={14} />{allPlanned ? '全部规划中' : count + ' 项规划中'}
    </span>}
  </nav>
}

export function PlannedPanel({ page, monitorHref }: { page: PlannedPage; monitorHref: string }) {
  const Icon = sections.find(section => section.pages.includes(page))?.icon ?? Settings
  const { label, description, related } = page
  useEffect(() => {
    const original = document.title
    document.title = label + ' · JobPilot'
    return () => { document.title = original }
  }, [label])
  return <main className="planned" aria-label={label}>
    <section className="panel">
      <div className="planned-icon"><Icon size={30} /></div>
      <div className="row"><h1>{label}</h1><span className="counter">规划中</span></div>
      <p>{description}</p>
      {related && <a href={related === monitor ? monitorHref : related.href}>
        查看{related === monitor ? ' ' : ''}{related.label}<ArrowRight size={15} />
      </a>}
    </section>
  </main>
}
