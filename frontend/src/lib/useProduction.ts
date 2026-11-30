import { useEffect, useRef, useState } from 'react'
import { productionRequest, type ProductionTask } from '../api/client'

/** 同一工作区一次跟踪一个任务。网络中断可用同一编号重新查询。 */
export function useProduction() {
  const [task, setTask] = useState<ProductionTask | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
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
    while (mounted.current) {
      setTask(current)
      if (current.status === 'completed' && current.artifact_id) versionReady.current?.(current.artifact_id)
      if (['completed','failed','cancelled'].includes(current.status)) {
        id.current = null
        active.current = false
        setBusy(false)
        return
      }
      await new Promise(resolve => setTimeout(resolve, 650))
      if (!mounted.current) return
      current = await productionRequest('tasks/' + current.task_id, 'GET')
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
        await productionRequest(path + '/answer', 'POST', {instruction})
      } else {
        const cancelled = await productionRequest(path, 'DELETE')
        if (error) await watch(cancelled)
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
