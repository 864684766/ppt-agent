import { useEffect, useId, useRef } from 'react'
import { createPortal } from 'react-dom'
import { AlertTriangle, FilePlus2, FolderOpen, Terminal } from 'lucide-react'

type FullAccessDialogProps = {
  busy: boolean // 请求执行期间禁用确认，避免改变正在使用的权限快照。
  error: string // 保存授权失败时显示的提示；空字符串表示暂无错误。
  onCancel: () => void // 取消或 Esc 只关闭弹窗，不写入授权。
  onConfirm: () => void // 用户明确确认后，由工作区保存完全访问设置。
}

/** 自定义完全访问确认弹窗；HTML dialog 管理焦点约束和背景禁用，宿主管理授权。 */
export function FullAccessDialog({ busy, error, onCancel, onConfirm }: FullAccessDialogProps) {
  const dialog = useRef<HTMLDialogElement>(null)
  const cancelButton = useRef<HTMLButtonElement>(null)
  const titleId = useId()
  const descriptionId = useId()

  useEffect(() => {
    const element = dialog.current
    const previousFocus = document.activeElement
    // showModal 将自定义页面弹窗放入顶层，限制 Tab 焦点并阻止背景交互。
    element?.showModal()
    cancelButton.current?.focus()
    return () => {
      element?.close()
      // 关闭或卸载时回到权限入口，避免键盘焦点丢失在已删除的弹窗内。
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) previousFocus.focus()
    }
  }, [])

  // 放在 body 下，避免输入框 form 与布局容器影响弹窗定位或按钮行为。
  return createPortal(<dialog ref={dialog} className="full-access-dialog" aria-labelledby={titleId}
    aria-describedby={descriptionId} onCancel={event => { event.preventDefault(); onCancel() }}>
    <div className="full-access-dialog-content">
      <h2 id={titleId}><AlertTriangle size={22} aria-hidden="true" />要开启完全访问权限吗？</h2>
      <p id={descriptionId} className="full-access-intro">开启后，技能可在支持的范围内执行以下操作，无需再逐项向你请求批准。</p>
      <div className="full-access-capabilities">
        <div className="full-access-capability"><FolderOpen className="capability-files" size={23} aria-hidden="true" />
          <div><strong>读取参考资料</strong><p>读取技能内的参考文本，并交给模型使用</p></div>
        </div>
        <div className="full-access-capability"><Terminal className="capability-scripts" size={23} aria-hidden="true" />
          <div><strong>运行计算脚本</strong><p>执行已审核的本地计算操作，并使用计算结果</p></div>
        </div>
        <div className="full-access-capability"><FilePlus2 className="capability-reports" size={23} aria-hidden="true" />
          <div><strong>保存结果文件</strong><p>在项目报告目录中新建计算结果文本文件</p></div>
        </div>
      </div>
      <p className="full-access-warning">这可能带来数据泄露或错误操作风险，请仅在信任技能和当前设备时开启。授权仅保存在本浏览器，你可以随时关闭或重置。</p>
      {error && <p className="full-access-error" role="alert">{error}</p>}
      <div className="full-access-actions">
        <button ref={cancelButton} type="button" className="full-access-cancel" onClick={onCancel}>取消</button>
        <button type="button" className="full-access-confirm" disabled={busy} onClick={onConfirm}>
          <AlertTriangle size={16} aria-hidden="true" />确认开启
        </button>
      </div>
    </div>
  </dialog>, document.body)
}
