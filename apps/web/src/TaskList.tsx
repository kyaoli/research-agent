import { useState } from 'react'
import { Dialog } from './Dialog'
import { api, isActive, stageLabel, taskLabels } from './api'
import type { KnowledgeBase, Library, Task } from './api'
import { useLiveAnswer, useRemote } from './hooks'

export type TaskAction = 'cancel' | 'retry' | 'resume' | 'regenerate'
export type ActionResult = { task: Task } | { error: string }
type Live = ReturnType<typeof useLiveAnswer>
const retryable = (task: Task) => ['failed', 'cancelled', 'interrupted'].includes(task.status)
const modeNames = { rag: '文档问答', agent: 'Agent 查证', research: '深度调研' }

function formatTime(value: string) {
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? date.toLocaleString('zh-CN', { hour12: false }) : value
}

function duration(ms: number) {
  const seconds = ms / 1000
  return seconds < 60 ? `${seconds.toFixed(1)} 秒` : `${Math.floor(seconds / 60)} 分 ${Math.floor(seconds % 60)} 秒`
}

function estimateLabel(amount: number, currency: string | null) {
  // Preserve small non-zero charges and use the explicit configured currency.
  return `${amount.toLocaleString('zh-CN', { maximumSignificantDigits: 6 })} ${currency ?? ''}`.trim()
}

export function TaskMetrics({ task }: { task: Task }) {
  const active = isActive(task.status)
  const usage = useRemote(!active ? task.id : null, api.usage, task.status)
  if (active) return null
  const totals = usage.value
  const estimate = totals?.estimate
  return <><dl className="task-metrics">
    <div><dt>总耗时（含排队）</dt><dd>{typeof totals?.elapsed_ms === 'number' ? duration(totals.elapsed_ms) : '未知'}</dd></div>
    <div><dt>模型估算费用</dt><dd>{estimate?.amount != null
      ? estimateLabel(estimate.amount, estimate.currency)
      : usage.loading ? '读取中…' : '未知'}</dd></div>
    {totals && <div><dt>模型调用</dt><dd>{totals.calls.length} 次</dd></div>}
    {totals?.basis && <div><dt>估算口径</dt><dd>{totals.basis}</dd></div>}
    {estimate?.reason && <div><dt>费用说明</dt><dd>{estimate.reason}</dd></div>}
    {Boolean(usage.error) && <div><dt>用量</dt><dd>
      记录暂不可用 <button type="button" className="text-button" onClick={usage.refresh}>重新加载用量</button>
    </dd></div>}
  </dl>
    {totals && totals.calls.length > 0 && <details className="task-call-details">
      <summary>模型调用用量与估算</summary>
      <ul>{totals.calls.map((call) => <li key={call.seq}>
        <strong>{call.model || '未知模型'}</strong>
        {typeof call.elapsed_ms === 'number' && <span>{' / ' + duration(call.elapsed_ms)}</span>}
        <span>{' / ' + (call.estimate.amount != null ? estimateLabel(call.estimate.amount, call.estimate.currency) : '费用未知')}</span>
        <p>Token 输入 {call.usage?.input_tokens ?? '未知'}，输出 {call.usage?.output_tokens ?? '未知'}</p>
        {call.estimate.reason && <p>{call.estimate.reason}</p>}
      </li>)}</ul>
    </details>}
  </>
}

export function TaskList({ base, library, loading, error, refresh, activeLive, onClose, onOpenConversation, isBusy, onAction }: {
  base: KnowledgeBase
  library?: Library
  loading: boolean
  error: string | null
  refresh: () => void
  activeLive: Live
  onClose: () => void
  onOpenConversation: (id: string) => void
  isBusy: (id: string) => boolean
  onAction: (action: TaskAction, id: string) => Promise<ActionResult>
}) {
  const [selected, setSelected] = useState<string>()
  const tasks = [...(library?.tasks ?? [])].sort((a, b) => b.created_at.localeCompare(a.created_at))
  const byId = new Map(tasks.map((task) => [task.id, task]))
  const next = new Set(tasks.flatMap((task) => task.retry_of ?? []))
  const current = byId.get(selected ?? '') ?? tasks[0]
  const localLive = useLiveAnswer(current && isActive(current.status) && current.id !== activeLive?.id ? current.id : undefined, refresh)
  const live = activeLive?.id === current?.id ? activeLive : localLive
  const observed = live?.task ?? current
  const currentStage = stageLabel(live?.stage ?? observed?.stage, observed?.kind)
  const callsStarted = live?.trace.filter((event) => event.type === 'model.started').length ?? 0
  const checkpoint = useRemote(observed?.mode === 'research' && retryable(observed) && !next.has(observed.id)
    ? observed.id : null, api.checkpoint, observed?.status)
  const [actionError, setActionError] = useState<{ id: string; message: string }>()
  const docs = new Map(library?.documents.map((item) => [item.id, item.filename]))
  const conversations = new Map(library?.conversations.map((item) => [item.id, item.title]))
  const taskTitle = (task: Task) => task.kind === 'ingest' ? docs.get(task.document_id ?? '') ?? '文档入库'
    : conversations.get(task.conversation_id ?? '') ?? '会话任务'
  const taskKind = (task: Task) => task.kind === 'ingest' ? '文档入库' : modeNames[task.mode ?? 'rag']
  const attemptNumber = (task: Task) => {
    const visited = new Set([task.id])
    let parent = task.retry_of
    while (parent && !visited.has(parent)) {
      visited.add(parent)
      parent = byId.get(parent)?.retry_of
    }
    return visited.size
  }
  async function act(action: TaskAction, id: string) {
    setActionError(undefined)
    const response = await onAction(action, id)
    if ('error' in response) setActionError({ id, message: response.error })
    else setSelected(response.task.id)
  }
  return <Dialog title={`${base.name}的任务`} id="task-list-heading" className="task-dialog" onClose={onClose}>
    <div className="task-list-tools">
      <span>{loading && !tasks.length ? '正在加载…' : `${tasks.length} 项任务`}</span>
      <button type="button" className="text-button" onClick={refresh}>刷新任务列表</button>
    </div>
    {error && <p className="modal-error" role="status">{error}</p>}
    {!tasks.length && !loading && !error && <p>这份资料库还没有任务。</p>}
    {observed && <div className="task-list-grid">
      <ul className="task-list" aria-label="资料库任务">
        {tasks.map((task) => <li key={task.id}>
          <button type="button" className="task-row" aria-pressed={task.id === observed.id} onClick={() => setSelected(task.id)}>
            <strong className="truncate">{taskTitle(task)}</strong>
            <span>{taskKind(task)} / 第 {attemptNumber(task)} 次</span>
            <span className={`task-state ${task.status}`}>{taskLabels[task.status]}</span>
            <time dateTime={task.created_at}>{formatTime(task.created_at)}</time>
          </button>
        </li>)}
      </ul>
      <section className="task-inspector" aria-label="任务详情">
        <h3>{taskTitle(observed)}</h3>
        <p>{taskKind(observed)} / 第 {attemptNumber(observed)} 次{observed.resume_of ? '（从检查点续跑）' : ''}</p>
        <p className="task-status-line" role="status">
          <strong>{taskLabels[observed.status]}</strong>
          {isActive(observed.status) && (
            <>{currentStage && <span>{currentStage}</span>}
              {callsStarted > 0 && <span>已开始 {callsStarted} 次模型调用</span>}
              {live?.disconnected && <span>正在恢复实时更新</span>}</>
          )}
        </p>
        {observed.error && <p>{typeof observed.error === 'string' ? observed.error : observed.error.message}</p>}
        <TaskMetrics task={observed} />
        {checkpoint.value?.eligible && checkpoint.value.checkpoint && <p className="task-checkpoint">
          可从 {formatTime(checkpoint.value.checkpoint.created_at)} 保存的检查点续跑。
          已有 {checkpoint.value.checkpoint.evidence_count} 条证据、{checkpoint.value.checkpoint.note_count} 条笔记。
        </p>}
        {checkpoint.value?.eligible === false && checkpoint.value.reason && <p>{checkpoint.value.reason}</p>}
        {actionError?.id === observed.id && <p className="modal-error" role="alert">{actionError.message}</p>}
        <div className="task-actions">
          {observed.conversation_id && <button type="button" className="button secondary"
            onClick={() => onOpenConversation(observed.conversation_id!)}>打开会话</button>}
          {isActive(observed.status) && <button type="button" className="button secondary"
            disabled={isBusy(observed.id) || observed.stage === 'cancel_requested'}
            onClick={() => void act('cancel', observed.id)}>取消任务</button>}
          {retryable(observed) && !next.has(observed.id) && <button type="button" className="button secondary"
            disabled={isBusy(observed.id)} onClick={() => void act('retry', observed.id)}>重新尝试</button>}
          {checkpoint.value?.eligible && <button type="button" className="button primary"
            disabled={isBusy(observed.id)} onClick={() => void act('resume', observed.id)}>从检查点续跑</button>}
        </div>
      </section>
    </div>}
  </Dialog>
}
