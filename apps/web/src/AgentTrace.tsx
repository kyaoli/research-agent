import { FileSearch, Globe, ListTree } from 'lucide-react'
import { useEffect, useState } from 'react'
import { answerResult, api, citationTitle, isActive, taskLabels } from './api'
import type { Citation, RunEvent, Task } from './api'
import type { OpenCitation } from './Answer'
import { useRemote } from './hooks'

const toolNames: Record<string, string> = {
  search_documents: '查找文档',
  read_source: '读取来源',
  search_web: '搜索网页',
  fetch_web_source: '抓取网页',
  update_research_notes: '保存研究笔记',
  read_research_notes: '读取研究笔记',
}

const toolErrors: Record<string, string> = {
  BUDGET_EXCEEDED: '已达到查证上限',
  CANCELLED: '操作已取消',
  INVALID_ARGUMENT: '这次查找的条件无效',
  NO_RESULTS: '没有找到结果',
  OUT_OF_SCOPE: '来源超出本次允许的范围',
  RATE_LIMITED: '服务请求过于频繁',
  SOURCE_UNAVAILABLE: '暂时无法读取来源',
  TIMEOUT: '操作超时',
  WEB_DISABLED: '本次未开启联网',
}

type ToolStep = { name: string; input?: RunEvent; output?: RunEvent }
const noEvents: RunEvent[] = []

function stringValue(value: unknown) {
  return typeof value === 'string' && value ? value : undefined
}

function stringsValue(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : []
}

function recordValue(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined
}

function observedTools(events: RunEvent[]) {
  const steps = new Map<string, ToolStep>()
  for (const event of events) {
    if (event.type !== 'tool.started' && event.type !== 'tool.completed') continue
    const id = stringValue(event.data?.call_id)
    const name = stringValue(event.data?.name)
    if (!id || !name || !Object.hasOwn(toolNames, name)) continue
    const step = steps.get(id) ?? { name }
    if (event.type === 'tool.started') step.input = event
    else step.output = event
    steps.set(id, step)
  }
  return steps
}

function toolStatus(task: Task, step: ToolStep) {
  if (!step.output) {
    if (isActive(task.status)) return '进行中'
    if (task.status === 'cancelled') return '已取消'
    return '没有完成记录'
  }
  switch (step.output.data.status) {
    case 'ok': return '完成'
    case 'partial': return '部分完成'
    case 'empty': return '没有结果'
    case 'error': return '失败'
    default: return '已结束'
  }
}

function ToolObservation({ task, step, citations, onOpenCitation }: {
  task: Task
  step: ToolStep
  citations: Citation[]
  onOpenCitation: OpenCitation
}) {
  const data = step.output?.data
  const args = recordValue(step.input?.data.arguments)
  const query = stringValue(args?.query) ?? stringValue(args?.url)
  const evidenceIds = stringsValue(data?.evidence_ids)
  const evidence = citations.filter((citation) => evidenceIds.includes(citation.evidence_id))
  const candidateCount = stringsValue(data?.candidate_ids).length
  const search = step.name === 'search_web'
  const fetch = step.name === 'fetch_web_source'
  const success = data?.status === 'ok' || data?.status === 'partial'
  const errorCode = stringValue(recordValue(data?.error)?.code)
  const error = errorCode && toolErrors[errorCode]
  const observations = Array.isArray(data?.observations)
    ? data.observations.flatMap((item) => {
      const observation = recordValue(item)
      const text = stringValue(observation?.text)
      const label = stringValue(observation?.label)
      return text && label ? [{ text, label }] : []
    }) : []
  const elapsed = typeof data?.elapsed_ms === 'number' && data.elapsed_ms >= 0
    ? `${(data.elapsed_ms / 1000).toFixed(1)} 秒` : null
  const note = search && candidateCount > 0
    ? `找到 ${candidateCount} 个候选，只有摘要`
    : success && fetch && data?.reused === true ? '已复用原文快照'
    : success && fetch && evidenceIds.length > 0 ? '已抓取原文快照'
    : success && evidenceIds.length > 0 ? `获得 ${evidenceIds.length} 段来源片段`
    : error ?? stringValue(data?.summary) ?? (data?.status === 'error' ? '这项操作未能完成' : undefined)

  return (
    <li className="trace-step">
      <span className="trace-step-icon">{search || fetch ? <Globe size={15} /> : <FileSearch size={15} />}</span>
      <div className="trace-step-content">
        <div className="trace-step-heading">
          <strong>{toolNames[step.name]}</strong>
          <span className={`trace-step-status ${data?.status === 'error' ? 'trace-step-error' : ''}`}>{toolStatus(task, step)}</span>
          {elapsed && <span className="trace-step-elapsed">{elapsed}</span>}
        </div>
        {query && <p className="trace-query">{query}</p>}
        {(note || data?.truncated === true || data?.degraded === true) && <div className="trace-observation">
          {note && <span>{note}</span>}
          {data?.truncated === true && <span>结果已截断</span>}
          {data?.degraded === true && <span>检索已降级</span>}
        </div>}
        {evidence.length > 0 && <div className="trace-evidence">
          {evidence.map((citation) => <button
            key={citation.label}
            type="button"
            className="citation-marker"
            title={citationTitle(citation)}
            aria-label={`查看工具来源 ${citation.label}：${citationTitle(citation)}`}
            onClick={(event) => onOpenCitation(citations, citation, event.currentTarget)}
          >[{citation.label}]</button>)}
        </div>}
        {observations.length > 0 && <details className="trace-excerpts">
          <summary>查看返回的片段</summary>
          {observations.map((item, index) => <blockquote key={index}>[{item.label}] {item.text}</blockquote>)}
        </details>}
      </div>
    </li>
  )
}

export function AgentTrace({ task, attempts, live, disconnected, citations, onOpenCitation }: {
  task: Task
  attempts: Task[]
  live?: RunEvent[]
  disconnected?: boolean
  citations: Citation[]
  onOpenCitation: OpenCitation
}) {
  const [expanded, setExpanded] = useState(() => isActive(task.status))
  const [attemptId, setAttemptId] = useState('')
  const selected = attempts.find((item) => item.id === attemptId) ?? task
  const active = isActive(selected.status)
  const remote = useRemote(expanded ? selected.id : null, api.trace, selected.status)
  const { refresh } = remote

  useEffect(() => {
    if (!expanded || !active || !disconnected) return
    const timer = window.setInterval(refresh, 2500)
    return () => window.clearInterval(timer)
  }, [expanded, active, disconnected, refresh])

  const bySeq = new Map<number, RunEvent>()
  for (const event of remote.value ?? noEvents) bySeq.set(event.seq, event)
  if (selected.id === task.id) {
    for (const event of live ?? noEvents) bySeq.set(event.seq, event)
  }
  const events = [...bySeq.values()].sort((a, b) => a.seq - b.seq)
  const restored = events.find((event) => event.type === 'checkpoint.restored')?.data
  const steps = observedTools(events)
  const started = events.filter((event) => event.type === 'model.started').length
  const modelRequests = answerResult(selected)?.model_requests ?? (events.length || remote.value ? started : undefined)
  const traceCitations = selected.id === task.id ? citations : answerResult(selected)?.citations ?? []
  const budgetExceeded = selected.status === 'failed' && typeof selected.error === 'object' && selected.error?.code === 'BUDGET_EXCEEDED'
  const from = selected.web_date_from
  const to = selected.web_date_to
  const published = from && to ? `${from} 至 ${to}` : from ? `${from} 及以后` : to ? `${to} 及以前` : ''

  return (
    <details className="agent-trace" open={expanded} onToggle={(event) => {
      if (event.target === event.currentTarget) setExpanded(event.currentTarget.open)
    }}>
      <summary>
        <span className="trace-title"><ListTree size={15} /> {task.mode === 'research' ? '调研过程' : '查证过程'}</span>
        {modelRequests !== undefined && <span className="trace-count">{modelRequests} 次模型调用</span>}
        {!selected.allow_web && <span className="trace-count">联网未开启</span>}
      </summary>
      <div className="trace-detail">
        <div className="trace-context">
          {selected.allow_web && <span>已允许联网</span>}
          {selected.allow_web && Boolean(selected.web_domains?.length) && <span>限定域名 {selected.web_domains?.join('、')}</span>}
          {selected.allow_web && published && <span>发布日期 {published}</span>}
          {selected.id !== task.id && !active && !budgetExceeded && <span>{taskLabels[selected.status]}</span>}
          {attempts.length > 1 && <label>
            <span className="sr-only">查看查证尝试</span>
            <select value={selected.id} onChange={(event) => setAttemptId(event.target.value === task.id ? '' : event.target.value)}>
              {attempts.map((attempt, index) => <option key={attempt.id} value={attempt.id}>
                第 {index + 1} 次尝试{attempt.id === task.id ? '（最新）' : ''}
              </option>)}
            </select>
          </label>}
        </div>
        {typeof restored?.evidence_count === 'number' && typeof restored.note_count === 'number' &&
          <p className="trace-note">从检查点恢复了 {restored.evidence_count} 条证据和 {restored.note_count} 条研究笔记。</p>}
        {steps.size > 0 && <ol className="trace-steps">
          {[...steps].map(([id, step]) => <ToolObservation key={id} task={selected} step={step}
            citations={traceCitations} onOpenCitation={onOpenCitation} />)}
        </ol>}
        {!steps.size && !remote.error && <p className="trace-note">
          {remote.loading && !events.length ? '正在加载查证过程…'
            : active ? '工具调用会显示在这里。' : '这一轮没有工具调用。'}
        </p>}
        {Boolean(remote.error) && <p className="trace-note">
          查证过程暂时无法完整加载。 <button type="button" className="inline-link" onClick={refresh}>重试</button>
        </p>}
        {budgetExceeded && selected.id !== task.id && <p className="trace-note">达到查证上限，本次尝试已停止。</p>}
      </div>
    </details>
  )
}
