import { BookOpen, CircleAlert, FileText, Globe, LoaderCircle, RotateCcw } from 'lucide-react'
import { createContext, useContext, useMemo } from 'react'
import Markdown from 'react-markdown'
import type { Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { citationTitle, isActive, stageLabel, taskError, taskLabels } from './api'
import type { AnswerResult, Citation, Task } from './api'

type AstNode = { type: string; value?: string; url?: string; children?: AstNode[] }

function remarkCitations(labels: ReadonlySet<string>) {
  return () => (tree: AstNode) => {
    function visit(node: AstNode) {
      if (!node.children || ['link', 'linkReference', 'image', 'imageReference'].includes(node.type)) return
      node.children = node.children.flatMap((child) => {
        if (child.type !== 'text' || !child.value) {
          visit(child)
          return [child]
        }
        const parts: AstNode[] = []
        let cursor = 0
        for (const match of child.value.matchAll(/\[(E[1-9]\d*)\]/g)) {
          if (!labels.has(match[1])) continue
          const start = match.index
          if (start > cursor) parts.push({ type: 'text', value: child.value.slice(cursor, start) })
          parts.push({ type: 'link', url: `#source-${match[1]}`, children: [{ type: 'text', value: match[1] }] })
          cursor = start + match[0].length
        }
        if (!cursor) return [child]
        if (cursor < child.value.length) parts.push({ type: 'text', value: child.value.slice(cursor) })
        return parts
      })
    }
    visit(tree)
  }
}

export type OpenCitation = (
  citations: Citation[], selected: Citation, trigger: HTMLButtonElement,
) => void

const CitationContext = createContext<{
  citations: Citation[]
  byLabel: Map<string, Citation>
  selectedEvidenceId?: string
  onOpenCitation: OpenCitation
} | null>(null)

const markdownComponents: Components = {
  a({ href, children }) {
    const citations = useContext(CitationContext)
    const citation = href && citations?.byLabel.get(href.slice('#source-'.length))
    if (!citations || !citation) return <span>{children}</span>
    return (
      <button
        type="button"
        className="citation-marker"
        aria-label={`打开引用 ${citation.label}：${citationTitle(citation)}`}
        aria-pressed={citations.selectedEvidenceId === citation.evidence_id}
        onClick={(event) => citations.onOpenCitation(citations.citations, citation, event.currentTarget)}
      >
        [{citation.label}]
      </button>
    )
  },
  table({ children }) {
    return <div className="table-scroll" tabIndex={0} aria-label="回答中的表格"><table>{children}</table></div>
  },
}

type FinalAnswerProps = {
  content: string
  citations: Citation[]
  selectedEvidenceId?: string
  onOpenCitation: OpenCitation
  result?: AnswerResult
  agent: boolean
  label?: string
}

export function FinalAnswer({
  content, citations, selectedEvidenceId, onOpenCitation, result, agent, label = '回答',
}: FinalAnswerProps) {
  const byLabel = useMemo(() => new Map(citations.map((citation) => [citation.label, citation])), [citations])
  const citationPlugin = useMemo(() => remarkCitations(new Set(byLabel.keys())), [byLabel])
  return (
    <article className="assistant-message" aria-label={label}>
      <div className="answer-byline"><span className="answer-mark"><BookOpen size={15} /></span>
        {label === '研究报告' ? label : agent ? '查证回答' : '回答'}
      </div>
      {result?.degraded && <p className="quality-note">
        部分检索步骤不可用，相关片段的召回或排序可能受影响。
      </p>}
      <div className="answer-content">
        <CitationContext.Provider value={{ citations, byLabel, selectedEvidenceId, onOpenCitation }}>
          <Markdown
            remarkPlugins={[remarkGfm, citationPlugin]}
            skipHtml
            disallowedElements={['img', 'input']}
            urlTransform={(url) => /^#source-E[1-9]\d*$/.test(url) ? url : ''}
            components={markdownComponents}
          >
            {content}
          </Markdown>
        </CitationContext.Provider>
      </div>
      {citations.length ? (
        <div className="citation-list" aria-label="本次回答的引用">
          <span className="citation-list-label">引用来源</span>
          {citations.map((citation) => (
            <button
              type="button"
              key={citation.label}
              className="source-chip"
              aria-pressed={selectedEvidenceId === citation.evidence_id}
              onClick={(event) => onOpenCitation(citations, citation, event.currentTarget)}
              title={citationTitle(citation)}
            >
              {citation.source_kind === 'web' ? <Globe size={13} /> : <FileText size={13} />}
              <span className="chip-number">{citation.label}</span>
              <span className="truncate">{citationTitle(citation)}</span>
            </button>
          ))}
        </div>
      ) : <div className="no-citations"><FileText size={14} />
        {agent ? '这次回答没有可引用的来源。' : '这次回答没有可引用的文档片段。'}
      </div>}
    </article>
  )
}

type AnswerProgressProps = {
  task: Task
  draft?: string
  stage?: string
  disconnected?: boolean
  busy: boolean
  onCancel: (id: string) => void
  onRetry: (id: string) => void
}

export function AnswerProgress({
  task, draft, stage, disconnected, busy, onCancel, onRetry,
}: AnswerProgressProps) {
  const pending = isActive(task.status)
  const research = task.mode === 'research'
  const retry = !research && (task.status === 'failed' || task.status === 'cancelled' || task.status === 'interrupted')
  const errorCode = task.status === 'failed' && typeof task.error === 'object' ? task.error?.code : undefined
  const budgetExceeded = errorCode === 'BUDGET_EXCEEDED'
  const invalidCitation = errorCode === 'INVALID_CITATION'
  const failureHint = research
    ? taskError(task.error, '调研已停止。已保存的工作可在此查看，恢复选项见任务列表。')
    : budgetExceeded
    ? '这次查证已停止。可以缩小问题或来源范围后重新提问。'
    : invalidCitation ? '没有足够的有效引用来保存回答。可以补充来源后重新提问。'
    : task.status === 'cancelled'
    ? '你可以重新尝试这次提问。'
    : task.status === 'interrupted'
      ? '这次提问没有完成，你可以重新尝试。'
      : taskError(task.error, '没能完成这次回答。请重试，或缩小提问范围。')
  return (
    <div className={`answer-progress ${pending ? 'in-progress' : 'not-completed'}`}>
      <div className="progress-header">
        <div className="progress-status" role="status">
          {pending ? <LoaderCircle className="spinner" size={16} /> : <CircleAlert size={16} />}
          <span>{pending ? stageLabel(stage ?? task.stage, task.kind) ?? '正在处理问题'
            : budgetExceeded ? '已达到查证上限'
            : invalidCitation ? '未通过引用核对' : taskLabels[task.status]}</span>
          {pending && disconnected && <span className="connection-note">正在恢复实时更新</span>}
        </div>
        {pending && (
          <button type="button" className="text-button" disabled={busy || task.stage === 'cancel_requested'} onClick={() => onCancel(task.id)}>
            {research ? '取消调研' : '取消回答'}
          </button>
        )}
        {retry && (
          <button type="button" className="text-button" disabled={busy} onClick={() => onRetry(task.id)}>
            <RotateCcw size={14} /> 重试回答
          </button>
        )}
      </div>
      {pending && draft && <section className="draft-answer" aria-label="生成中的草稿">
        <p>草稿，引用尚未核对</p>
        <div>{draft}</div>
      </section>}
      {!pending && <p className="task-hint">{failureHint}</p>}
    </div>
  )
}
