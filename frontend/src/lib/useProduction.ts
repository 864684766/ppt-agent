import { useEffect, useRef, useState } from 'react'
import { productionRequest, type ProductionTask } from '../api/client'

/** 同一工作区一次跟踪一个任务。网络中断可用同一编号重新查询。 */
export function useProduction() {
  const [task, setTask] = useState<ProductionTask | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const generation = useRef(0)
  const answering = useRef(false)
  const mounted = useRef(false)
  const active = useRef(false)
  const id = useRef<string | null>(null)
  const lastRequest = useRef<{path: string; body: unknown} | null>(null)
  const versionReady = useRef<((id: string) => void) | null>(null)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      if (id.current) void productionRequest('tasks/' + id.current, 'DELETE').catch(() => {})
    }
  }, [])
  async function watch(current: ProductionTask) {
    const token = ++generation.current
    while (mounted.current && token === generation.current) {
      setTask(current)
      if (current.status === 'awaiting_user') return
      if (current.status === 'completed' && current.artifact_id) versionReady.current?.(current.artifact_id)
      if (['completed','failed','cancelled'].includes(current.status)) {
        id.current = null
        active.current = false
        setBusy(false)
        return
      }
      await new Promise(resolve => setTimeout(resolve, 650))
      if (!mounted.current || token !== generation.current) return
      try {
        current = await productionRequest('tasks/' + current.task_id, 'GET')
      } catch (e) {
        if (token === generation.current) report(e)
        return
      }
    }
  }
  function report(e: unknown) {
    if (mounted.current) setError(e instanceof Error ? e.message : '制作请求失败。')
  }
  async function start(path: string, body: unknown, ready: (id: string) => void) {
    if (active.current) return
    lastRequest.current = {path, body}
    active.current = true
    setBusy(true); setError(''); setTask(null)
    versionReady.current = ready
    try {
      const first = await productionRequest(path, 'POST', body)
      id.current = first.task_id
      if (!mounted.current) { await productionRequest('tasks/' + first.task_id, 'DELETE'); return }
      await watch(first)
    } catch (e) {
      report(e)
      if (!id.current) { active.current = false; setBusy(false) }
    }
  }
  async function command(action: 'answer' | 'cancel' | 'retry', instruction = '') {
    if (!id.current) return
    const path = 'tasks/' + id.current
    try {
      if (action === 'retry') {
        setError('')
        await watch(await productionRequest(path, 'GET'))
      } else if (action === 'answer') {
        if (answering.current) return false
        answering.current = true
        try {
          const updated = await productionRequest(path + '/answer', 'POST', {instruction})
          if (id.current === updated.task_id) {
            setError('')
            void watch(updated)
          }
        } finally {
          answering.current = false
        }
      } else {
        const cancelled = await productionRequest(path, 'DELETE')
        await watch(cancelled)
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
