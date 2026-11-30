import { ArrowUpRight, ChevronLeft, ChevronRight, Download, FileText, Globe, X } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ApiError, api, citationTitle, publicWebLink, safeFileUrl } from './api'
import type { Citation, DocumentCitation, DocumentItem, Locator, WebCitation } from './api'
import { useRemote } from './hooks'

export type SourceSelection = { citations: Citation[]; current: Citation }

function evidencePreview(value: string | null | undefined, allowedPath: string) {
  if (!value) return undefined
  try {
    const url = new URL(value, window.location.origin)
    if (url.origin !== window.location.origin || url.pathname !== allowedPath || url.search) return undefined
    const page = Number(/^#page=([1-9]\d*)$/.exec(url.hash)?.[1])
    return { pathname: url.pathname, page: Number.isSafeInteger(page) ? page : undefined }
  } catch { return undefined }
}

function locatorLabel(locator: Locator) {
  const labels = []
  if (locator.page_number) labels.push(`第 ${locator.page_number} 页`)
  if (locator.section) labels.push(locator.section)
  if (locator.paragraph) labels.push(`第 ${locator.paragraph} 段`)
  return labels.join(' / ')
}

export function Sources({
  selection, documents, onSelect, onClose, modal,
}: {
  selection: SourceSelection
  documents?: DocumentItem[]
  onSelect: (citation: Citation) => void
  onClose: () => void
  modal: boolean
}) {
  const { current, citations } = selection
  const head = useRef<HTMLHeadingElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const index = Math.max(0, citations.findIndex((citation) => citation.label === current.label))

  useEffect(() => { head.current?.focus() }, [])
  useEffect(() => {
    if (content.current) content.current.scrollTop = 0
  }, [current.evidence_id])

  return (
    <aside
      className="sources-panel"
      aria-label="引用来源"
      {...(modal ? { role: 'dialog', 'aria-modal': true, 'aria-labelledby': 'source-heading' } : {})}
    >
      <header className="panel-header">
        <div className="panel-title">
          <BookMark />
          <h2 id="source-heading" tabIndex={-1} ref={head}>引用来源</h2>
        </div>
        <button type="button" className="icon-button" aria-label="关闭来源" onClick={onClose}><X size={19} /></button>
      </header>
      <div className="source-nav" aria-label="切换引用">
        <div className="source-tabs">
          {citations.map((citation) => (
            <button
              type="button"
              className="source-tab"
              key={citation.label}
              aria-label={`查看引用 ${citation.label}`}
              aria-pressed={citation.label === current.label}
              onClick={() => onSelect(citation)}
            >{citation.label}</button>
          ))}
        </div>
        {citations.length > 1 && <div className="source-arrows">
          <button type="button" className="icon-button" aria-label="上一条引用" disabled={index === 0}
            onClick={() => onSelect(citations[index - 1])}><ChevronLeft size={16} /></button>
          <button type="button" className="icon-button" aria-label="下一条引用" disabled={index + 1 === citations.length}
            onClick={() => onSelect(citations[index + 1])}><ChevronRight size={16} /></button>
        </div>}
      </div>
      <div className="source-scroll" ref={content}>
        {current.source_kind === 'web'
          ? <WebSource current={current} />
          : <DocumentSource current={current} documents={documents} />}
      </div>
    </aside>
  )
}

function DocumentSource({ current, documents }: { current: DocumentCitation; documents?: DocumentItem[] }) {
  const preview = useRef<HTMLElement>(null)
  const [previewWidth, setPreviewWidth] = useState(0)
  const [zoomOverride, setZoomOverride] = useState(0)
  const detail = useRemote(current.evidence_id, api.evidence)
  const original = detail.value?.source_kind === 'web' ? undefined : detail.value
  const document = documents?.find((item) => item.id === current.document_id)
  const locators = original?.locators ?? current.locators ?? []
  const exists = (!documents || Boolean(document)) &&
    !(detail.error instanceof ApiError && [404, 410].includes(detail.error.status))
  const fileUrl = exists && safeFileUrl(original?.file_url ?? current.file_url, current.document_id)
  const isPdf = (document?.format ?? current.filename.split('.').at(-1))?.toLowerCase() === 'pdf'
  const highlight = original?.preview_status === 'highlight'
    ? evidencePreview(original.preview_url, `/api/evidence/${encodeURIComponent(current.evidence_id)}/highlight`) : undefined
  const pdfFile = fileUrl && (highlight?.pathname ?? fileUrl)
  const pages = original?.preview_status === 'document' ? [] : [...new Set(locators.flatMap((locator) =>
    typeof locator.page_number === 'number' && Number.isInteger(locator.page_number) && locator.page_number > 0
      ? [locator.page_number] : [],
  ))].sort((a, b) => a - b)
  const preferredPage = highlight?.page ?? (fileUrl && original?.preview_status === 'page'
    ? evidencePreview(original.preview_url, fileUrl)?.page : undefined)
  const [pageSelection, setPageSelection] = useState<{ evidenceId: string; page: number }>()
  const manualPage = pageSelection?.evidenceId === current.evidence_id && pages.includes(pageSelection.page)
    ? pageSelection.page : undefined
  const page = manualPage ?? preferredPage ?? pages[0]
  const pdfUrl = pdfFile && `${pdfFile}${page ? `#page=${page}` : ''}`
  const showPdf = Boolean(pdfUrl && isPdf)
  // Embedded Chrome can fit to the wrong width with FitH; size a portrait
  // A4/Letter page against the actual column width instead.
  const previewZoom = zoomOverride || Math.max(20, Math.floor((previewWidth - 28) / 8.16))
  const embedUrl = pdfFile && previewWidth > 0
    && `${pdfFile}#${page ? `page=${page}&` : ''}zoom=${previewZoom}&navpanes=0&toolbar=0`

  useLayoutEffect(() => {
    const element = preview.current
    if (!showPdf || !element) return
    const updateWidth = () => setPreviewWidth(element.clientWidth)
    updateWidth()
    const observer = new ResizeObserver(updateWidth)
    observer.observe(element)
    return () => observer.disconnect()
  }, [showPdf])

  return (
    <>
      <div className="source-document">
        <span className="file-mark"><FileText size={18} /></span>
        <div>
          <h3>{original?.filename ?? current.filename}</h3>
          <p>{locatorLabel(locators[0] ?? {}) || '未提供页码或段落位置'}</p>
        </div>
      </div>
      {locators.length > 1 && (
        <details className="locations">
          <summary>片段涉及 {locators.length} 处位置</summary>
          <ul>
            {[...new Set(locators.map(locatorLabel).filter(Boolean))].map((label) => <li key={label}>{label}</li>)}
          </ul>
        </details>
      )}
      <section className="excerpt" aria-label="提取片段">
        <h4>提取片段</h4>
        <blockquote>{original?.text ?? current.text}</blockquote>
      </section>
      {!exists && <p className="source-note" role="status">原文件已不可用。上方保留回答生成时的引用片段。</p>}
      {exists && Boolean(detail.error) && <p className="source-note">
        暂时无法刷新引用详情。<button type="button" className="inline-link" onClick={detail.refresh}>重试</button>
      </p>}
      {exists && !fileUrl && !detail.loading && <p className="source-note">没有可打开的原文件。你仍可查看上方的提取片段。</p>}
      {pdfUrl && isPdf && (
        <section className="pdf-preview" aria-label="PDF 预览" ref={preview}>
          <div className="pdf-toolbar">
            <h4>PDF 原文</h4>
            {pages.length > 1 && <label className="page-picker">
              <span className="sr-only">跳转到 PDF 页码</span>
              <select value={page} onChange={(event) => setPageSelection({
                evidenceId: current.evidence_id, page: Number(event.target.value),
              })}>
                {pages.map((number) => <option key={number} value={number}>第 {number} 页</option>)}
              </select>
            </label>}
            <label className="page-picker">
              <span className="sr-only">PDF 预览缩放</span>
              <select value={zoomOverride} onChange={(event) => setZoomOverride(Number(event.target.value))}>
                <option value={0}>按栏宽缩放</option>
                <option value={50}>50%</option>
                <option value={75}>75%</option>
                <option value={100}>100%</option>
              </select>
            </label>
            <a href={pdfUrl} target="_blank" rel="noopener noreferrer" className="inline-link">
              新标签页打开 <ArrowUpRight size={14} />
            </a>
          </div>
          {embedUrl && <iframe key={embedUrl} src={embedUrl} title={`PDF 原文：${current.filename}${page ? `，第 ${page} 页` : ''}`} />}
          <p className="source-note">{highlight ? '已按原文坐标高亮引用。' : !detail.loading &&
            (page ? '暂无可用的精确坐标，已定位到引用页。' : '暂无精确坐标或页码，已打开原文件。')}
            {' '}如果浏览器未显示预览，可在新标签页打开。</p>
        </section>
      )}
      {fileUrl && !isPdf && (
        <a href={fileUrl} download={current.filename} className="button secondary download-file">
          <Download size={16} /> 下载原文件
        </a>
      )}
    </>
  )
}

const fetchedTimeFormat = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'short',
})

function WebSource({ current }: { current: WebCitation }) {
  const detail = useRemote(current.evidence_id, api.evidence)
  const snapshot = detail.value?.source_kind === 'web' && detail.value.snapshot_id === current.snapshot_id
    ? detail.value : current
  const link = publicWebLink(snapshot.url)
  const fetchedAt = snapshot.fetched_at ? new Date(snapshot.fetched_at) : null
  const locationLabels = [...new Set(snapshot.locators.map(locatorLabel).filter(Boolean))]

  return (
    <>
      <div className="source-document">
        <span className="file-mark"><Globe size={18} /></span>
        <div>
          <h3>{citationTitle(current)}</h3>
          {link && <a href={link.href} target="_blank" rel="noopener noreferrer" className="web-source-link">
            {link.hostname}{link.pathname === '/' ? '' : link.pathname} <ArrowUpRight size={13} />
          </a>}
        </div>
      </div>
      <div className="web-source-meta">
        {fetchedAt && Number.isFinite(fetchedAt.getTime()) && <p>
          抓取于 <time dateTime={fetchedAt.toISOString()}>{fetchedTimeFormat.format(fetchedAt)}</time>
        </p>}
        {locationLabels.map((label) => <p key={label}>{label}</p>)}
      </div>
      <section className="excerpt" aria-label="快照片段">
        <h4>网页快照片段</h4>
        <blockquote>{snapshot.text}</blockquote>
      </section>
      {link && <p className="source-note">原网页内容可能已更新。</p>}
      {Boolean(detail.error) && <p className="source-note">
        当前显示回答保存时的片段。<button type="button" className="inline-link" onClick={detail.refresh}>重试加载详情</button>
      </p>}
    </>
  )
}

function BookMark() {
  return (
    <svg width="19" height="19" viewBox="0 0 20 20" fill="none" aria-hidden="true">
      <path d="M5 4h10v12l-5-3-5 3V4Zm3 3h4" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  )
}
