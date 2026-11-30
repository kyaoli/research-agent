import { useState } from 'react'
import type { OpenCitation } from './Answer'
import { api, citationTitle } from './api'
import type { Citation } from './api'
import { useRemote } from './hooks'

type ReviewProps = {
  taskId: string
  citations: Citation[]
  onOpenCitation: OpenCitation
}

export function ReportReview(props: ReviewProps) {
  const [open, setOpen] = useState(false)
  return <details className="report-review" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>逐段核对</summary>
    {open && <ReviewRows key={props.taskId} {...props} />}
  </details>
}

function ReviewRows({ taskId, citations, onOpenCitation }: ReviewProps) {
  const { value, error, loading, refresh } = useRemote(taskId, api.reportReview)
  const [showAll, setShowAll] = useState(false)
  if (loading) return <p role="status">正在读取此版本的核对段落…</p>
  if (error || !value) return <p role="status">暂时无法读取此版本的核对段落。{' '}
    <button type="button" className="text-button" onClick={refresh}>重新加载核对段落</button>
  </p>
  if (!value.rows.length) return <p>此版本没有可逐段核对的正文。</p>

  const byLabel = new Map(citations.map((citation) => [citation.label, citation]))
  const flagged = value.rows.filter((row) =>
    !row.labels.length || row.missing_numbers.length || row.labels.some((label) => !byLabel.get(label)?.text),
  )
  const visible = showAll ? value.rows : flagged
  return <>
    <p>逐段查看主要发现、逐项分析、冲突与不确定性和结论。数字只与本段所引摘录比对，单位换算、适用条件和句意需人工核对。</p>
    <div className="review-filters" role="group" aria-label="核对段落筛选">
      <button type="button" aria-pressed={!showAll} onClick={() => setShowAll(false)}>需要核对（{flagged.length}）</button>
      <button type="button" aria-pressed={showAll} onClick={() => setShowAll(true)}>查看全部（{value.rows.length}）</button>
    </div>
    {visible.length === 0 && <p>当前没有引用或数字提示。选择「查看全部」可对照每段原文。</p>}
    {visible.map((row, index) => <section className="review-row" key={index}>
      <h3>{row.section}</h3>
      <p className="review-text">{row.text}</p>
      {!row.labels.length && <p className="review-hint">本段未标注引用。</p>}
      {row.missing_numbers.length > 0 && <p className="review-hint">所引摘录中未见数字 {row.missing_numbers.join('、')}。</p>}
      {row.labels.map((label) => {
        const citation = byLabel.get(label)
        if (!citation) return <p className="review-hint" key={label}>本版本缺少 {label} 的摘录。</p>
        return <div className="review-source" key={label}>
          <button type="button" className="source-chip" aria-label={`查看 ${label} 原文`}
            title={citationTitle(citation)} onClick={(event) => onOpenCitation(citations, citation, event.currentTarget)}>
            <span className="chip-number">{label}</span>
            <span className="truncate">{citationTitle(citation)}</span>
            <span>查看原文</span>
          </button>
          {citation.text ? <blockquote>{citation.text}</blockquote> : <p className="review-hint">本版本未保存该引用的摘录。</p>}
        </div>
      })}
    </section>)}
  </>
}
