import { useEffect, useId, useRef, useState } from 'react'
import { Check, RotateCcw, ShieldCheck, ShieldAlert } from 'lucide-react'

type SkillPermissionSettingsProps = {
  fullAccess: boolean // 当前浏览器是否允许全部已支持的技能操作。
  scopeCount: number // 已单独记住的授权范围数量。
  busy: boolean // 请求进行中禁止修改权限，避免界面与本轮快照不一致。
  notice: string // 工作区返回的操作结果或存储失败提示。
  onFullAccessChange: (enabled: boolean) => void // 工作区负责确认和保存；取消或失败时保留原状态。
  onReset: () => void // 工作区清除全部授权，并返回可展示的操作结果。
}

/** 输入框工具栏的权限入口；仅管理弹层开合，权限与持久化由工作区负责。 */
export function SkillPermissionSettings({ fullAccess, scopeCount, busy, notice, onFullAccessChange, onReset }: SkillPermissionSettingsProps) {
  const [open, setOpen] = useState(false)
  const container = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const firstOption = useRef<HTMLButtonElement>(null)
  const panelId = useId()
  const status = fullAccess ? '完全访问' : scopeCount > 0 ? `按需批准，已记住 ${scopeCount} 项授权` : '按需批准'

  useEffect(() => {
    if (!open) return
    // 展开后焦点进入选项；生成中选项禁用时保留触发按钮焦点。
    firstOption.current?.focus()
    function closeOutside(event: PointerEvent) {
      if (event.target instanceof Node && !container.current?.contains(event.target)) setOpen(false)
    }
    function closeOnEscape(event: KeyboardEvent) {
      if (event.key !== 'Escape') return
      event.preventDefault()
      setOpen(false)
      trigger.current?.focus()
    }
    document.addEventListener('pointerdown', closeOutside)
    document.addEventListener('keydown', closeOnEscape)
    // 关闭或卸载后清理监听，避免重复处理点击和键盘事件。
    return () => {
      document.removeEventListener('pointerdown', closeOutside)
      document.removeEventListener('keydown', closeOnEscape)
    }
  }, [open])

  return <div ref={container} className="composer-permissions" onBlur={event => {
    // Tab 移到附件等外部控件时关闭，确认弹窗单独管理自身焦点。
    if (event.relatedTarget instanceof Node && !event.currentTarget.contains(event.relatedTarget)) setOpen(false)
  }}>
    <button ref={trigger} type="button" className={`permission-trigger${fullAccess ? ' is-full-access' : ''}`}
      aria-label={`技能权限：${status}`} title={`技能权限：${status}`} aria-expanded={open}
      aria-controls={open ? panelId : undefined} aria-haspopup="dialog" onClick={() => setOpen(value => !value)}>
      {fullAccess ? <ShieldAlert size={17} aria-hidden="true" /> : <ShieldCheck size={17} aria-hidden="true" />}
    </button>
    {open && <div id={panelId} className="permission-popover" role="dialog" aria-label="技能权限设置">
      <div className="permission-menu-heading">技能操作如何批准？</div>
      {/* 只呈现后端真实支持的模式，不增加未实现的自动风险判断。 */}
      <div className="permission-mode-list" role="group" aria-label="批准方式">
        <button ref={firstOption} type="button" className="permission-mode" aria-pressed={!fullAccess}
          disabled={busy} onClick={() => { if (fullAccess) onFullAccessChange(false) }}>
          <span><strong>按需批准</strong><small>未授权的操作执行前，先询问你</small></span>
          {!fullAccess && <Check size={16} aria-hidden="true" />}
        </button>
        <button type="button" className="permission-mode permission-mode-full" aria-pressed={fullAccess}
          disabled={busy} onClick={() => {
            if (fullAccess) return
            // 先收起菜单并聚焦稳定的入口，确认弹窗关闭后即可返回此处。
            setOpen(false)
            trigger.current?.focus()
            onFullAccessChange(true)
          }}>
          <span><strong>完全访问</strong><small>自动允许技能读取、计算和保存文件</small></span>
          {fullAccess && <Check size={16} aria-hidden="true" />}
        </button>
      </div>
      <div className="permission-menu-footer"><span>本浏览器 · 已记住 {scopeCount} 项</span>
        <button type="button" disabled={busy} onClick={onReset} title="清除全部技能授权，恢复逐项询问">
          <RotateCcw size={12} aria-hidden="true" />重置授权
        </button>
      </div>
      {busy && <p className="permission-menu-notice">处理完成后可修改权限</p>}
      {notice && <p className="permission-menu-notice" role="status">{notice}</p>}
    </div>}
  </div>
}
