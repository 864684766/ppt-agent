import { useRef, type FormEvent, type ReactNode } from 'react'
import { ArrowUp, FileText, Paperclip, Square, X } from 'lucide-react'
import { Button } from './ui/button'

type Props = {
  text: string; file: File | null; placeholder: string
  busy: boolean; templateName?: string
  onText: (value: string) => void; onFile: (value: File | null) => void
  onSubmit: (event: FormEvent) => void; onStop: () => void
  permissionControl: ReactNode // 工作区提供的权限入口，放在附件左侧；输入框不管理授权。
}

export function ChatComposer({text, file, placeholder, busy, templateName,
  onText, onFile, onSubmit, onStop, permissionControl}: Props) {
  const fileInput = useRef<HTMLInputElement>(null)
  return (
    <div className="composer-wrap">
      <form className="composer" onSubmit={onSubmit}>
      <textarea value={text} onChange={(event) => onText(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); event.currentTarget.form?.requestSubmit() } }} placeholder={placeholder} aria-label="输入消息" rows={2} />{file && <div className="file-list">
      <span>
      <FileText size={13} />{file.name}<button type="button" aria-label={`移除 ${file.name}`} onClick={() => onFile(null)}>
      <X size={13} />
      </button>
      </span>
      </div>}<div className="composer-actions">
      <div>
      {/* 权限与附件共用工具栏，弹层向上展开，不占对话区域高度。 */}
      {permissionControl}
      <input ref={fileInput} type="file" accept=".txt,.md,.pdf,.doc,.docx,.xlsx,.pptx" hidden onChange={(event) => { onFile(event.target.files?.[0] ?? null); event.target.value = '' }} />
      <button type="button" className="tool-button" onClick={() => fileInput.current?.click()}>
      <Paperclip size={16} />
      <span>添加附件（一个）</span>
      </button>
      </div>{busy ? <Button type="button" size="icon" aria-label="停止处理" onClick={() => onStop()}>
      <Square size={14} />
      </Button> : <Button type="submit" size="icon" aria-label="发送消息" disabled={!text.trim()}>
      <ArrowUp size={17} />
      </Button>}</div>
      </form>
      <div className="composer-caption">
      <span>已选模板：{templateName ?? '未选择'}</span>
      <span>内容由 AI 生成，请注意核实重要信息</span>
      </div>
      </div>
  )
}
