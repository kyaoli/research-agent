import {
  BookCopy, ChevronDown, Ellipsis, FileText, FolderOpen, History, LoaderCircle,
  MessageSquare, Plus, RotateCcw, Trash2, Upload, X,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { documentLabels, isActive, stageLabel, taskError } from './api'
import type { Conversation, DocumentItem, KnowledgeBase, Library, Task } from './api'

export type UploadIssue = { id: number; file: File; message: string; retryable: boolean }
export type UploadProgress = { finished: number; total: number }
export type DocumentAction = 'delete' | 'reindex' | 'cancel' | 'retry'

type SidebarProps = {
  readOnly: boolean
  bases?: KnowledgeBase[]
  selectedBase: string
  library?: Library
  loading: boolean
  error: string | null
  selectedDocuments: string[]
  selectedConversation: string
  uploading?: UploadProgress
  uploadIssues: UploadIssue[]
  isBusy: (id: string) => boolean
  visible: boolean
  mobile: boolean
  onClose: () => void
  onSelectBase: (id: string) => void
  onCreateBase: () => void
  onUpload: () => void
  onRetryUpload: (id: number) => void
  onDismissUpload: (id: number) => void
  onToggleDocument: (id: string) => void
  onDocumentAction: (action: DocumentAction, document: DocumentItem, task?: Task) => void
  onCreateConversation: () => void
  onSelectConversation: (id: string) => void
  onRefresh: () => void
}

function documentTask(document: DocumentItem, tasks: Task[]) {
  const direct = tasks.find((task) => task.id === document.task_id)
  if (direct && isActive(direct.status)) return direct
  const matches = tasks.filter((task) => task.kind === 'ingest' && (
    task.document_id === document.id ||
    (task.result && 'document_id' in task.result && task.result.document_id === document.id)
  ))
  matches.sort((a, b) => b.created_at.localeCompare(a.created_at))
  return matches[0] ?? direct
}

function DocumentRow({
  document, task, checked, expanded, busy, readOnly, onToggle, onMenu, onAction,
}: {
  document: DocumentItem
  task?: Task
  readOnly: boolean
  checked: boolean
  expanded: boolean
  busy: boolean
  onToggle: () => void
  onMenu: () => void
  onAction: (action: DocumentAction) => void
}) {
  const pending = isActive(task?.status) || isActive(document.status)
  const ready = document.status === 'ready'
  const lastIndexStopped = Boolean(ready && ['failed', 'cancelled', 'interrupted'].includes(task?.status ?? ''))
  const retry = !pending && (lastIndexStopped || ['failed', 'cancelled', 'interrupted'].includes(document.status))
  const actionId = `doc-actions-${document.id}`
  const status = pending
    ? task?.status === 'queued' ? '等待入库' : stageLabel(task?.stage) ?? '正在入库'
    : documentLabels[document.status]
  return (
    <li className={`document-item ${checked ? 'document-selected' : ''}`}>
      <div className="document-row">
        <input
          type="checkbox"
          className="document-check"
          aria-label={`选择文档 ${document.filename}`}
          title={ready ? '添加到提问范围' : '入库后可选择'}
          disabled={!ready && !checked}
          checked={checked}
          onChange={onToggle}
        />
        <FileText className="document-icon" size={16} />
        <div className="document-info">
          <span className="document-name truncate" title={document.filename}>{document.filename}</span>
          <span className="document-meta">
            <span className="document-format">{document.format.toUpperCase()}</span>
            <span className={`document-status ${pending ? 'working' : document.status}`}>
              {pending ? <LoaderCircle size={11} className="spinner" /> : <span className="status-dot" />}
              {status}
            </span>
          </span>
        </div>
        {!readOnly && <button
          type="button"
          className="icon-button document-action-toggle"
          aria-label={`${document.filename} 的操作`}
          aria-expanded={expanded}
          aria-controls={actionId}
          onClick={onMenu}
        ><Ellipsis size={18} /></button>}
      </div>
      {!readOnly && (expanded || (pending && task && isActive(task.status)) || retry) && (
        <div className="document-controls" id={actionId}>
          {retry && <p className="document-hint">
            {lastIndexStopped
              ? '重建索引未完成，仍可使用现有索引。'
              : document.status === 'failed'
              ? taskError(document.error, '没能完成入库。请重试，或检查文件后重新上传。')
              : '这份文档还不能用于提问。'}
          </p>}
          <div className="document-buttons">
            {pending && task && isActive(task.status) && <button
              type="button" className="text-button" disabled={busy} onClick={() => onAction('cancel')}
              aria-label={`取消入库 ${document.filename}`}
            >取消入库</button>}
            {retry && <button type="button" className="text-button" disabled={busy} onClick={() => onAction('retry')}
              aria-label={`重试入库 ${document.filename}`}
            ><RotateCcw size={13} /> 重试入库</button>}
            {expanded && !pending && !retry && <button type="button" className="text-button" disabled={busy}
              onClick={() => onAction('reindex')} aria-label={`重建索引 ${document.filename}`}
            ><RotateCcw size={13} /> 重建索引</button>}
            {expanded && <button type="button" className="text-button danger-text" disabled={busy}
              onClick={() => onAction('delete')} aria-label={`删除文档 ${document.filename}`}
            ><Trash2 size={13} /> 删除文档</button>}
          </div>
        </div>
      )}
    </li>
  )
}

function conversationTitle(conversation: Conversation) {
  const title = conversation.title?.trim()
  return !title || /^(new conversation|untitled)$/i.test(title) ? '新会话' : title
}

export { conversationTitle }

export function LibrarySidebar({
  readOnly,
  bases, selectedBase, library, loading, error, selectedDocuments, selectedConversation,
  uploading, uploadIssues, isBusy, visible, mobile, onClose, onSelectBase, onCreateBase,
  onUpload, onRetryUpload, onDismissUpload, onToggleDocument, onDocumentAction,
  onCreateConversation, onSelectConversation, onRefresh,
}: SidebarProps) {
  const [expandedId, setExpandedId] = useState('')
  const panelTitle = useRef<HTMLHeadingElement>(null)
  const showOnMobile = mobile && visible
  const documents = library?.documents ?? []
  const conversations = [...(library?.conversations ?? [])].sort((a, b) => b.created_at.localeCompare(a.created_at))
  const tasks = library?.tasks ?? []

  useEffect(() => {
    if (showOnMobile) panelTitle.current?.focus()
  }, [showOnMobile])

  return (
    <aside
      className={`library-sidebar ${visible ? 'drawer-open' : ''}`}
      aria-label="资料与会话"
      {...(showOnMobile ? { role: 'dialog', 'aria-modal': true, 'aria-labelledby': 'library-heading' } : {})}
    >
      <header className="panel-header library-mobile-header">
        <h2 id="library-heading" tabIndex={-1} ref={panelTitle}>资料与会话</h2>
        <button type="button" className="icon-button" aria-label="关闭资料与会话" onClick={onClose}><X size={19} /></button>
      </header>
      <div className="library-scroll">
        <section className="library-section base-section" aria-label="资料库">
          <div className="section-heading">
            <h2><BookCopy size={16} /> 资料库</h2>
            <button type="button" className="icon-button" aria-label="新建资料库"
              title="新建资料库" onClick={onCreateBase}><Plus size={17} /></button>
          </div>
          <label className="base-select">
            <span className="sr-only">选择资料库</span>
            <FolderOpen size={16} />
            <select value={selectedBase} onChange={(event) => onSelectBase(event.target.value)} disabled={!bases?.length}>
              <option value="" disabled>{bases ? '暂无资料库' : '正在加载'}</option>
              {bases?.map((base) => <option key={base.id} value={base.id}>{base.name}</option>)}
            </select>
            <ChevronDown size={14} className="select-chevron" />
          </label>
        </section>
        {error && <div className="library-error" role="status">
          <p>{error}</p><button type="button" className="inline-link" onClick={onRefresh}>重新加载</button>
        </div>}
        <section className="library-section documents-section" aria-labelledby="documents-heading">
          <div className="section-heading">
            <h2 id="documents-heading"><FileText size={16} /> 文档</h2>
            {!!documents.length && <span className="section-count">{documents.length}</span>}
          </div>
          {readOnly ? <p className="list-hint">公共示例库 · 只读，可在个人会话中提问</p> : <button
            type="button" className="button upload-button" onClick={onUpload} disabled={!selectedBase || Boolean(uploading)}
          >
            {uploading ? <LoaderCircle className="spinner" size={16} /> : <Upload size={16} />}
            {uploading ? `上传中 ${uploading.finished} / ${uploading.total}` : '上传文档'}
          </button>}
          {uploadIssues.length > 0 && <ul className="upload-errors" aria-label="上传失败的文件">
            {uploadIssues.map((issue) => (
              <li key={issue.id} className="upload-error" role="status">
                <div>
                  <strong className="truncate" title={issue.file.name}>{issue.file.name}</strong>
                  <button type="button" className="icon-button" aria-label={`关闭 ${issue.file.name} 的提示`}
                    onClick={() => onDismissUpload(issue.id)}><X size={14} /></button>
                </div>
                <p>{issue.message}</p>
                {issue.retryable && <button type="button" className="text-button" disabled={Boolean(uploading)}
                  onClick={() => onRetryUpload(issue.id)}>重试上传</button>}
              </li>
            ))}
          </ul>}
          {documents.length ? (
            <>
              <p className="list-hint">勾选文档可缩小提问范围。</p>
              <ul className="document-list">
                {documents.map((document) => {
                  const task = documentTask(document, tasks)
                  return <DocumentRow
                    readOnly={readOnly} key={document.id}
                    document={document}
                    task={task}
                    checked={selectedDocuments.includes(document.id)}
                    expanded={expandedId === document.id}
                    busy={isBusy(document.id)}
                    onToggle={() => onToggleDocument(document.id)}
                    onMenu={() => setExpandedId(expandedId === document.id ? '' : document.id)}
                    onAction={(action) => onDocumentAction(action, document, task)}
                  />
                })}
              </ul>
            </>
          ) : <p className="list-hint">{loading ? '正在加载文档…' : 'PDF、DOCX、TXT、Markdown，每份不超过 20 MiB。'}</p>}
        </section>
        <section className="library-section conversations-section" aria-labelledby="conversations-heading">
          <div className="section-heading">
            <h2 id="conversations-heading"><History size={16} /> 会话记录</h2>
            <button type="button" className="icon-button" aria-label="新建会话" title="新建会话"
              onClick={onCreateConversation} disabled={!selectedBase || isBusy('new-conversation')}><Plus size={17} /></button>
          </div>
          {conversations.length ? (
            <ul className="conversation-list">
              {conversations.map((conversation) => (
                <li key={conversation.id}>
                  <button
                    type="button"
                    className="conversation-button"
                    aria-current={conversation.id === selectedConversation ? 'true' : undefined}
                    title={conversationTitle(conversation)}
                    onClick={() => onSelectConversation(conversation.id)}
                  >
                    <MessageSquare size={15} /> <span className="truncate">{conversationTitle(conversation)}</span>
                  </button>
                </li>
              ))}
            </ul>
          ) : <p className="list-hint">第一次提问后，会话会显示在这里。</p>}
        </section>
      </div>
    </aside>
  )
}
