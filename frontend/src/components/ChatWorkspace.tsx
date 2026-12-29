import { useEffect, useRef, useState, type FormEvent } from 'react'
import { FileText, Sparkles } from 'lucide-react'
import { streamChat } from '../api/client'
import { clearAccessPermissions, readAccessPermissions, rememberAccessPermission, saveAccessPermissions } from '../lib/accessPermissions'
import type { ChatResult, Outline, Question, Template } from '../api/contracts'
import { ChatComposer } from './ChatComposer'
import { OutlinePanel } from './OutlinePanel'
import { ProcessCard } from './ProcessCard'
import { AccessPermissionSettings } from './AccessPermissionSettings'
import { FullAccessDialog } from './FullAccessDialog'
import { mergeOutline } from '../lib/mergeOutline'

type RequestInput = { message: string; file: File | null; previousTaskId: string | null; permissionId?: string }
// permissionError 仅用于对应授权卡片的存储失败提示，不触发整轮重试。
type Turn = { permissionError?: string; id: number; input: RequestInput; progress: string[]; thinking: { runId: string; chunks: string[] }[]; result: ChatResult | null; error: string; running: boolean }
/** question 来自后端的 waiting_question。卡片展示追问，用户通过底部输入框提交文字或附件。 */
function QuestionCard({ question, disabled, onChoose }: {
  question: Question
  disabled: boolean
  onChoose: (answer: string) => void
}) {
  // 后端把授权问题标成仅选项，普通澄清即使使用相同文字也不会提交权限。
  const permission = Boolean(question.permission_scope)
  return <div className="question-card"><div className="question-title"><strong>{permission ? '访问权限确认' : '需要你的想法'}</strong></div><p>{question.question}</p>
    {(permission || question.allow_free_text) && <div className="question-options">{question.options.map(option =>
      <button key={option} type="button" disabled={disabled} onClick={() => onChoose(option)}>{option}</button>
    )}</div>}
    <p className="question-hint">{disabled ? '这张卡片当前不可提交，请查看最新一轮消息。' : permission ? question.reason : '可以在下方输入回答或补充附件。'}</p></div>
}

export function ChatWorkspace({ selected }: { selected: Template | null }) {
  const [text, setText] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [turns, setTurns] = useState<Turn[]>([])
  const [view, setView] = useState<'chat' | 'outline'>('chat')
  const [outline, setOutline] = useState<Outline | null>(null)
  // 记录本轮实际变化的页码，避免把历史页面标为新增。
  const [changes, setChanges] = useState({ indices: [] as number[], label: '' })
  const deletedPoints = useRef(new Set<string>())
  function editOutline(next: Outline) {
    const kept = new Set(next.slides.flatMap(slide => slide.bullets.flatMap(b => b.point_ids)))
    for (const slide of outline?.slides ?? []) {
      for (const bullet of slide.bullets) {
        for (const id of bullet.point_ids) if (!kept.has(id)) deletedPoints.current.add(id)
      }
    }
    if (next.slides.length !== outline?.slides.length) setChanges({ indices: [], label: "" })
    setOutline(next)
  }
  const [draft, setDraft] = useState(false)
  const [notice, setNotice] = useState('')
  const [previousTaskId, setPreviousTaskId] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [permissions, setPermissions] = useState(readAccessPermissions)
  const [permissionNotice, setPermissionNotice] = useState('')
  // 仅用户点击弹窗确认后才持久化授权；存储失败时留在弹窗内显示错误。
  const [confirmFullAccess, setConfirmFullAccess] = useState(false)
  const [permissionSaveError, setPermissionSaveError] = useState('')
  const controller = useRef<AbortController | null>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const nextId = useRef(0)
  useEffect(() => () => controller.current?.abort(), [])
  useEffect(() => { if (view === 'chat') scroll.current?.scrollTo({ top: scroll.current.scrollHeight }) }, [turns, view])

  async function send(event: FormEvent) {
    event.preventDefault()
    const message = text.trim()
    if (!message || busy) return
    // 上一轮的任务编号随文字和附件一起提交，后端据此找回刚才的追问。
    const input = { message, file, previousTaskId }
    setText(current => current.trim() === message ? '' : current); setFile(current => current === file ? null : current)
    await run(input)
  }

  async function run(input: RequestInput) {
    if (controller.current) return
    const id = ++nextId.current
    const request = new AbortController()
    // 每次预览都从同一份上轮大纲合并，避免同轮重复追加，也保留用户手工编辑。
    const previousOutline = outline
    const previousDraft = draft
    controller.current = request
    setBusy(true)
    setTurns((current) => [...current, { id, input, progress: [], thinking: [], result: null, error: '', running: true }])
    const update = (change: (turn: Turn) => Turn) => setTurns((current) => current.map((turn) => turn.id === id ? change(turn) : turn))
    try {
      await streamChat(input, request.signal, ({ event: kind, data }) => {
        if (kind === 'progress' && typeof data.message === 'string') update((turn) => ({ ...turn, progress: [...turn.progress, data.message as string] }))
        if (kind === 'thinking' && typeof data.text === 'string') update((turn) => {
          const runId = typeof data.run_id === 'string' ? data.run_id : 'legacy'
          const index = turn.thinking.findIndex((group) => group.runId === runId)
          const thinking = [...turn.thinking]
          if (index < 0) thinking.push({ runId, chunks: [data.text as string] })
          else thinking[index] = { ...thinking[index], chunks: [...thinking[index].chunks, data.text as string] }
          return { ...turn, thinking }
        })
        // 续轮预览缺少操作目标，等正式结果到达后再合并一次。
        if (!previousOutline && kind === 'outline_draft' && data.outline) {
          setOutline(data.outline as Outline)
          setDraft(true)
          setNotice('')
        }
        if (!previousOutline && kind === 'outline_progress' && data.outline) {
          setOutline(data.outline as Outline)
          setDraft(true)
          setView('outline')
        }
        if (kind === 'error') {
          const message = typeof data.message === 'string' ? data.message : '处理失败。'
          // 失败时撤掉临时预览，恢复请求前的已完成大纲。
          setOutline(previousOutline)
          setDraft(previousDraft)
          setNotice(message)
          update((turn) => ({ ...turn, error: message, running: false }))
        }
        if (kind === 'result') {
          const result = data as unknown as ChatResult
          setPreviousTaskId(result.task_id)
          update((turn) => ({ ...turn, result, running: false }))
          setNotice(result.notice)
          if (result.outline) {
            // 中断时的草稿可能不完整，不能用它覆盖用户已有的页面。
            if (previousOutline && result.status !== 'completed') {
              // 草稿未通过检查，不覆盖原页。切回聊天区展示失败原因及重试入口。
              setOutline(previousOutline)
              setDraft(previousDraft)
              setChanges({ indices: [], label: '' })
              setView('chat')
              return
            }
            const plan = result.analysis?.plan ?? null
            const merged = mergeOutline(previousOutline, result.outline, plan, deletedPoints.current)
            setOutline(merged.outline)
            setChanges({ indices: merged.changed, label: plan?.outline_action.startsWith('append') ? '本轮新增' : '本轮修改' })
            // 大纲视图也展示资料缺口和冲突，避免用户只看到页面而错过限定条件。
            const issueMessages = result.report?.issues.map(issue => issue.message) ?? []
            const outlineNotice = [merged.notice || result.notice, ...issueMessages].filter(Boolean).join(' ')
            setNotice(outlineNotice)
            if (merged.notice) {
              update(turn => ({ ...turn, result: { ...result, notice: merged.notice } }))
            }
            setDraft(Boolean(result.outline_error))
            if (result.status === 'completed') setView('outline')
          } else {
            // 普通答复和澄清均在对话中展示，已有大纲仍可打开。
            setOutline(previousOutline)
            setDraft(previousDraft)
            setView('chat')
          }
        }
      })
    } catch (error) {
      const message = request.signal.aborted ? '已停止本次处理。' : error instanceof Error ? error.message : '请求失败。'
      setOutline(previousOutline)
      setDraft(previousDraft)
      setNotice(message)
      update((turn) => ({ ...turn, running: false, error: message }))
    } finally { if (controller.current === request) { controller.current = null; setBusy(false) } }
  }

  /** 接收菜单选择；开启先展示确认，关闭则直接保存，忙碌期间不修改。 */
  function changeFullAccess(enabled: boolean) {
    if (busy) return
    if (enabled) {
      setPermissionSaveError('')
      setConfirmFullAccess(true)
      return
    }
    saveFullAccess(false)
  }

  /** 保存已确认的模式；成功后关闭弹窗，失败保留原权限并展示存储错误。 */
  function saveFullAccess(enabled: boolean) {
    if (busy) return
    const next = { ...readAccessPermissions(), fullAccess: enabled }
    if (!saveAccessPermissions(next)) {
      const message = '浏览器无法保存权限设置，请检查本地存储后重试。'
      setPermissionNotice(message)
      setPermissionSaveError(message)
      return
    }
    setPermissions(next)
    setConfirmFullAccess(false)
    setPermissionSaveError('')
    setPermissionNotice(enabled ? '完全访问已开启，联网和外部文件操作将自动授权。' : '完全访问已关闭，已单独允许的操作仍会自动授权。')
  }

  function resetPermissions() {
    if (!clearAccessPermissions()) { setPermissionNotice('浏览器无法清除权限设置。'); return }
    setPermissions(readAccessPermissions())
    setPermissionNotice('已清除全部访问授权，后续操作将重新询问。')
  }

  return <main className="chat-panel"><header className="chat-header"><div className="breadcrumb"><span>工作空间</span><span>/</span><strong>新的演示文稿</strong></div><div className="header-right"><div className="view-switch" aria-label="工作区视图"><button type="button" className={view === 'chat' ? 'active' : ''} aria-pressed={view === 'chat'} onClick={() => setView('chat')}>对话</button><button disabled={!outline} type="button" className={view === 'outline' ? 'active' : ''} aria-pressed={view === 'outline'} onClick={() => setView('outline')}>大纲</button></div></div></header>
    <div ref={scroll} className="chat-scroll" hidden={view !== 'chat'}><div className="chat-content">{turns.length === 0 && <div className="welcome"><div className="welcome-icon"><Sparkles size={23} /></div><span className="section-kicker">YOUR IDEAS, BEAUTIFULLY TOLD</span><h1>从一个想法，<br /><em>到一个好故事。</em></h1><p>告诉我你的主题和想法，剩下的我们一起完成。</p></div>}
      <div className="conversation">{turns.map((turn) => <div key={turn.id}><div className="message user-message"><div className="message-bubble">{turn.input.message}{turn.input.file && <div className="sent-file"><FileText size={14} />{turn.input.file.name}</div>}</div><span className="avatar user-avatar">Y</span></div><div className="assistant-message"><span className="avatar ai-avatar"><Sparkles size={15} /></span><div className="assistant-body"><div className="assistant-label">叙白 <span>你的创作搭档</span></div>
        <ProcessCard progress={turn.progress} thinking={turn.thinking} running={turn.running} awaitingUser={turn.result?.status === 'awaiting_user'} incomplete={Boolean(turn.error) || turn.result?.status === 'interrupted'} />
        {turn.result && <>{<p>{turn.result.notice}</p>}{turn.result.outline_error && <p className="result-warning">大纲生成遇到问题（{turn.result.outline_error}），请重试。</p>}{turn.result.report?.issues.length ? <div className="result-warning"><p>资料存在需要注意的问题</p><ul>{turn.result.report.issues.map((issue, index) => <li key={index}>{issue.message}</li>)}</ul></div> : null}{turn.result.waiting_question && <QuestionCard question={turn.result.waiting_question}
          disabled={busy || previousTaskId !== turn.result.task_id || turns.at(-1)?.id !== turn.id}
          onChoose={option => {
            // 同一任务可能连续询问几项权限，必须核对当前任务和当前问题。
            const questionTaskId = turn.result?.task_id
            if (!questionTaskId || questionTaskId !== previousTaskId || busy) return
            const question = turn.result?.waiting_question
            if (question?.permission_scope) {
              // 先验证当前卡片再保存。失败时留在卡片旁提示，允许改选一次。
              if (option === '始终允许' && !rememberAccessPermission(question.permission_scope)) {
                setTurns(current => current.map(item => item.id === turn.id
                  ? { ...item, permissionError: '无法记住此授权，请检查浏览器存储或选择允许一次。' } : item))
                return
              }
              setPermissionNotice('')
              setPermissions(readAccessPermissions())
              // 授权恢复的是原任务，保留草稿附件供下一次普通消息使用。
              void run({ message: option === '始终允许' ? '允许一次' : option, file: null, previousTaskId: questionTaskId, permissionId: question.question_id })
              return
            }
            setFile(null)
            void run({ message: option, file, previousTaskId: questionTaskId })
          }} />}{turn.permissionError && turns.at(-1)?.id === turn.id &&
            <p className="result-warning" role="alert">{turn.permissionError}</p>}</>}{turn.error && <p className="result-warning" role="alert">{turn.error}</p>}{!turn.running && !turn.input.permissionId && (turn.error || turn.result?.status === 'interrupted') && <button type="button" className="retry-button" disabled={busy} onClick={() => void run(turn.input)}>重试</button>}
      </div></div></div>)}</div></div></div>
    {view === 'outline' && outline && <OutlinePanel changes={changes} outline={outline} draft={draft} busy={busy} notice={notice} onChange={editOutline} />}
    <ChatComposer text={text} file={file} onText={setText} onFile={setFile} onSubmit={send}
      permissionControl={<AccessPermissionSettings fullAccess={permissions.fullAccess} scopeCount={permissions.scopes.length}
        busy={busy} notice={permissionNotice} onFullAccessChange={changeFullAccess} onReset={resetPermissions} />}
      placeholder="说说你的想法，或者继续补充资料…" busy={busy}
      onStop={() => controller.current?.abort()} templateName={selected?.file_name} />
    {confirmFullAccess && <FullAccessDialog busy={busy} error={permissionSaveError}
      onCancel={() => setConfirmFullAccess(false)} onConfirm={() => saveFullAccess(true)} />}
  </main>
}
