export type ErrorInfo = { code: string; message: string }
export type User = { id: string; username: string; is_demo: boolean }
export type KnowledgeBase = { visibility: 'private' | 'public_demo'; id: string; name: string; created_at: string }
export type DocumentStatus = 'queued' | 'processing' | 'ready' | 'failed' | 'cancelled' | 'interrupted' | 'deleted'
export type DocumentItem = {
  id: string
  knowledge_base_id: string
  filename: string
  format: string
  status: DocumentStatus
  created_at: string
  error: ErrorInfo | string | null
  chunk_count: number
  task_id?: string | null
}
export type Locator = {
  page_number?: number | null
  section?: string | null
  paragraph?: number | null
}
type CitationDetails = {
  label: string
  evidence_id: string
  source_id?: string
  snapshot_id?: string
  filename: string
  title?: string
  text: string
  locators: Locator[]
}
export type DocumentCitation = CitationDetails & {
  source_kind?: 'document'
  document_id: string
  file_url: string | null
}
export type WebCitation = CitationDetails & {
  source_kind: 'web'
  document_id: null
  file_url: null
  url: string | null
  fetched_at: string | null
}
export type Citation = DocumentCitation | WebCitation
export type QuestionMode = 'rag' | 'agent' | 'research'
export type QuestionOptions = {
  mode: QuestionMode
  allow_web: boolean
  web_domains: string[]
  web_date_from: string | null
  web_date_to: string | null
}
export type AnswerResult = {
  answer: string
  citations: Citation[]
  refused: boolean
  degraded: boolean
  mode?: QuestionMode
  model_requests?: number
  tool_calls?: number
  report?: ResearchReport | null
}
export type ResearchReport = { completion: 'complete' | 'partial'; markdown: string; citations: Citation[]; reason: string | null }
export type ReportReviewRow = { section: string; text: string; labels: string[]; missing_numbers: string[] }
export type ResearchWork = {
  goal: string
  scope: Omit<QuestionOptions, 'mode'> & { document_ids: string[] }
  version: number
  notes: { subquestion: string; finding: string; gap: string; conflict: string; evidence_ids: string[] }[]
  evidence: Citation[]
  report: ResearchReport | null
}
export type Conversation = {
  id: string
  knowledge_base_id: string
  title: string
  created_at: string
}
export type Message = {
  id: string
  role: 'user' | 'assistant'
  content: string
  created_at: string
  task_id: string | null
  citations: Citation[]
  status: string
}
export type ConversationDetail = Conversation & { messages: Message[] }
export type TaskStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
export type Task = Partial<QuestionOptions> & {
  id: string
  knowledge_base_id: string
  kind: 'ingest' | 'answer'
  status: TaskStatus
  stage: string
  created_at: string
  error: ErrorInfo | string | null
  result: AnswerResult | { document_id: string } | null
  document_id?: string | null
  conversation_id?: string | null
  retry_of?: string | null
  resume_of?: string | null
}
export type Resume = { eligible: boolean; reason: string | null; checkpoint: {
  stage: string; created_at: string; evidence_count: number; note_count: number
} | null }
type CostEstimate = { amount: number | null; currency: string | null; reason: string | null }
export type TaskUsage = { elapsed_ms?: number | null; estimate: CostEstimate; basis?: string; calls: {
  seq: number; model: string; elapsed_ms: number | null; estimate: CostEstimate
  usage?: { input_tokens?: number | null; output_tokens?: number | null } | null
}[] }
type QuestionReceipt = { task_id: string; conversation_id: string }
export type RunEvent = {
  seq: number
  task_id: string
  type: string
  data: { stage?: string; delta?: string } & Record<string, unknown>
  created_at: string
}
export type Evidence = (Omit<DocumentCitation, 'label'> & {
  preview_url?: string | null; preview_status?: 'highlight' | 'page' | 'document' | null
}) | Omit<WebCitation, 'label'>
export type Library = { documents: DocumentItem[]; conversations: Conversation[]; tasks: Task[] }

export class ApiError extends Error {
  constructor(public code: string, message: string, public status: number) {
    super(message)
  }
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(path, options).catch((cause: unknown) => {
    if (cause instanceof DOMException && cause.name === 'AbortError') throw cause
    throw new ApiError('CONNECTION', '无法连接到工作台。请检查网络后重试。', 0)
  })
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith('/api/auth/')) window.dispatchEvent(new Event('session-expired'))
    const data = await response.json().catch(() => null) as { error?: ErrorInfo } | null
    throw new ApiError(data?.error?.code ?? 'REQUEST_FAILED', data?.error?.message ?? '', response.status)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

const segment = encodeURIComponent
const byBase = (path: string, id: string) => `${path}?knowledge_base_id=${segment(id)}`
const post = (body?: unknown): RequestInit => ({
  method: 'POST',
  ...(body === undefined ? {} : {
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }),
})

async function items<T>(path: string, signal?: AbortSignal) {
  return (await request<{ items: T[] }>(path, { signal })).items
}

export const api = {
  me: (signal?: AbortSignal) => request<{ user: User }>('/api/auth/me', { signal, cache: 'no-store' }),
  signIn: (action: 'register' | 'login', username: string, password: string) =>
    request<{ user: User }>(`/api/auth/${action}`, post({ username, password })),
  demo: () => request<{ user: User }>('/api/auth/demo', post()),
  logout: () => request<void>('/api/auth/logout', post()),
  knowledgeBases: (signal?: AbortSignal) => items<KnowledgeBase>('/api/knowledge-bases', signal),
  createBase: (name: string) => request<KnowledgeBase>('/api/knowledge-bases', post({ name })),
  async library(id: string, signal?: AbortSignal): Promise<Library> {
    const [documents, conversations, tasks] = await Promise.all([
      items<DocumentItem>(byBase('/api/documents', id), signal),
      items<Conversation>(byBase('/api/conversations', id), signal),
      items<Task>(byBase('/api/tasks', id), signal),
    ])
    return { documents: documents.filter((document) => document.status !== 'deleted'), conversations, tasks }
  },
  upload(id: string, file: File) {
    const body = new FormData()
    body.append('knowledge_base_id', id)
    body.append('file', file)
    return request<{ document: DocumentItem; task_id: string | null; duplicate: boolean }>(
      '/api/documents', { method: 'POST', body },
    )
  },
  deleteDocument: (id: string) => request<{ status: 'deleted' }>(`/api/documents/${segment(id)}`, { method: 'DELETE' }),
  reindex: (id: string) => request<{ document: DocumentItem; task_id: string }>(`/api/documents/${segment(id)}/reindex`, post()),
  createConversation: (id: string) => request<Conversation>('/api/conversations', post({ knowledge_base_id: id })),
  conversation: (id: string, signal?: AbortSignal) =>
    request<ConversationDetail>(`/api/conversations/${segment(id)}`, { signal }),
  ask(conversationId: string, question: string, documentIds: string[], settings: QuestionOptions | undefined, key: string) {
    const requestOptions = post({ conversation_id: conversationId, question, document_ids: documentIds, ...settings })
    requestOptions.headers = { ...requestOptions.headers, 'Idempotency-Key': key }
    return request<QuestionReceipt>('/api/questions', requestOptions)
  },
  receipt: (conversationId: string, key: string) => request<QuestionReceipt>(
    `/api/questions/receipt?conversation_id=${segment(conversationId)}`, { cache: 'no-store', headers: { 'Idempotency-Key': key } }),
  task: (id: string, signal?: AbortSignal) => request<Task>(`/api/tasks/${segment(id)}`, { signal }),
  research: (id: string, signal?: AbortSignal) => request<ResearchWork>(`/api/tasks/${segment(id)}/research`, { signal }),
  cancel: (id: string) => request<Task>(`/api/tasks/${segment(id)}/cancel`, post()),
  retry: (id: string) => request<Task>(`/api/tasks/${segment(id)}/retry`, post()),
  checkpoint: (id: string, signal?: AbortSignal) => request<Resume>(`/api/tasks/${segment(id)}/resume`, { signal }),
  resume: (id: string) => request<Task>(`/api/tasks/${segment(id)}/resume`, post()),
  regenerate: (id: string) => request<Task>(`/api/tasks/${segment(id)}/regenerate`, post()),
  reportHistory: (id: string, signal?: AbortSignal) =>
    request<{ attempts: Task[] }>(`/api/tasks/${segment(id)}/history`, { signal }),
  reportReview: (id: string, signal?: AbortSignal) =>
    request<{ rows: ReportReviewRow[] }>(`/api/tasks/${segment(id)}/report-review`, { signal }),
  reportUrl: (id: string, suffix: 'pdf' | 'docx') => `/api/tasks/${segment(id)}/report.${suffix}`,
  usage: (id: string, signal?: AbortSignal) => request<TaskUsage>(`/api/tasks/${segment(id)}/usage`, { signal }),
  eventsUrl: (id: string) => `/api/tasks/${segment(id)}/events`,
  trace: (id: string, signal?: AbortSignal) => items<RunEvent>(`/api/tasks/${segment(id)}/trace`, signal),
  evidence: (id: string, signal?: AbortSignal) =>
    request<Evidence>(`/api/evidence/${segment(id)}`, { signal }),
}

export function isActive(status: string | null | undefined) {
  return status === 'queued' || status === 'running' || status === 'processing' || status === 'pending'
}

export const taskLabels: Record<TaskStatus, string> = {
  queued: '等待处理',
  running: '处理中',
  succeeded: '已完成',
  failed: '处理失败',
  cancelled: '已取消',
  interrupted: '处理已中断',
}

export const documentLabels: Record<DocumentStatus, string> = {
  queued: '等待入库',
  processing: '正在入库',
  ready: '可提问',
  failed: '入库失败',
  cancelled: '已取消',
  interrupted: '入库已中断',
  deleted: '已删除',
}

const stages: Record<string, string> = {
  queued: '等待处理',
  processing: '正在处理',
  started: '正在准备',
  running: '正在处理',
  parse: '正在解析文档',
  parsing: '正在解析文档',
  embedding: '正在生成索引',
  indexing: '正在建立索引',
  publishing: '正在保存索引',
  retrieving: '正在查找相关片段',
  retrieval: '正在查找相关片段',
  generating: '正在组织回答',
  answering: '正在组织回答',
  researching: '正在查证',
  agent: '正在查证',
  validating: '正在核对引用',
  saving: '正在保存回答',
  cancel_requested: '已请求取消，等待任务停止',
}

export const stageLabel = (stage?: string | null, kind?: Task['kind']) => (
  stage === 'publishing' && kind === 'answer' ? '正在提交报告' : stage ? stages[stage] : undefined
)
export const answerResult = (task?: Task | null): AnswerResult | undefined => (
  task?.status === 'succeeded' && task.result && 'answer' in task.result ? task.result : undefined
)

export function errorHint(error: unknown, fallback: string): string {
  if (!(error instanceof ApiError)) return fallback
  if (error.code === 'CONNECTION') return error.message
  if (error.status === 413) return '文件超过 20 MiB，请缩小文件后重新上传。'
  if (error.status === 415) return '请选择 PDF、DOCX、TXT 或 Markdown 文件。'
  if (error.status === 404) return '这项内容已不存在。请刷新资料库后再试。'
  if (error.status === 409) return '当前操作与正在处理的任务冲突。请稍等片刻或先取消任务。'
  if (error.status === 403) return '当前资料或操作不可用。请检查所选资料库和文档范围。'
  if (error.status === 422 && /ready|scope/i.test(error.code + error.message)) {
    return '所选范围还没有可提问的文档。请等待入库完成或更改范围。'
  }
  return fallback
}

export function taskError(error: Task['error'] | DocumentItem['error'], fallback: string) {
  const code = typeof error === 'object' ? error?.code : null
  if (/empty|no_text|unsupported|encrypted/i.test(code ?? '')) {
    return '文档无法提取文字。确认文件可打开，扫描件清晰且未加密后再重新上传。'
  }
  if (/timeout/i.test(code ?? '')) return '处理超时。请重试，或改用更小的文档。'
  return fallback
}

export function citationTitle(citation: Citation) {
  return citation.source_kind === 'web' ? citation.title || citation.filename : citation.filename
}

export function publicWebLink(value: string | null) {
  if (!value) return undefined
  try {
    const url = new URL(value)
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) return url
  } catch {
    return undefined
  }
}

export function safeFileUrl(value: string | null | undefined, documentId: string) {
  if (!value) return null
  try {
    const url = new URL(value, window.location.origin)
    if (
      url.origin !== window.location.origin ||
      !/^\/api\/documents\/[^/]+\/file$/.test(url.pathname) ||
      decodeURIComponent(url.pathname.split('/')[3]) !== documentId
    ) return null
    return url.pathname
  } catch {
    return null
  }
}
