import { Sparkles } from 'lucide-react'

type Props = {
  progress: string[]
  thinking: { runId: string; chunks: string[] }[]
  running: boolean
  incomplete: boolean
  awaitingUser?: boolean
}

/** 只负责展示已接收的事件；动画不会阻塞 SSE 解析或后续状态更新。 */
export function ProcessCard({ progress, thinking, running, incomplete, awaitingUser }: Props) {
  const title = running ? '正在制作' : incomplete ? '处理未完成' : awaitingUser ? '等待补充' : '处理完成'
  return <div className="process-card">
    <div className="process-heading"><span className="process-spinner"><Sparkles size={14} /></span><strong>{title}</strong></div>
    {/* 进行中的阶段文字只在任务运行时展示，结束后显示最终状态。 */}
    {running && progress.length > 0 && <div className="process-steps">{progress.map((step, index) => {
      const active = running && index === progress.length - 1
      return <div key={index}><span className={active ? 'progress-current' : undefined} aria-label={step}>
        {Array.from(step, (character, characterIndex) => <span key={characterIndex} aria-hidden="true" className={active ? 'progress-character' : undefined} style={active ? { animationDelay: `${characterIndex * 24}ms` } : undefined}>{character}</span>)}
      </span></div>
    })}</div>}
    {thinking.length > 0 && <details className="thinking" open><summary>思考过程 <span>模型推理</span></summary>{thinking.map((group, groupIndex) => <div className="thinking-content" key={group.runId}><strong>模型调用 {groupIndex + 1}</strong><div>{group.chunks.map((chunk, index) => <span key={index} className={running ? 'thinking-chunk' : undefined}>{chunk}</span>)}</div></div>)}</details>}
  </div>
}
