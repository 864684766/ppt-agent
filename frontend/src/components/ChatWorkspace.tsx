import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowUp, FileText, Paperclip, Sparkles, Square, X } from 'lucide-react'
import { PresentationPreview } from './PresentationPreview'
import { useProduction } from "../lib/useProduction"
import { ProductionStatus } from "./ProductionStatus"
import { streamChat } from '../api/client'
import type { ChatResult, Outline, Question, Template } from '../api/contracts'
import { Button } from './ui/button'
import { OutlinePanel } from './OutlinePanel'
import { ProcessCard } from './ProcessCard'
import { buildIssues } from '../lib/buildIssues'
import { mergeOutline } from '../lib/mergeOutline'

type RequestInput = { message: string; file: File | null; templateKey: string | null; previousTaskId: string | null }
type Turn = { id: number; input: RequestInput; progress: string[]; thinking: string[]; result: ChatResult | null; error: string; running: boolean }
function QuestionCard({ question }: { question: Question }) {
  return <div className="question-card"><div className="question-title"><strong>需要你的想法</strong></div><p>{question.question}</p>{question.reason && <p>{question.reason}</p>}<p className="question-hint">可以在下方补充文字或附件，作为新一轮资料提交。原问题的选项恢复接口尚未接入。</p></div>
}

export function ChatWorkspace({ selected }: { selected: Template | null }) {
  const [text, setText] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [turns, setTurns] = useState<Turn[]>([])
  const [view, setView] = useState<'chat' | 'outline' | 'preview'>('chat')
  const [outline, setOutline] = useState<Outline | null>(null)
  const [draft, setDraft] = useState(false)
  const [notice, setNotice] = useState('')
  const [previousTaskId, setPreviousTaskId] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const controller = useRef<AbortController | null>(null)
  const fileInput = useRef<HTMLInputElement>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const nextId = useRef(0)
  useEffect(() => () => controller.current?.abort(), [])
  useEffect(() => { if (view === 'chat') scroll.current?.scrollTo({ top: scroll.current.scrollHeight }) }, [turns, view])

  const [artifact, setArtifact] = useState<{id: string; outline: Outline; template: string | null} | null>(null)
  const production = useProduction()
  const building = production.busy
  const [previewText, setPreviewText] = useState('')
  const inPreview = view === 'preview'
  const messageText = inPreview ? previewText : text
  const changeText = inPreview ? setPreviewText : setText
  const answering = inPreview && production.task?.status === 'awaiting_user'
  const template = selected?.object_key ?? null
  const issues = outline ? buildIssues(outline, template) : []
  function publish(id: string, snapshot: NonNullable<typeof artifact>) {
    const version = {...snapshot, id}
    setArtifact(version)
    setView('preview')
  }
  function build() {
    if (!outline || !template || issues.length || busy || building) return
    void production.start('tasks', {outline, template_key: template}, id => publish(id, {id, outline, template}))
  }
  async function send(event: FormEvent) {
    event.preventDefault()
    const message = messageText.trim()
    if (!message || busy) return
    if (answering) {
      await production.command('answer', message)
      return
    }
    if (building) return
    if (inPreview && artifact) {
      await production.start(artifact.id + '/feedback', {instruction: message}, id => {
        publish(id, artifact)
        setPreviewText(current => current.trim() === message ? '' : current)
      })
      return
    }
    const input = { message, file, templateKey: selected?.object_key ?? null, previousTaskId }
    setText(''); setFile(null)
    await run(input)
  }

  async function run(input: RequestInput) {
    if (controller.current) return
    const id = ++nextId.current
    const request = new AbortController()
    // 每次预览都从同一份上轮大纲合并，避免同轮重复追加，也保留用户手工编辑。
    const previousOutline = outline
    controller.current = request
    setBusy(true)
    setTurns((current) => [...current, { id, input, progress: [], thinking: [], result: null, error: '', running: true }])
    const update = (change: (turn: Turn) => Turn) => setTurns((current) => current.map((turn) => turn.id === id ? change(turn) : turn))
    try {
      await streamChat(input, request.signal, ({ event: kind, data }) => {
        if (kind === 'progress' && typeof data.message === 'string') update((turn) => ({ ...turn, progress: [...turn.progress, data.message as string] }))
        if (kind === 'thinking' && typeof data.text === 'string') update((turn) => ({ ...turn, thinking: [...turn.thinking, data.text as string] }))
        if (kind === 'outline_draft' && data.outline) { setOutline(mergeOutline(previousOutline, data.outline as Outline)); setDraft(true); setNotice('') }
        if (kind === 'error') {
          const message = typeof data.message === 'string' ? data.message : '处理失败。'
          setNotice(message)
          update((turn) => ({ ...turn, error: message, running: false }))
        }
        if (kind === 'result') {
          const result = data as unknown as ChatResult
          setPreviousTaskId(result.task_id)
          update((turn) => ({ ...turn, result, running: false }))
          setNotice(result.notice)
          if (result.outline) {
            const kind = result.analysis?.plan?.schedule_kind
            if (kind && kind !== 'none' && !result.outline_error) {
              // 编排可以反复引用同一来源。后端追加时最后一页是新计划，保留手工编辑的旧页。
              const pages = result.outline.slides
              setOutline(previousOutline && pages.length > 1
                ? { ...previousOutline, slides: [...previousOutline.slides, pages[pages.length - 1]] }
                : result.outline)
            } else setOutline(mergeOutline(previousOutline, result.outline))
            setDraft(Boolean(result.outline_error))
            if (result.status === 'completed') setView('outline')
          } else if (result.status === 'awaiting_user') setView('chat')
        }
      })
    } catch (error) {
      const message = request.signal.aborted ? '已停止本次处理。' : error instanceof Error ? error.message : '请求失败。'
      setNotice(message)
      update((turn) => ({ ...turn, running: false, error: message }))
    } finally { if (controller.current === request) { controller.current = null; setBusy(false) } }
  }

  return <main className="chat-panel"><header className="chat-header"><div className="breadcrumb"><span>工作空间</span><span>/</span><strong>新的演示文稿</strong></div><div className="header-right"><div className="view-switch" aria-label="工作区视图"><button type="button" className={view === 'chat' ? 'active' : ''} aria-pressed={view === 'chat'} onClick={() => setView('chat')}>对话</button><button disabled={!outline} type="button" className={view === 'outline' ? 'active' : ''} aria-pressed={view === 'outline'} onClick={() => setView('outline')}>大纲</button><button type="button" disabled={!artifact} aria-pressed={view === 'preview'} className={view === 'preview' ? 'active' : ''} onClick={() => setView('preview')}>预览</button></div></div></header>
    <div ref={scroll} className="chat-scroll" hidden={view !== 'chat'}><div className="chat-content">{turns.length === 0 && <div className="welcome"><div className="welcome-icon"><Sparkles size={23} /></div><span className="section-kicker">YOUR IDEAS, BEAUTIFULLY TOLD</span><h1>从一个想法，<br /><em>到一个好故事。</em></h1><p>告诉我你的主题和想法，剩下的我们一起完成。</p></div>}
      <div className="conversation">{turns.map((turn) => <div key={turn.id}><div className="message user-message"><div className="message-bubble">{turn.input.message}{turn.input.file && <div className="sent-file"><FileText size={14} />{turn.input.file.name}</div>}</div><span className="avatar user-avatar">Y</span></div><div className="assistant-message"><span className="avatar ai-avatar"><Sparkles size={15} /></span><div className="assistant-body"><div className="assistant-label">叙白 <span>你的创作搭档</span></div>
        <ProcessCard progress={turn.progress} thinking={turn.thinking} running={turn.running} incomplete={Boolean(turn.error) || (turn.result?.status === 'interrupted' && !turn.result.outline)} />
        {turn.result && <>{<p>{turn.result.notice}</p>}{!turn.result.outline && turn.result.outline_error && <p className="result-warning">大纲生成遇到问题（{turn.result.outline_error}），请重试。</p>}{turn.result.waiting_question && <QuestionCard question={turn.result.waiting_question} />}</>}{turn.error && <p className="result-warning" role="alert">{turn.error}</p>}{!turn.running && !turn.result?.outline && (turn.error || turn.result?.status === 'interrupted') && <button type="button" className="retry-button" disabled={busy} onClick={() => void run(turn.input)}>重试</button>}
      </div></div></div>)}</div></div></div>
    <ProductionStatus {...production} sharedComposer={inPreview} />
    {view === 'outline' && outline && <OutlinePanel issues={issues} outline={outline} draft={draft} busy={busy || building} onBuild={build} notice={notice} onChange={setOutline} />}
    {artifact && <div hidden={view !== 'preview'} className="preview-container"><PresentationPreview key={artifact.id} id={artifact.id} title={artifact.outline.title} stale={artifact.outline !== outline || artifact.template !== template} rebuild={build} busy={busy || building} /></div>}
    <div className="composer-wrap"><form className="composer" onSubmit={send}><textarea maxLength={inPreview ? 2000 : undefined} value={messageText} onChange={(event) => changeText(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); event.currentTarget.form?.requestSubmit() } }} placeholder={inPreview ? (answering ? "补充刚才的制作要求…" : "想怎样调整这份 PPT？例如，增加一页总结…") : "说说你的想法，或者继续补充资料…"} aria-label="输入消息" rows={2} />{!inPreview && file && <div className="file-list"><span><FileText size={13} />{file.name}<button type="button" aria-label={`移除 ${file.name}`} onClick={() => setFile(null)}><X size={13} /></button></span></div>}<div className="composer-actions"><div hidden={inPreview}><input ref={fileInput} type="file" accept=".txt,.md,.pdf,.doc,.docx,.xlsx,.pptx" hidden onChange={(event) => { setFile(event.target.files?.[0] ?? null); event.target.value = '' }} /><button type="button" className="tool-button" onClick={() => fileInput.current?.click()}><Paperclip size={16} /><span>添加附件（一个）</span></button></div>{busy ? <Button type="button" size="icon" aria-label="停止处理" onClick={() => controller.current?.abort()}><Square size={14} /></Button> : <Button type="submit" size="icon" aria-label="发送消息" disabled={!messageText.trim() || (building && !answering)}><ArrowUp size={17} /></Button>}</div></form><div className="composer-caption"><span>已选模板：{selected?.file_name ?? '未选择'}</span><span>内容由 AI 生成，请注意核实重要信息</span></div></div>
  </main>
}
