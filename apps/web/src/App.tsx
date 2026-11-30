import {
  ArrowUp, CircleAlert, CircleHelp, FileText, FolderOpen, Globe, ListChecks, LoaderCircle, PanelLeft, Plus, Upload, X,
} from 'lucide-react'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { AgentTrace } from './AgentTrace'
import { ResearchProgress } from './ResearchProgress'
import { AnswerProgress, FinalAnswer } from './Answer'
import type { OpenCitation } from './Answer'
import { ApiError, answerResult, api, errorHint, isActive } from './api'
import type { Citation, Conversation, DocumentItem, KnowledgeBase, Message, Task, User } from './api'
import { Dialog } from './Dialog'
import { readPreference, savePreference, useLiveAnswer, useRemote, useSmallScreen } from './hooks'
import { LibrarySidebar, conversationTitle } from './LibrarySidebar'
import type { DocumentAction, UploadIssue, UploadProgress } from './LibrarySidebar'
import { QuestionModeControls, defaultQuestionSettings, questionOptions } from './QuestionMode'
import type { QuestionSettings } from './QuestionMode'
import { Sources } from './Sources'
import type { SourceSelection } from './Sources'
import { TaskList } from './TaskList'
import type { ActionResult, TaskAction } from './TaskList'

const loadBases = (_: string, signal: AbortSignal) => api.knowledgeBases(signal)
const NO_MESSAGES: Message[] = []
const NO_TASKS: Task[] = []
const SCOPE_LIMIT = 20
const MB = 1024 * 1024

type Notice = { message: string; error?: boolean }
type Turn = { question?: Message; reply?: Message; task?: Task; attempts: Task[]; key: string }
type Scope = { base: string; ids: string[] }
type Pick = { base: string; id: string }
type Modal = 'new-base' | 'help' | 'delete' | 'tasks' | null
type PendingQuestion = { id: string; conversation: string; content: string; created: string }
type UploadRow = UploadIssue & { base: string }

function submissionKey(conversation: string, value?: string) {
  const name = `research-workbench.submission.${conversation}`
  try {
    if (value === '') window.sessionStorage.removeItem(name)
    else if (value) window.sessionStorage.setItem(name, value)
    return window.sessionStorage.getItem(name) ?? ''
  } catch { return '' }
}

function newSubmissionKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

function buildTurns(messages: Message[], tasks: Task[], pending?: PendingQuestion): Turn[] {
  const byId = new Map(tasks.map((task) => [task.id, task]))
  const retries = new Map(tasks.flatMap((task) => task.retry_of ? [[task.retry_of, task]] : []))
  const byTask = new Map<string, Turn>()
  const turns: Turn[] = []

  function addQuestion(question: Message) {
    const turn: Turn = { question, key: question.task_id ?? question.id, attempts: [] }
    let attempt = question.task_id ? byId.get(question.task_id) : undefined
    if (attempt) turn.attempts.push(attempt)
    if (question.task_id) {
      byTask.set(question.task_id, turn)
      const seen = new Set([question.task_id])
      for (let next = retries.get(question.task_id); next && !seen.has(next.id); next = retries.get(next.id)) {
        attempt = next
        turn.attempts.push(attempt)
        byTask.set(next.id, turn)
        seen.add(next.id)
      }
    }
    turn.task = attempt
    turns.push(turn)
  }

  for (const message of messages) {
    if (message.role === 'user') addQuestion(message)
    else {
      const last = turns.at(-1)
      const turn = (message.task_id && byTask.get(message.task_id)) || (!last?.reply ? last : undefined)
      if (turn) turn.reply = message
      else {
        const task = message.task_id ? byId.get(message.task_id) : undefined
        turns.push({ key: message.id, reply: message, task, attempts: task ? [task] : [] })
      }
    }
  }

  if (pending && !messages.some((message) => message.task_id === pending.id)) {
    addQuestion({
      id: pending.id, role: 'user', content: pending.content, created_at: pending.created,
      task_id: pending.id, citations: [], status: 'completed',
    })
  }
  return turns
}

function StatusIcon({ loading = false }: { loading?: boolean }) {
  return loading ? <LoaderCircle className="spinner" size={17} /> : <CircleAlert size={17} />
}

export function App({ user, onLogout, sessionBusy, sessionError }: {
  user: User; onLogout: () => void; sessionBusy: boolean; sessionError: string
}) {
  const [baseId, setBaseId] = useState(() => readPreference(`base.${user.id}`))
  const [createdBase, setCreatedBase] = useState<KnowledgeBase>()
  const [conversationPick, setConversationPick] = useState<Pick>()
  const [scope, setScope] = useState<Scope>()
  const [question, setQuestion] = useState('')
  const [questionSettings, setQuestionSettings] = useState(defaultQuestionSettings)
  const [filterError, setFilterError] = useState('')
  const [pendingQuestion, setPendingQuestion] = useState<PendingQuestion>()
  const [taskUpdates, setTaskUpdates] = useState<Record<string, Task>>({})
  const [notice, setNotice] = useState<Notice>()
  const [composerError, setComposerError] = useState('')
  const [busy, setBusy] = useState<Set<string>>(() => new Set())
  const [uploading, setUploading] = useState<UploadProgress>()
  const [uploadIssues, setUploadIssues] = useState<UploadRow[]>([])
  const [source, setSource] = useState<SourceSelection>()
  const [libraryDrawer, setLibraryDrawer] = useState(false)
  const [modal, setModal] = useState<Modal>(null)
  const [newBaseName, setNewBaseName] = useState('')
  const [modalError, setModalError] = useState('')
  const [deleteItem, setDeleteItem] = useState<DocumentItem>()
  const fileInput = useRef<HTMLInputElement>(null)
  const textArea = useRef<HTMLTextAreaElement>(null)
  const libraryButton = useRef<HTMLButtonElement>(null)
  const citationTrigger = useRef<HTMLButtonElement>(null)
  const workspace = useRef<HTMLDivElement>(null)
  const focusAfterSend = useRef(false)
  const following = useRef(true)
  const uploadId = useRef(0)
  const busyRef = useRef(new Set<string>())
  const submissions = useRef(new Map<string, { key: string; payload: string }>())
  const [receiptResult, setReceiptResult] = useState<{ key: string; missing: boolean }>()
  const [receiptRefresh, setReceiptRefresh] = useState(0)
  const uploadLock = useRef(false)
  const smallScreen = useSmallScreen()

  const baseIndex = useRemote('all', loadBases)
  const bases = createdBase && !baseIndex.value?.some((base) => base.id === createdBase.id)
    ? [createdBase, ...(baseIndex.value ?? [])] : baseIndex.value
  const base = bases?.find((item) => item.id === baseId) ?? bases?.[0]
  const readOnly = base?.visibility === 'public_demo'
  const library = useRemote(base?.id ?? null, api.library)
  const allTasks = library.value?.tasks ?? NO_TASKS
  const savedConversation = base && readPreference(`conversation.${user.id}.${base.id}`)
  const fallbackConversation = library.value?.conversations.find((item) => item.id === savedConversation)
    ?? library.value?.conversations.reduce<Conversation | undefined>(
      (latest, item) => !latest || item.created_at > latest.created_at ? item : latest, undefined,
    )
  const conversationId = conversationPick?.base === base?.id
    ? conversationPick?.id || '' : fallbackConversation?.id ?? ''
  const history = useRemote(conversationId || null, api.conversation)
  const outstanding = conversationId && (submissions.current.get(conversationId)?.key || submissionKey(conversationId))
  const missingReceipt = receiptResult?.key === outstanding && receiptResult.missing
  const rawMessages = history.value?.messages ?? NO_MESSAGES
  const selectedIds = scope && scope.base === base?.id ? scope.ids : []
  const readyDocuments = library.value?.documents.filter((document) => document.status === 'ready') ?? []
  const invalidScope = selectedIds.some((id) => !readyDocuments.some((doc) => doc.id === id))
  const workspaceId = useRef({ base: '', conversation: '' })
  const seenTaskStates = useRef('')
  const latestBase = base?.id ?? ''
  const { refresh: refreshBaseIndex } = baseIndex
  const { refresh: refreshLibrary } = library
  const { refresh: refreshHistory } = history

  useLayoutEffect(() => {
    workspaceId.current = { base: latestBase, conversation: conversationId }
  }, [latestBase, conversationId])

  const cached = new Map(allTasks.map((task) => [task.id, task]))
  for (const task of Object.values(taskUpdates)) {
    if (task.knowledge_base_id !== base?.id) continue
    if (!cached.has(task.id) || !isActive(task.status) && isActive(cached.get(task.id)?.status)) {
      cached.set(task.id, task)
    }
  }
  const tasks = [...cached.values()]
  const conversationTasks = tasks.filter((task) => task.kind === 'answer' && task.conversation_id === conversationId)
  const joinedTasks = tasks.filter((task) => task.kind === 'answer' && (
    task.conversation_id === conversationId || rawMessages.some((message) => message.task_id === task.id)
  ))
  const activeAnswer = conversationTasks.filter((task) => isActive(task.status))
    .sort((a, b) => b.created_at.localeCompare(a.created_at))[0]
  const pending = pendingQuestion?.conversation === conversationId ? pendingQuestion : undefined
  const optimisticTask = pending && cached.get(pending.id)
  const activeAnswerId = activeAnswer?.id ?? (pending && (!optimisticTask || isActive(optimisticTask.status)) ? pending.id : undefined)
  const turns = buildTurns(rawMessages, joinedTasks, pending)
  const keepTask = (task: Task) => setTaskUpdates((updates) => ({ ...updates, [task.id]: task }))
  const live = useLiveAnswer(activeAnswerId, (task) => {
    keepTask(task)
    refreshLibrary()
    refreshHistory()
  })
  const hasActiveLibraryTask = tasks.some((task) => isActive(task.status)) ||
    Boolean(library.value?.documents.some((item) => isActive(item.status)))
  const answerBusy = Boolean(activeAnswerId || busy.has('ask'))
  const loadingConversation = Boolean(conversationId && history.loading && !pending)
  const questionLength = Array.from(question).length
  const questionLimit = questionSettings.mode === 'research' ? 4000 : 500
  const onlineQuestion = questionSettings.mode !== 'rag' && questionSettings.allowWeb
  const hasQuestionSources = readyDocuments.length > 0 || onlineQuestion
  const canAsk = Boolean(base && hasQuestionSources && !invalidScope && !answerBusy && !loadingConversation && !history.error &&
    (!outstanding || missingReceipt))
  const visibleLibraryDrawer = Boolean(smallScreen && libraryDrawer && !source)

  useEffect(() => {
    if (latestBase) savePreference(`base.${user.id}`, latestBase)
  }, [latestBase, user.id])

  useEffect(() => {
    if (!latestBase || !hasActiveLibraryTask) return
    const timer = window.setInterval(refreshLibrary, 2000)
    return () => window.clearInterval(timer)
  }, [latestBase, hasActiveLibraryTask, refreshLibrary])

  useEffect(() => {
    if (!outstanding || busy.has('ask')) return
    let closed = false
    async function recover() {
      try {
        await api.receipt(conversationId, outstanding)
        if (closed) return
        submissions.current.delete(conversationId)
        submissionKey(conversationId, '')
        setReceiptResult({ key: outstanding, missing: false })
        setQuestion('')
        setComposerError('')
        refreshLibrary()
        refreshHistory()
      } catch (error) {
        if (!closed) setReceiptResult({ key: outstanding, missing: error instanceof ApiError && error.status === 404 })
      }
    }
    void recover()
    const reconnect = () => void recover()
    window.addEventListener('online', reconnect)
    return () => { closed = true; window.removeEventListener('online', reconnect) }
  }, [outstanding, conversationId, receiptRefresh, busy, refreshHistory, refreshLibrary])

  useEffect(() => {
    if (pendingQuestion && rawMessages.some((message) => message.task_id === pendingQuestion.id)) {
      setPendingQuestion(undefined)
    }
  }, [pendingQuestion, rawMessages])

  const taskStateKey = conversationTasks.map((task) => `${task.id}:${task.status}`).sort().join('|')
  useEffect(() => {
    const key = `${conversationId}/${taskStateKey}`
    if (seenTaskStates.current !== key && seenTaskStates.current.startsWith(`${conversationId}/`)) refreshHistory()
    seenTaskStates.current = key
  }, [conversationId, taskStateKey, refreshHistory])

  useEffect(() => {
    const refresh = () => {
      refreshBaseIndex()
      refreshLibrary()
      refreshHistory()
    }
    window.addEventListener('online', refresh)
    window.addEventListener('focus', refresh)
    return () => {
      window.removeEventListener('online', refresh)
      window.removeEventListener('focus', refresh)
    }
  }, [refreshBaseIndex, refreshHistory, refreshLibrary])

  useLayoutEffect(() => { following.current = true }, [conversationId, latestBase])
  useLayoutEffect(() => {
    if (following.current && workspace.current) workspace.current.scrollTop = workspace.current.scrollHeight
  }, [rawMessages, pending, live?.draft, live?.trace, live?.task?.status, conversationId, latestBase, taskStateKey])
  useEffect(() => {
    if (!answerBusy && focusAfterSend.current) {
      focusAfterSend.current = false
      if (document.activeElement === document.body) textArea.current?.focus()
    }
  }, [answerBusy])

  useEffect(() => {
    if (!notice || notice.error) return
    const timer = window.setTimeout(() => setNotice(undefined), 6500)
    return () => window.clearTimeout(timer)
  }, [notice])

  const closeLibrary = useCallback(() => {
    setLibraryDrawer(false)
    window.requestAnimationFrame(() => libraryButton.current?.focus())
  }, [])
  const closeSources = useCallback(() => {
    setSource(undefined)
    window.requestAnimationFrame(() => {
      if (citationTrigger.current?.isConnected) citationTrigger.current.focus()
    })
  }, [])

  useEffect(() => {
    if (!source && !visibleLibraryDrawer) return
    function onKeyDown(event: KeyboardEvent) {
      if (modal) return
      if (event.key === 'Escape') {
        event.preventDefault()
        if (source) closeSources()
        else closeLibrary()
      }
      if (event.key === 'Tab' && smallScreen) {
        const drawer = document.querySelector<HTMLElement>(
          source ? '.sources-panel' : '.library-sidebar',
        )
        const controls = [...(drawer?.querySelectorAll<HTMLElement>(
          'button:not([disabled]), input:not([disabled]), select:not([disabled]), a[href], summary, iframe',
        ) ?? [])].filter((element) => element.getClientRects().length)
        const first = controls[0]
        const last = controls.at(-1)
        if (event.shiftKey && last && (document.activeElement === first || !controls.includes(document.activeElement as HTMLElement))) {
          event.preventDefault()
          last.focus()
        } else if (!event.shiftKey && first && document.activeElement === last) {
          event.preventDefault()
          first.focus()
        }
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [source, visibleLibraryDrawer, smallScreen, modal, closeSources, closeLibrary])

  function claim(id: string) {
    if (busyRef.current.has(id)) return false
    busyRef.current.add(id)
    setBusy(new Set(busyRef.current))
    return true
  }

  function release(id: string) {
    busyRef.current.delete(id)
    setBusy(new Set(busyRef.current))
  }

  function clearSelectionNotice() {
    setComposerError('')
    setFilterError('')
    setQuestionSettings((current) => ({ ...defaultQuestionSettings, mode: current.mode }))
    setNotice(undefined)
    setSource(undefined)
    setQuestion('')
    focusAfterSend.current = false
  }

  function chooseBase(id: string) {
    if (id === latestBase) return
    workspaceId.current = { base: id, conversation: '' }
    setBaseId(id)
    setConversationPick(undefined)
    setScope(undefined)
    clearSelectionNotice()
  }

  function chooseConversation(id: string, focus = true) {
    if (!base) return
    workspaceId.current = { base: base.id, conversation: id }
    setConversationPick({ base: base.id, id })
    savePreference(`conversation.${user.id}.${base.id}`, id)
    clearSelectionNotice()
    if (smallScreen) setLibraryDrawer(false)
    if (focus) window.requestAnimationFrame(() => textArea.current?.focus())
  }

  function openModal(type: Modal) {
    setNewBaseName('')
    setModalError('')
    setModal(type)
  }

  async function createBase(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const name = newBaseName.trim()
    if (!name || !claim('new-base')) return
    try {
      const created = await api.createBase(name)
      setCreatedBase(created)
      chooseBase(created.id)
      refreshBaseIndex()
      setModal(null)
      setNotice({ message: `已新建资料库「${created.name}」。可以上传文档了。` })
    } catch (error) {
      setModalError(error instanceof ApiError && error.status === 409
        ? '已有同名资料库，请换一个名称。'
        : errorHint(error, '无法新建资料库，请重试。'))
    } finally { release('new-base') }
  }

  async function createConversation() {
    if (!base || !claim('new-conversation')) return
    const id = base.id
    try {
      const created = await api.createConversation(id)
      if (workspaceId.current.base === id) {
        refreshLibrary()
        chooseConversation(created.id)
      }
    } catch (error) {
      setNotice({ message: errorHint(error, '无法新建会话，请重试。'), error: true })
    } finally { release('new-conversation') }
  }

  async function ask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = question.trim()
    if (!base || !canAsk || !text || questionLength > questionLimit) return
    const options = questionOptions(questionSettings)
    if (typeof options === 'string') {
      setFilterError(options)
      return
    }
    if (!claim('ask')) return
    const submittedBase = base.id
    let submittedConversation = conversationId
    setComposerError('')
    try {
      if (!submittedConversation) {
        const created = await api.createConversation(submittedBase)
        submittedConversation = created.id
        if (workspaceId.current.base === submittedBase && !workspaceId.current.conversation) {
          workspaceId.current.conversation = submittedConversation
          setConversationPick({ base: submittedBase, id: submittedConversation })
          savePreference(`conversation.${user.id}.${submittedBase}`, submittedConversation)
          refreshLibrary()
        }
      }
      const payload = JSON.stringify([text, [...selectedIds].sort(), options])
      const previous = submissions.current.get(submittedConversation)
      if (previous && previous.payload !== payload) {
        setComposerError('请用原问题和查找范围继续这次待确认的提交。')
        return
      }
      const key = previous?.key || submissionKey(submittedConversation) || newSubmissionKey()
      setReceiptResult(undefined)
      submissions.current.set(submittedConversation, { key, payload })
      submissionKey(submittedConversation, key)
      const requested = await api.ask(submittedConversation, text, selectedIds, options, key)
      submissions.current.delete(submittedConversation)
      submissionKey(submittedConversation, '')
      if (workspaceId.current.base === submittedBase) refreshLibrary()
      if (workspaceId.current.conversation === submittedConversation) {
        setPendingQuestion({ id: requested.task_id, conversation: requested.conversation_id, content: text, created: new Date().toISOString() })
        setQuestion('')
        following.current = true
        focusAfterSend.current = true
        refreshHistory()
      }
    } catch (error) {
      const uncertain = submissions.current.has(submittedConversation) &&
        (!(error instanceof ApiError) || error.status === 0 || error.status >= 500 || error.status === 409)
      if (!uncertain) {
        submissions.current.delete(submittedConversation)
        submissionKey(submittedConversation, '')
      }
      if (workspaceId.current.base === submittedBase && workspaceId.current.conversation === submittedConversation) {
        if (options?.allow_web && error instanceof ApiError && error.code === 'INVALID_ARGUMENT' && error.message) {
          setFilterError(error.message)
        } else {
          setComposerError(uncertain ? '发送结果待确认。工作台将查询原提交。'
            : errorHint(error, '问题未发送。你的文字已保留，请再试一次。'))
        }
      }
    } finally { release('ask') }
  }

  async function uploadFiles(files: File[], retryIssue?: number) {
    if (!base || readOnly || uploadLock.current || !files.length) return
    uploadLock.current = true
    const uploadBase = base.id
    setNotice(undefined)
    if (retryIssue !== undefined) setUploadIssues((issues) => issues.filter((issue) => issue.id !== retryIssue))
    setUploading({ total: files.length, finished: 0 })
    let uploaded = 0
    let duplicates = 0
    let finished = 0
    const reportIssue = (file: File, message: string, retryable: boolean) => {
      const entry = { id: uploadId.current++, base: uploadBase, file, message, retryable }
      setUploadIssues((issues) => [...issues, entry])
    }
    try {
      for (const file of files) {
        try {
          if (!/\.(pdf|docx|txt|md|markdown)$/i.test(file.name)) {
            reportIssue(file, '格式不支持，请选择 PDF、DOCX、TXT 或 Markdown。', false)
          } else if (file.size === 0 || file.size > 20 * MB) {
            reportIssue(file, file.size === 0 ? '文件是空的，请选择有内容的文件。' : '文件超过 20 MiB，请缩小后重新上传。', false)
          } else {
            try {
              const receipt = await api.upload(uploadBase, file)
              if (receipt.duplicate) duplicates += 1
              else uploaded += 1
              if (workspaceId.current.base === uploadBase) refreshLibrary()
            } catch (error) {
              reportIssue(file, errorHint(error, '上传未完成。请重试，或确认文件可打开后重新选择。'),
                !(error instanceof ApiError && [400, 413, 415, 422].includes(error.status)))
            }
          }
        } finally {
          finished += 1
          setUploading({ total: files.length, finished })
        }
      }
      if (workspaceId.current.base === uploadBase && uploaded + duplicates > 0) {
        const notes = [
          uploaded ? `${uploaded} 份文档已上传，请等待入库完成。` : '',
          duplicates ? `${duplicates} 份文档已在库中，已保留原记录。` : '',
        ]
        setNotice({ message: notes.filter(Boolean).join(' ') })
      }
    } finally {
      uploadLock.current = false
      setUploading(undefined)
    }
  }

  function openUpload() {
    if (uploadLock.current) return
    if (smallScreen) setLibraryDrawer(true)
    fileInput.current?.click()
  }

  async function documentAction(action: DocumentAction, item: DocumentItem, task?: Task) {
    if (action === 'delete') {
      setDeleteItem(item)
      openModal('delete')
      return
    }
    if (!claim(item.id)) return
    setNotice(undefined)
    try {
      if (action === 'cancel' && task) keepTask(await api.cancel(task.id))
      if (action === 'reindex') await api.reindex(item.id)
      if (action === 'retry') {
        if (task && ['failed', 'cancelled', 'interrupted'].includes(task.status)) keepTask(await api.retry(task.id))
        else await api.reindex(item.id)
      }
      refreshLibrary()
    } catch (error) {
      setNotice({ message: errorHint(error, '文档操作未完成。请重新加载列表后重试。'), error: true })
      refreshLibrary()
    } finally { release(item.id) }
  }

  async function deleteDocument() {
    if (!deleteItem || !claim(deleteItem.id)) return
    const item = deleteItem
    try {
      await api.deleteDocument(item.id)
      setModal(null)
      setDeleteItem(undefined)
      refreshLibrary()
      setNotice({ message: `已删除「${item.filename}」。` })
    } catch (error) {
      setModalError(errorHint(error, '删除未完成，请重试。'))
    } finally { release(item.id) }
  }

  async function answerAction(action: TaskAction, taskId: string): Promise<ActionResult> {
    if (!claim(taskId)) return { error: '这项任务仍在更新，请稍候。' }
    setNotice(undefined)
    try {
      const task = await api[action](taskId)
      keepTask(task)
      following.current = true
      refreshLibrary()
      refreshHistory()
      return { task }
    } catch (error) {
      const message = errorHint(error, '操作未完成。请等待任务状态更新后重试。')
      setNotice({ message, error: true })
      refreshLibrary()
      refreshHistory()
      return { error: message }
    } finally { release(taskId) }
  }

  function toggleDocument(id: string) {
    if (!base) return
    if (!selectedIds.includes(id) && selectedIds.length >= SCOPE_LIMIT) {
      setNotice({ message: '最多可勾选 20 份文档。取消勾选部分文档，或清除选择后查找整个资料库。', error: true })
      return
    }
    setScope({
      base: base.id, ids: selectedIds.includes(id) ? selectedIds.filter((value) => value !== id) : [...selectedIds, id],
    })
    setComposerError('')
  }

  const openCitation: OpenCitation = (citations, current, trigger) => {
    citationTrigger.current = trigger
    setLibraryDrawer(false)
    setSource({ citations, current })
  }

  const libraryValue = library.value && { ...library.value, tasks }
  const libraryError = baseIndex.error
    ? errorHint(baseIndex.error, '无法加载资料库。')
    : library.error ? errorHint(library.error, '无法加载文档或会话。') : null
  const heading = history.value ? conversationTitle(history.value) : '提问'
  const clearScope = () => { setScope(undefined); setComposerError('') }
  const modalBusy = busy.has('new-base') || Boolean(deleteItem && busy.has(deleteItem.id))
  const closeModal = () => { setModal(null); setDeleteItem(undefined) }
  const dialogOpen = visibleLibraryDrawer || Boolean(source && smallScreen)
  const showEmpty = turns.length === 0 && !loadingConversation && !history.error && !baseIndex.loading && !library.loading && !libraryError
  const showLoading = !history.error && (loadingConversation || baseIndex.loading || !turns.length && library.loading)
  const showLibraryRecovery = !turns.length && !showLoading && !history.error && libraryError
  const scopeMissing = invalidScope && Boolean(library.value)
  const onlyWeb = onlineQuestion && !readyDocuments.length && !library.loading

  function changeQuestionSettings(settings: QuestionSettings) {
    setQuestionSettings(settings)
    setFilterError('')
    setComposerError('')
  }

  return (
    <div className="workbench">
      <a href="#main-content" className="skip-link" inert={dialogOpen}>跳到提问</a>
      <header className="topbar" inert={dialogOpen}>
        <div className="brand">
          <button type="button" className="icon-button mobile-library-button" ref={libraryButton}
            aria-label="打开资料与会话" aria-expanded={visibleLibraryDrawer}
            onClick={() => setLibraryDrawer(true)}><PanelLeft size={21} /></button>
          <img src="/workbench.svg" alt="" width="36" height="36" />
          <span>文档研读台</span>
        </div>
        <div className="account-controls">
          <span className="truncate">{user.is_demo ? 'Demo 访客' : user.username}</span>
          <button type="button" className="help-button" disabled={sessionBusy} onClick={onLogout}>退出</button>
          {sessionError && <span role="alert">{sessionError}</span>}
          <button type="button" className="help-button" onClick={() => openModal('help')}>
            <CircleHelp size={18} /><span>使用帮助</span>
          </button>
        </div>
      </header>
      <div className={`workbench-body ${source ? 'source-open' : ''}`}>
        {visibleLibraryDrawer || !smallScreen ? (
          <LibrarySidebar
            bases={bases} selectedBase={latestBase} library={libraryValue} loading={baseIndex.loading || library.loading}
            error={libraryError} selectedDocuments={selectedIds} selectedConversation={conversationId}
            readOnly={readOnly} uploading={uploading}
            uploadIssues={uploadIssues.filter((issue) => issue.base === latestBase)}
            isBusy={(id) => busy.has(id)} visible={visibleLibraryDrawer} mobile={smallScreen}
            onClose={closeLibrary} onSelectBase={chooseBase} onCreateBase={() => openModal('new-base')}
            onUpload={openUpload}
            onRetryUpload={(id) => { const issue = uploadIssues.find((row) => row.id === id); if (issue) void uploadFiles([issue.file], id) }}
            onDismissUpload={(id) => setUploadIssues((issues) => issues.filter((issue) => issue.id !== id))}
            onToggleDocument={toggleDocument} onDocumentAction={(action, item, task) => void documentAction(action, item, task)}
            onCreateConversation={() => void createConversation()} onSelectConversation={chooseConversation}
            onRefresh={() => { refreshBaseIndex(); refreshLibrary() }}
          />
        ) : null}
        <input
          ref={fileInput}
          type="file"
          multiple
          accept=".pdf,.docx,.txt,.md,.markdown"
          className="file-input"
          aria-label="选择要上传的文档文件"
          tabIndex={-1}
          onChange={(event) => {
            const files = [...(event.target.files ?? [])]
            event.target.value = ''
            void uploadFiles(files)
          }}
        />
        <main className="conversation-pane" id="main-content" tabIndex={-1} inert={dialogOpen}>
          <header className="conversation-header">
            <div>
              <h1 title={heading}>{heading}</h1>
              <p><FolderOpen size={13} /> <span className="truncate">{base?.name ?? '未选择资料库'}</span></p>
            </div>
            {base && <button type="button" className="button secondary task-list-toggle" onClick={() => openModal('tasks')}>
              <ListChecks size={16} />任务列表
            </button>}
          </header>
          <div
            className="conversation-scroll"
            ref={workspace}
            onScroll={(event) => {
              const area = event.currentTarget
              following.current = area.scrollHeight - area.clientHeight - area.scrollTop < 100
            }}
          >
            {showLoading && <div className="pane-message" role="status"><StatusIcon loading /> 正在加载工作台…</div>}
            {showLibraryRecovery && <div className="pane-message pane-recovery" role="status">
              <StatusIcon /><p>{libraryError}</p>
              <button type="button" className="button secondary" onClick={() => { refreshBaseIndex(); refreshLibrary() }}>
                重新加载工作台
              </button>
            </div>}
            {Boolean(history.error) && <div className="pane-message pane-recovery" role="status">
              <StatusIcon /><p>{errorHint(history.error, '无法加载这段会话。')}</p>
              <button type="button" className="button secondary" onClick={refreshHistory}>重新加载会话</button>
            </div>}
            {showEmpty && (
              <EmptyDesk
                readOnly={readOnly} hasBase={Boolean(base)} readyCount={readyDocuments.length} documentCount={library.value?.documents.length ?? 0}
                onlineQuestion={onlineQuestion} research={questionSettings.mode === 'research'}
                onStart={!base ? () => openModal('new-base')
                  : hasQuestionSources ? () => textArea.current?.focus() : openUpload}
              />
            )}
            {turns.length > 0 && <div className="transcript">
              {turns.map(({ key, question: userMessage, reply, task, attempts }) => {
                const observed = live?.task?.id === task?.id ? live?.task ?? task : task
                const result = answerResult(observed)
                const content = reply?.content ?? result?.answer
                const references = reply?.citations ?? result?.citations ?? []
                const currentLive = activeAnswerId && observed?.id === activeAnswerId ? live : undefined
                const mode = observed?.mode ?? result?.mode
                const agentAnswer = mode === 'agent'
                const researchAnswer = mode === 'research'
                const progress = (!content || researchAnswer) && observed && observed.status !== 'succeeded' && <AnswerProgress
                  task={observed} draft={agentAnswer || researchAnswer ? undefined : currentLive?.draft}
                  stage={currentLive?.stage} disconnected={currentLive?.disconnected}
                  busy={busy.has(observed.id)}
                  onCancel={(id) => void answerAction('cancel', id)} onRetry={(id) => void answerAction('retry', id)}
                />
                const showProgressFirst = researchAnswer && isActive(observed?.status)
                return (
                  <section className="turn" key={key}>
                    {userMessage && <div className="question-message">
                      <div className="question-bubble">{userMessage.content}</div>
                    </div>}
                    {showProgressFirst && progress}
                    {observed && researchAnswer && <ResearchProgress task={observed} documents={library.value?.documents ?? []}
                      attempts={attempts} canRegenerate={!answerBusy && !outstanding} busy={busy.has(observed.id)}
                      onRegenerate={(id) => answerAction('regenerate', id)}
                      result={result} selectedEvidenceId={source?.current.evidence_id} onOpenCitation={openCitation} onCloseCitation={closeSources} />}
                    {content && !researchAnswer && <FinalAnswer content={content} citations={references} result={result} agent={agentAnswer}
                      selectedEvidenceId={source?.current.evidence_id} onOpenCitation={openCitation} />}
                    {!showProgressFirst && progress}
                    {observed && (agentAnswer || researchAnswer) && <AgentTrace task={observed} attempts={attempts} live={currentLive?.trace}
                      disconnected={currentLive?.disconnected} citations={references} onOpenCitation={openCitation} />}
                  </section>
                )
              })}
              {answerBusy && !turns.some((turn) => isActive(turn.task?.status)) && <div className="pane-message sending-message" role="status">
                <StatusIcon loading /> 正在发送问题…
              </div>}
            </div>}
          </div>
          <div className="composer-dock">
            <form className="composer" onSubmit={(event) => void ask(event)}>
              <QuestionModeControls value={questionSettings} onChange={changeQuestionSettings} disabled={answerBusy} error={filterError} />
              <div className="composer-context">
                <div className="scope-label">
                  {onlyWeb ? <Globe size={14} /> : <FileText size={14} />}
                  <span>{onlyWeb ? '仅查网页'
                    : selectedIds.length ? `已选 ${selectedIds.length} 份文档` : '当前资料库的全部文档'}</span>
                </div>
                {selectedIds.length > 0 && <button type="button" className="inline-link" onClick={clearScope}>清除选择</button>}
                {smallScreen && base && <button type="button" className="inline-link mobile-range"
                  onClick={() => setLibraryDrawer(true)}>调整范围</button>}
              </div>
              <div className="composer-box">
                <textarea
                  ref={textArea}
                  value={question}
                  aria-label="输入你的问题"
                  aria-describedby="composer-guidance"
                  placeholder={!base ? '新建资料库后可提问' : questionSettings.mode === 'research' ? '输入研究目标…'
                    : questionSettings.mode === 'agent' ? '输入要查证的问题…' : '就文档中的内容提问…'}
                  rows={2}
                  disabled={!base}
                  onChange={(event) => {
                    setQuestion(event.target.value)
                    if (composerError) setComposerError('')
                  }}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.nativeEvent.isComposing) {
                      event.preventDefault()
                      event.currentTarget.form?.requestSubmit()
                    }
                  }}
                />
                <button type="submit" className="send-button" aria-label="发送问题" title="发送问题 (Ctrl / ⌘ + Enter)"
                  disabled={!canAsk || !question.trim() || questionLength > questionLimit}>
                  {busy.has('ask') ? <LoaderCircle size={19} className="spinner" /> : <ArrowUp size={21} />}
                </button>
              </div>
              <div className="composer-foot" id="composer-guidance">
                <span>
                  {scopeMissing ? '所选文档暂不可用。请更改范围或等待入库。'
                    : base && !hasQuestionSources && !library.loading
                      ? questionSettings.mode !== 'rag' ? '没有可用文档。上传文档或开启联网后提问。' : '至少有一份文档入库完成后才能提问。'
                    : answerBusy ? '当前问题正在处理，可以在对话中取消。'
                    : smallScreen ? '点击箭头发送' : 'Ctrl / ⌘ + Enter 发送'}
                </span>
                {questionLength > 0 && <span className={questionLength > questionLimit ? 'over-limit' : ''}>
                  {questionLength} / {questionLimit}
                </span>}
              </div>
              {composerError && <p className="composer-error" role="alert"><CircleAlert size={15} /> {composerError}</p>}
              {outstanding && !busy.has('ask') && <p className="submission-receipt" role="status">
                {missingReceipt ? '还未找到此提交。请按原问题与范围重新发送，工作台会复用这次提交的编号。' : '正在确认上次提交。'}
                <button type="button" className="text-button" onClick={() => setReceiptRefresh((count) => count + 1)}>查询提交结果</button>
              </p>}
            </form>
          </div>
        </main>
        {dialogOpen && <button type="button" className="drawer-backdrop" aria-hidden="true" tabIndex={-1}
          onClick={source ? closeSources : closeLibrary} />}
        {source && <Sources selection={source} documents={library.value?.documents} modal={smallScreen}
          onSelect={(current: Citation) => setSource({ ...source, current })} onClose={closeSources} />}
      </div>
      {notice && <div className={`notice ${notice.error ? 'notice-error' : ''}`} role={notice.error ? 'alert' : 'status'}>
        {notice.error && <CircleAlert size={17} />}
        <span>{notice.message}</span>
        <button type="button" className="icon-button" aria-label="关闭提示" onClick={() => setNotice(undefined)}><X size={16} /></button>
      </div>}
      {modal === 'new-base' && <Dialog title="新建资料库" id="new-base-heading" onClose={closeModal} busy={modalBusy}>
        <form onSubmit={(event) => void createBase(event)}>
          <p>把同一主题的文档放在一起。每次提问只会使用当前资料库。</p>
          <label className="field-label">
            资料库名称
            <input autoFocus type="text" required maxLength={120} placeholder="例如：项目资料"
              value={newBaseName} onChange={(event) => setNewBaseName(event.target.value)} disabled={modalBusy} />
          </label>
          {modalError && <p className="modal-error" role="alert">{modalError}</p>}
          <div className="modal-actions">
            <button type="button" className="button secondary" onClick={closeModal} disabled={modalBusy}>取消</button>
            <button type="submit" className="button primary" disabled={!newBaseName.trim() || modalBusy}>新建</button>
          </div>
        </form>
      </Dialog>}
      {modal === 'tasks' && base && <TaskList base={base} library={libraryValue} loading={library.loading} error={libraryError}
        refresh={refreshLibrary} activeLive={live} onClose={closeModal} isBusy={(id) => busy.has(id)}
        onAction={answerAction} onOpenConversation={(id) => {
          closeModal()
          if (id !== conversationId) chooseConversation(id, false)
        }} />}
      {modal === 'delete' && deleteItem && <Dialog title="删除文档" id="delete-file-heading" onClose={closeModal} busy={modalBusy}>
        <p>确定删除「{deleteItem.filename}」？之后的提问不会使用这份文档，历史回答仍会保留。</p>
        {modalError && <p className="modal-error" role="alert">{modalError}</p>}
        <div className="modal-actions">
          <button autoFocus type="button" className="button secondary" onClick={closeModal} disabled={modalBusy}>保留文档</button>
          <button type="button" className="button danger" onClick={() => void deleteDocument()} disabled={modalBusy}>确认删除</button>
        </div>
      </Dialog>}
      {modal === 'help' && <Dialog title="使用帮助" id="help-heading" onClose={closeModal}>
        <div className="help-content">
          <p><strong>选择回答方式。</strong>文档问答适合直接查资料。Agent 查证可以多次检索并回答具体问题。深度调研会拆解研究目标，保存研究笔记，再综合成报告。</p>
          <p><strong>选定查找范围。</strong>勾选文档可缩小范围。没有勾选时使用当前库的全部可用文档。选择 Agent 查证或深度调研时，可选择「允许联网」只查网页或补充文档证据，并在「网页筛选」中限制日期和域名。</p>
          <p><strong>核对引用。</strong>点击回答中的编号可查看提取片段。PDF 可以跳页，其他文档可以下载，网页引用提供抓取时的快照。</p>
        </div>
        <div className="modal-actions">
          <button type="button" className="button primary" onClick={closeModal}>知道了</button>
        </div>
      </Dialog>}
    </div>
  )
}

function EmptyDesk({ readOnly, hasBase, readyCount, documentCount, onlineQuestion, research, onStart }: {
  readOnly: boolean
  hasBase: boolean
  readyCount: number
  documentCount: number
  onlineQuestion: boolean
  research: boolean
  onStart: () => void
}) {
  const canResearch = research && (onlineQuestion || readyCount > 0)
  const title = !hasBase ? '从一个资料库开始' : canResearch ? '你想深入调研什么？'
    : onlineQuestion ? '你想查证什么？' : readyCount ? '你想从文档里了解什么？'
    : documentCount ? '资料准备好后，就可以提问' : readOnly ? '示例库暂无文档' : '先放入你的资料'
  const description = !hasBase ? '为一个主题建个资料库，再上传要一起阅读的文档。'
    : canResearch ? '写下要厘清的问题或想比较的内容，调研时可以查看子问题、笔记和来源。'
    : onlineQuestion ? '输入一个问题。Agent 可以搜索公开网页，打开原文并附上引用。'
    : readyCount ? '在下方输入问题。回答若引用了原文，点编号就能查看出处。'
    : documentCount ? '在左侧查看入库进度，状态变为「可提问」后即可使用。'
    : readOnly ? '可以切换资料库，或创建自己的资料库上传文档。'
    : '上传 PDF、Word、TXT 或 Markdown，入库完成后就可以在这里提问。'
  return (
    <div className="empty-desk">
      <div className="empty-desk-content">
        <svg className="desk-mark" viewBox="0 0 104 90" fill="none" aria-hidden="true">
          <path d="M17 21h44l13 13v43H17z" fill="#e7eef7" stroke="#a7b9cc" strokeWidth="1.5" transform="rotate(-11 45 49)" />
          <path d="M30 9h39l14 14v55H30z" fill="#fff" stroke="#4f7299" strokeWidth="1.7" strokeLinejoin="round" />
          <path d="M69 9v14h14M41 41h27M41 49h21M41 61h12" stroke="#4f7299" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
          <path d="M40 29h27v7H40z" fill="#dce9f7" />
          <path d="M41 32.5h21" stroke="#225a9d" strokeWidth="1.7" strokeLinecap="round" />
          <circle cx="78" cy="63" r="12" fill="#e5f4ef" stroke="#16736a" strokeWidth="1.6" />
          <path d="m73.5 63 3 3 5-6" stroke="#16736a" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
        <h2>{title}</h2>
        <p>{description}</p>
        {(!hasBase || !readOnly && !readyCount && !onlineQuestion) && <button type="button" className="button primary" onClick={onStart}>
          {hasBase ? <Upload size={17} /> : <Plus size={17} />}
          {hasBase ? '上传文档' : '新建资料库'}
        </button>}
      </div>
    </div>
  )
}
