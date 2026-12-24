import { useEffect, useRef, useState } from 'react'
import { Trash2, Plus, FileText, Layers3, Sparkles } from 'lucide-react'
import type { Outline } from '../api/contracts'
import { Button } from './ui/button'

export function OutlinePanel({ changes, outline, draft, busy, notice, onChange }: { changes: { indices: number[]; label: string }; outline: Outline; draft: boolean; busy: boolean; notice: string; onChange: (outline: Outline) => void }) {
  // 用户可能正停在很长的大纲顶部，自动定位到本轮第一处变化。
  const firstChange = useRef<HTMLDivElement>(null)
  useEffect(() => { firstChange.current?.scrollIntoView({ block: 'center' }) }, [changes])
  // 生成期间暂停编辑，保留本轮的合并基准。
  // 保留页面角色及来源编号，只更新用户修改的文字。
  function updateSlide(index: number, update: (slide: Outline['slides'][number]) => Outline['slides'][number]) {
    onChange({ ...outline, slides: outline.slides.map((slide, position) => position === index ? update(slide) : slide) })
  }
  // null 代表未添加，page 代表新正文页，数字代表要插入要点的现有页。
  const [target, setTarget] = useState<'page' | number | null>(null)
  const [title, setTitle] = useState('')
  const [point, setPoint] = useState('')
  function startAdding(next: 'page' | number) {
    setTarget(next)
    setTitle('')
    setPoint('')
  }
  function addNode() {
    if (busy || target === null || !point.trim()) return
    const bullet = {content: point.trim(), point_ids: ['manual:' + crypto.randomUUID()]}
    if (target === 'page') {
      if (!title.trim() || outline.slides.length >= 50) return
      const slides = [...outline.slides]
      const closing = slides.findIndex(slide => slide.role === 'closing')
      slides.splice(closing < 0 ? slides.length : closing, 0, {role: 'content', title: title.trim(), bullets: [bullet]})
      onChange({...outline, slides})
    } else {
      updateSlide(target, slide => ({...slide, bullets: [...slide.bullets, bullet]}))
    }
    setTarget(null)
  }
  function deletePage(index: number) {
    setTarget(null)
    onChange({...outline, slides: outline.slides.filter((_, position) => position !== index)})
  }
  function deletePoint(index: number, point: number) {
    setTarget(null)
    updateSlide(index, slide => ({...slide, visual: null, bullets: slide.bullets.filter((_, i) => i !== point)}))
  }
  function editor() {
    return <form className="outline-node-editor" onSubmit={event => {event.preventDefault(); addNode()}}>
      {target === 'page' && <input className="outline-input slide-title" aria-label="新增页标题" placeholder="输入页面标题" autoFocus value={title} onChange={event => setTitle(event.target.value)} />}
      <textarea className="outline-input bullet-input" aria-label="新增要点" placeholder="输入要点内容" autoFocus={target !== 'page'} value={point} onChange={event => setPoint(event.target.value)} />
      <div><Button type="submit" disabled={busy || !point.trim() || (target === 'page' && !title.trim())}>添加</Button>
        <Button type="button" variant="ghost" onClick={() => setTarget(null)}>取消</Button></div>
    </form>
  }
  return <section className="outline-panel"><div className="panel-top"><div><span className="section-kicker">THE BIG PICTURE</span><h2>内容大纲</h2></div><div className="outline-actions"><Button type="button" variant="outline" disabled={busy || outline.slides.length >= 50} onClick={() => startAdding('page')}><Plus size={15} />新增内容页</Button><span className="outline-icon"><Layers3 size={17} /></span></div></div>
    <p className="panel-description">{busy ? '请等待当前操作完成后再编辑。' : '点击标题或要点即可编辑。'}</p>
    <div className="outline-summary"><div className="summary-icon"><FileText size={18} /></div><div className="outline-summary-copy"><input className="outline-input outline-title" aria-label="大纲标题" value={outline.title} readOnly={busy} onChange={(event) => onChange({ ...outline, title: event.target.value })} /><span>{draft ? '预览草稿' : '本轮结果'} · {outline.slides.length} 页</span></div></div>
    {target === 'page' && editor()}
    <div className="outline-list">{outline.slides.map((slide, index) => <div className="outline-item" ref={index === changes.indices[0] ? firstChange : null} key={`${index}:${slide.bullets.flatMap(bullet => bullet.point_ids).join("|")}`}><div className="outline-index">{String(index + 1).padStart(2, '0')}</div><div className="outline-copy"><div className="outline-slide-header"><input className="outline-input slide-title" aria-label={`第 ${index + 1} 页标题`} value={slide.title} readOnly={busy} onChange={(event) => onChange({ ...outline, slides: outline.slides.map((item, position) => position === index ? { ...item, title: event.target.value } : item) })} />{changes.indices.includes(index) && <strong style={{ color: "#6241ba", whiteSpace: "nowrap", fontSize: 12 }}>{changes.label}</strong>}<span className="outline-tag">{({ cover: '封面', content: '内容', closing: '结尾' } as Record<string, string>)[slide.role] ?? slide.role}</span>{slide.role === 'content' && <Button type="button" variant="ghost" size="icon" disabled={busy} aria-label={`删除第 ${index + 1} 页`} title="删除内容页" onClick={() => deletePage(index)}><Trash2 size={15} /></Button>}</div>{slide.bullets.map((bullet, i) => <div className="outline-bullet" key={i}><span aria-hidden="true">•</span><textarea className="outline-input bullet-input" aria-label={`第 ${index + 1} 页要点 ${i + 1}`} value={bullet.content} readOnly={busy} rows={Math.max(2, bullet.content.split('\n').length)} onChange={(event) => updateSlide(index, (current) => ({ ...current, bullets: current.bullets.map((item, position) => position === i ? { ...item, content: event.target.value } : item) }))} /><Button type="button" variant="ghost" size="icon" disabled={busy} aria-label={`删除第 ${index + 1} 页要点 ${i + 1}`} title="删除要点" onClick={() => deletePoint(index, i)}><Trash2 size={14} /></Button></div>)}{target === index ? editor() : <Button type="button" variant="ghost" disabled={busy} onClick={() => startAdding(index)}><Plus size={14} />添加要点</Button>}</div></div>)}{busy && <div className="outline-skeleton" role="status" aria-label="正在整理大纲"><span /><span /><span /></div>}</div>
    {notice && <div className="outline-note"><Sparkles size={16} /><p>{notice}</p></div>}
  </section>
}
