import { CircleAlert, CirclePause, Layers3, MessageCircle, RotateCcw } from 'lucide-react'
import type { ProductionTask } from '../api/client'

export function ProductionStatus({ task, busy, error, command, restart }: {
  task: ProductionTask | null; busy: boolean; error: string; restart: () => void
  command: (action: 'answer' | 'cancel' | 'retry', answer?: string) => Promise<boolean | undefined>
}) {
  const failed = Boolean(error) || task?.status === 'failed'
  const stopped = task?.status === 'cancelled'
  const waiting = task?.status === 'awaiting_user'
  if (!busy && !failed && !stopped) return null
  const Icon = failed ? CircleAlert : stopped ? CirclePause : waiting ? MessageCircle : Layers3
  const title = failed ? (busy ? '制作进度连接遇到问题' : '制作失败') : stopped ? '制作已取消' : waiting ? '需要你的确认' : '正在制作 PPT'
  return <section className="production-status" data-state={failed ? 'failed' : waiting ? 'waiting' : 'running'}>
    <span className="production-icon"><Icon size={18} aria-hidden="true" /></span>
    <div className="production-copy" role="status"><strong>{title}</strong>
      {!stopped && <p>{error || task?.message || '正在提交制作任务…'}</p>}
    </div>
    <div className="production-actions">
      {error && busy && <button type="button" onClick={() => void command('retry')}>重新连接</button>}
      {!busy && (failed || stopped) && <button type="button" onClick={restart}><RotateCcw size={14} />重新制作</button>}
      {busy && <button type="button" onClick={() => void command('cancel')}>取消制作</button>}
    </div>
  </section>
}
