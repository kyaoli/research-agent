import { Download, FileText, Globe } from 'lucide-react'
import { useEffect, useState } from 'react'
import { FinalAnswer } from './Answer'
import type { OpenCitation } from './Answer'
import { answerResult, api, citationTitle, isActive, publicWebLink } from './api'
import type { AnswerResult, Citation, DocumentItem, ResearchWork, Task } from './api'
import { useRemote } from './hooks'
import { ReportReview } from './ReportReview'
import type { ActionResult } from './TaskList'

function markdownText(value: string) {
  return value.replace(/[\p{Cc}\p{Cf}\s]+/gu, ' ').trim()
    .replace(/[^\p{L}\p{N}\p{M} .-]/gu, (character) => '&#' + character.codePointAt(0) + ';')
}

function sourceLocator(citation: Citation) {
  if (!/^E[1-9]\d*$/.test(citation.label)) return []
  const label = '- \\[' + citation.label + '\\] '
  if (citation.source_kind === 'web') {
    const url = publicWebLink(citation.url)
    return url ? [label + '<' + url.href.replace(/[<>]/g, (character) => encodeURIComponent(character)) + '>'] : []
  }
  const locations = [...new Set(citation.locators.map((locator) => {
    const parts = []
    if (Number.isInteger(locator.page_number) && Number(locator.page_number) > 0) parts.push('第 ' + locator.page_number + ' 页')
    if (locator.section?.trim()) parts.push('章节：' + markdownText(locator.section))
    if (Number.isInteger(locator.paragraph) && Number(locator.paragraph) > 0) parts.push('第 ' + locator.paragraph + ' 段')
    return parts.join(' / ')
  }).filter(Boolean))]
  return [label + markdownText(citation.filename) + (locations.length ? '（' + locations.join('；') + '）' : '')]
}

export function ResearchProgress({ task, documents, attempts, canRegenerate, busy, onRegenerate, result, selectedEvidenceId, onOpenCitation, onCloseCitation }: {
  task: Task
  documents: DocumentItem[]
  attempts: Task[]
  canRegenerate: boolean
  busy: boolean
  onRegenerate: (id: string) => Promise<ActionResult>
  result?: AnswerResult
  selectedEvidenceId?: string
  onOpenCitation: OpenCitation
  onCloseCitation: () => void
}) {
  const active = isActive(task.status)
  const currentWork = useRemote(task.id, api.research, task.status)
  const refreshCurrent = currentWork.refresh
  const history = useRemote(task.id, api.reportHistory, task.status)
  const [versionId, setVersionId] = useState('')
  const [confirmRegenerate, setConfirmRegenerate] = useState(false)
  const [regenerateError, setRegenerateError] = useState('')
  useEffect(() => {
    if (!active) return
    const timer = window.setInterval(refreshCurrent, 4000)
    return () => window.clearInterval(timer)
  }, [active, refreshCurrent, task.id])

  const savedReports = (history.value?.attempts ?? attempts).flatMap((attempt) => {
    const snapshot = attempt.result && 'report' in attempt.result ? attempt.result.report : null
    return snapshot?.markdown ? [{ task: attempt, report: snapshot }] : []
  })
  const latestReport = savedReports.at(-1)
  // A current partial view may come from saved notes without a committed report.
  const currentPartial = latestReport?.task.id !== task.id && currentWork.value?.report
  const selectedReport = savedReports.find((item) => item.task.id === versionId) ?? (currentPartial ? undefined : latestReport)
  const report = selectedReport?.report ?? currentWork.value?.report
  const currentPublished = Boolean(history.value && latestReport?.task.id === task.id && task.status === 'succeeded')
  const otherReportId = selectedReport && selectedReport.task.id !== task.id ? selectedReport.task.id : null
  const historicalWork = useRemote(otherReportId, api.research)
  const reportWork = otherReportId ? historicalWork : currentWork
  const showCurrentAlongside = Boolean(otherReportId && (active || task.status === 'cancelled'))
  const notebookProps = { documents, selectedEvidenceId, onOpenCitation }

  async function regenerate() {
    setRegenerateError('')
    const response = await onRegenerate(task.id)
    if ('error' in response) setRegenerateError(response.error)
    else {
      setConfirmRegenerate(false)
      setVersionId('')
    }
  }

  function downloadReport() {
    if (!report?.markdown) return
    const locators = report.citations.flatMap(sourceLocator)
    const appendix = locators.length ? '\n\n## 来源定位\n\n' + locators.join('\n') + '\n' : ''
    const url = URL.createObjectURL(new Blob([report.markdown, appendix], { type: 'text/markdown;charset=utf-8' }))
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = report.completion === 'complete' ? '研究报告.md' : '部分研究报告.md'
    anchor.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  return <section className="research-work" aria-label="深度调研成果">
    <header className="research-header">
      <h2>深度调研</h2>
      {report && <span className={`research-badge ${report.completion}`}>
        {report.completion === 'complete' ? '完整报告' : '部分成果'}
      </span>}
      {!report && !active && !currentWork.loading && !currentWork.error && <span className="research-badge partial">
        {currentWork.value?.evidence.length || currentWork.value?.notes.length ? '部分成果' : '未生成报告'}
      </span>}
    </header>
    {showCurrentAlongside && <section aria-label="本次调研进度">
      <h3>本次调研进度</h3>
      <ResearchNotebook record={currentWork} {...notebookProps} />
    </section>}
    {savedReports.length > 0 && <label className="report-version">查看报告版本
      <select value={selectedReport?.task.id ?? ''} onChange={(event) => {
        setVersionId(event.target.value)
        if (selectedEvidenceId) onCloseCitation()
      }}>
        {savedReports.map((item, index) => <option key={item.task.id} value={item.task.id}>
          版本 {index + 1}{item.report.completion === 'partial' ? '（部分成果）' : ''}
        </option>)}
        {currentPartial && <option value="">本次部分成果</option>}
      </select>
    </label>}
    <section aria-label={selectedReport ? '所选报告的研究记录' : '本次任务的研究记录'}>
      {showCurrentAlongside && <h3>所选报告的研究记录</h3>}
      <ResearchNotebook record={reportWork} {...notebookProps} />
    </section>
    {report?.reason && <p className="research-reason">{report.reason}</p>}
    {report?.markdown && <>
      <div className="report-controls">
        <div className="report-downloads">
          <button type="button" className="button secondary research-download" onClick={downloadReport}>
            <Download size={15} /> 下载报告 Markdown
          </button>
          {selectedReport && history.value && <>
            <a href={api.reportUrl(selectedReport.task.id, 'pdf')} className="button secondary">下载 PDF</a>
            <a href={api.reportUrl(selectedReport.task.id, 'docx')} className="button secondary">下载 DOCX</a>
          </>}
        </div>
        {currentPublished && canRegenerate && !confirmRegenerate && <button type="button" className="text-button"
          disabled={busy} onClick={() => setConfirmRegenerate(true)}>生成新版报告</button>}
        {currentPublished && canRegenerate && confirmRegenerate && <div className="report-regenerate">
          <p>开始新的调研尝试并保留已发布版本。新尝试可能产生费用。</p>
          <button type="button" className="button primary" onClick={() => void regenerate()} disabled={busy}>确认生成新版</button>
          <button type="button" className="button secondary" onClick={() => setConfirmRegenerate(false)} disabled={busy}>返回</button>
          {regenerateError && <p className="modal-error" role="alert">{regenerateError}</p>}
        </div>}
      </div>
      {selectedReport && <ReportReview taskId={selectedReport.task.id} citations={selectedReport.report.citations}
        onOpenCitation={onOpenCitation} />}
      <FinalAnswer content={report.markdown} citations={report.citations}
        result={selectedReport ? answerResult(selectedReport.task) : result} agent
        label="研究报告" selectedEvidenceId={selectedEvidenceId} onOpenCitation={onOpenCitation} />
    </>}
  </section>
}

function ResearchNotebook({ record, documents, selectedEvidenceId, onOpenCitation }: {
  record: ReturnType<typeof useRemote<ResearchWork>>
  documents: DocumentItem[]
  selectedEvidenceId?: string
  onOpenCitation: OpenCitation
}) {
  const { value, refresh, error, loading } = record
  const scope = value?.scope
  const evidence = value?.evidence ?? []
  const byId = new Map(evidence.map((citation) => [citation.evidence_id, citation]))
  const fileNames = new Map(documents.map((document) => [document.id, document.filename]))

  function sourceButtons(citations: Citation[], label: string, navigation = citations) {
    return citations.length > 0 && <div className="research-sources" aria-label={label}>
      {citations.map((citation) => (
        <button type="button" key={citation.evidence_id} className="source-chip"
          title={citationTitle(citation)} aria-pressed={selectedEvidenceId === citation.evidence_id}
          onClick={(event) => onOpenCitation(navigation, citation, event.currentTarget)}>
          {citation.source_kind === 'web' ? <Globe size={13} /> : <FileText size={13} />}
          <span className="chip-number">{citation.label}</span>
          <span className="truncate">{citationTitle(citation)}</span>
        </button>
      ))}
    </div>
  }

  return <>
    {loading && <p role="status">正在读取研究记录…</p>}
    {Boolean(error) && <p className="research-load-error">暂时无法读取研究记录。{' '}
      <button type="button" className="text-button" onClick={refresh}>重新加载研究记录</button>
    </p>}
    {value && scope && <>
      <div className="research-scope">
        <p><strong>研究目标：</strong>{value.goal}</p>
        <p><strong>文档范围：</strong>{scope.document_ids.length
          ? scope.document_ids.map((id) => fileNames.get(id) ?? '不可用的文档').join('、') : '无文档'}</p>
        <p><strong>联网范围：</strong>{scope.allow_web ? '公开网页' : '不联网'}
          {scope.allow_web && scope.web_domains.length > 0 && ` · ${scope.web_domains.join('、')}`}
          {scope.allow_web && (scope.web_date_from || scope.web_date_to) &&
            ` · ${scope.web_date_from ?? '不限起始日期'} 至 ${scope.web_date_to ?? '不限结束日期'}`}</p>
      </div>
      <details className="research-notes" open>
        <summary>研究笔记 · 版本 {value.version} · {value.notes.length} 个子问题</summary>
        {!value.notes.length && <p>暂无已保存的研究笔记。</p>}
        {value.notes.length > 0 && <ol>
          {value.notes.map((note) => (
            <li key={note.subquestion}>
              <h3>{note.subquestion}</h3>
              {note.finding && <p><strong>发现：</strong>{note.finding}</p>}
              {note.gap && <p><strong>证据缺口：</strong>{note.gap}</p>}
              {note.conflict && <p><strong>来源矛盾：</strong>{note.conflict}</p>}
              {sourceButtons([...new Set(note.evidence_ids)].flatMap((id) => byId.get(id) ?? []), '子问题引用', evidence)}
            </li>
          ))}
        </ol>}
        {evidence.length > 0 && <><h3>已保存的证据</h3>{sourceButtons(evidence, '已保存的证据')}</>}
      </details>
    </>}
  </>
}
