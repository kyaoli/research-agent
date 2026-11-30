import { useCallback, useEffect, useRef, useState } from 'react'
import { api, isActive } from './api'
import type { RunEvent, Task } from './api'

type Remote<T> = { key: string; value?: T; error?: unknown }
type Loader<T> = (key: string, signal: AbortSignal) => Promise<T>

export function useRemote<T>(key: string | null, load: Loader<T>, version?: string) {
  const [remote, setRemote] = useState<Remote<T>>()
  const [refreshCount, setRefreshCount] = useState(0)
  const refresh = useCallback(() => setRefreshCount((count) => count + 1), [])

  useEffect(() => {
    if (!key) return
    const controller = new AbortController()
    load(key, controller.signal).then(
      (value) => { if (!controller.signal.aborted) setRemote({ key, value }) },
      (error: unknown) => {
        if (!controller.signal.aborted) {
          setRemote((previous) => ({ key, error, value: previous?.key === key ? previous.value : undefined }))
        }
      },
    )
    return () => controller.abort()
  }, [key, load, refreshCount, version])

  const matching = remote?.key === key ? remote : undefined
  return { value: matching?.value, error: matching?.error, loading: Boolean(key && !matching), refresh }
}

export function useSmallScreen() {
  const query = '(max-width: 760px)'
  const [small, setSmall] = useState(() => window.matchMedia(query).matches)
  useEffect(() => {
    const media = window.matchMedia(query)
    const update = () => setSmall(media.matches)
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])
  return small
}

type LiveTask = { id: string; draft: string; trace: RunEvent[]; stage?: string; disconnected?: boolean; task?: Task }
type Terminal = (task: Task) => void

export function useLiveAnswer(id: string | undefined, onTerminal: Terminal) {
  const [live, setLive] = useState<LiveTask>()
  const latestHandler = useRef(onTerminal)
  useEffect(() => { latestHandler.current = onTerminal }, [onTerminal])

  useEffect(() => {
    if (!id) return
    const taskId = id
    // Reopening a pending conversation replays the stream from the beginning.
    setLive({ id: taskId, draft: '', trace: [] })
    const controller = new AbortController()
    let lastSeq = 0
    let stream: EventSource | undefined
    let timer: number | undefined
    let polling = false
    let verifyAgain = false
    let finished = false

    function update(value: Partial<Omit<LiveTask, 'id' | 'draft' | 'trace'>>, delta?: string, event?: RunEvent) {
      if (controller.signal.aborted) return
      setLive((previous) => {
        const current: LiveTask = previous && previous.id === id ? previous : { id: taskId, draft: '', trace: [] }
        return {
          ...current, ...value, draft: current.draft + (delta ?? ''),
          trace: event ? [...current.trace, event] : current.trace,
        }
      })
    }
    async function verify() {
      if (finished || controller.signal.aborted) return
      if (polling) {
        verifyAgain = true
        return
      }
      polling = true
      try {
        const task = await api.task(taskId, controller.signal)
        if (controller.signal.aborted) return
        update({ task, stage: task.stage })
        if (!isActive(task.status)) {
          finished = true
          stream?.close()
          window.clearInterval(timer)
          latestHandler.current(task)
        }
      } catch {
        update({ disconnected: true })
      } finally {
        polling = false
        if (verifyAgain) {
          verifyAgain = false
          void verify()
        }
      }
    }

    if ('EventSource' in window) {
      stream = new EventSource(api.eventsUrl(id))
      stream.onopen = () => update({ disconnected: false })
      stream.onerror = () => {
        update({ disconnected: true })
        void verify()
      }
      stream.onmessage = (message: MessageEvent<string>) => {
        let event: RunEvent
        try { event = JSON.parse(message.data) as RunEvent } catch { return }
        if (!event || event.task_id !== id || !Number.isInteger(event.seq) || event.seq <= lastSeq) return
        lastSeq = event.seq
        if (event.type === 'text.delta' && typeof event.data?.delta === 'string') {
          update({ stage: 'generating', disconnected: false }, event.data.delta)
        } else if (event.type === 'progress' && typeof event.data?.stage === 'string') {
          update({ stage: event.data.stage, disconnected: false })
        } else if (['checkpoint.restored', 'model.started', 'model.completed', 'tool.started', 'tool.completed'].includes(event.type)) {
          update({ disconnected: false }, undefined, event)
        } else if (['completed', 'failed', 'cancelled', 'interrupted'].includes(event.type)) {
          void verify()
        }
      }
    } else {
      update({ disconnected: true })
    }

    // Events improve feedback; persisted task state remains authoritative even if the stream stalls.
    timer = window.setInterval(() => void verify(), 2500)
    void verify()
    return () => {
      controller.abort()
      stream?.close()
      window.clearInterval(timer)
    }
  }, [id])

  return live?.id === id ? live : undefined
}

export function readPreference(key: string) {
  try { return window.localStorage.getItem(`research-workbench.${key}`) ?? '' } catch { return '' }
}

export function savePreference(key: string, value: string) {
  try { window.localStorage.setItem(`research-workbench.${key}`, value) } catch { /* optional preference */ }
}
