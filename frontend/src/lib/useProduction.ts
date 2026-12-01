import { useEffect, useRef, useState } from 'react'
import { feedbackBody, productionEventSource, productionRequest, type ProductionTask } from '../api/client'

/** 同一工作区一次跟踪一个任务。网络中断可用同一编号重新查询。 */
export function useProduction() {
  const [task, setTask] = useState<ProductionTask | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const stream = useRef<EventSource | null>(null)
  const answering = useRef(false)
  const mounted = useRef(false)
  const active = useRef(false)
  const id = useRef<string | null>(null)
  const lastRequest = useRef<{path: string; body: unknown} | null>(null)
  const versionReady = useRef<((id: string, task: ProductionTask) => void) | null>(null)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      stream.current?.close()
      if (id.current) void productionRequest('tasks/' + id.current, 'DELETE').catch(() => {})
    }
  }, [])
  function display(current: ProductionTask) {
    setTask(current)
    if (current.status === 'running') return
    stream.current?.close()
    stream.current = null
    if (current.status === 'awaiting_user') return
    id.current = null
    active.current = false
    setBusy(false)
    if (current.status === 'completed' && current.artifact_id) versionReady.current?.(current.artifact_id, current)
  }

  function subscribe(taskId: string) {
    stream.current?.close()
    const source = productionEventSource(taskId)
    stream.current = source
    source.addEventListener('task', event => {
      if (!mounted.current || stream.current !== source) return
      const current: ProductionTask = JSON.parse(event.data)
      if (current.task_id !== taskId) return
      setError('')
      display(current)
    })
    source.onerror = () => {
      if (!mounted.current || stream.current !== source) return
      setError(source.readyState === EventSource.CONNECTING ? '制作进度连接中断，正在重连。' : '无法订阅制作进度，请重新连接。')
    }
  }

  function watch(current: ProductionTask) {
    if (!mounted.current || id.current !== current.task_id) return
    display(current)
    if (current.status === 'running') subscribe(current.task_id)
  }
  function report(e: unknown) {
    if (mounted.current) setError(e instanceof Error ? e.message : '制作请求失败。')
  }
  async function start(path: string, body: unknown, ready: (id: string, task: ProductionTask) => void, accepted?: () => void) {
    if (active.current) return
    lastRequest.current = {path, body}
    active.current = true
    setBusy(true); setError(''); setTask(null)
    versionReady.current = ready
    try {
      const first = await productionRequest(path, 'POST', body)
      id.current = first.task_id
      if (!mounted.current) { await productionRequest('tasks/' + first.task_id, 'DELETE'); return }
      accepted?.()
      watch(first)
    } catch (e) {
      report(e)
      if (!id.current) { active.current = false; setBusy(false) }
    }
  }
  async function command(action: 'answer' | 'cancel' | 'retry', instruction = '', file: File | null = null) {
    if (!id.current) return
    const path = 'tasks/' + id.current
    try {
      if (action === 'retry') {
        setError('')
        subscribe(id.current)
      } else if (action === 'answer') {
        if (answering.current) return false
        answering.current = true
        try {
          const updated = await productionRequest(path + '/answer', 'POST', feedbackBody(instruction, file))
          if (id.current === updated.task_id) {
            setError('')
            watch(updated)
          }
        } finally {
          answering.current = false
        }
      } else {
        const cancelled = await productionRequest(path, 'DELETE')
        watch(cancelled)
      }
      return true
    } catch (e) { report(e); return false }
  }
  function restart() {
    const previous = lastRequest.current
    if (previous && versionReady.current) void start(previous.path, previous.body, versionReady.current)
  }
  return {task, busy, error, start, command, restart}
}
