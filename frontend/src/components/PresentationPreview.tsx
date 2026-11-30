import { useEffect, useState } from 'react'
import { Button } from './ui/button'
import { fetchPreview } from '../api/client'

export function PresentationPreview({ id, title, stale, rebuild, busy, versions, selectVersion, revise }: {
  id: string; title: string; stale: boolean; rebuild: () => void; busy: boolean; versions: string[]; selectVersion: (id: string) => void; revise: (path: string, body: unknown) => void
}) {
  const [mode, setMode] = useState<'feedback' | 'pages'>('feedback')
  const [instruction, setInstruction] = useState('')
  const [pageTitle, setPageTitle] = useState('')
  const [url, setUrl] = useState('')
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const request = new AbortController()
    let objectUrl = ''
    setUrl('')
    setError('')
    fetchPreview(id, request.signal).then((blob) => {
      if (request.signal.aborted) return
      objectUrl = URL.createObjectURL(blob)
      setUrl(objectUrl)
    }).catch((e: Error) => { if (!request.signal.aborted) setError(e.message) })
    return () => { request.abort(); if (objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [id, retry])
  return <section className="presentation-preview">
    <header><h2>{title}</h2><a href={'/ppt-agent/v1/presentations/' + id + '/download'} download>下载 PPTX</a></header>
    <div className="preview-controls"><label>版本 <select disabled={busy} value={id} onChange={e => selectVersion(e.target.value)}>
      {versions.map((v,i) => <option key={v} value={v}>版本 {i+1}</option>)}</select></label>
      <select aria-label="反馈类型" disabled={busy} value={mode} onChange={e => {setMode(e.target.value as typeof mode); setInstruction('')}}>
        <option value="feedback">修改当前版本</option><option value="pages">追加一页</option></select></div>
    <form className="preview-controls" onSubmit={e => {e.preventDefault(); revise(mode, mode === 'feedback' ? {instruction} : {title:pageTitle,body:instruction})}}>
      {mode === 'pages' && <input aria-label="新增页标题" maxLength={200} placeholder="新增页标题" value={pageTitle} onChange={e => setPageTitle(e.target.value)}/>}
      <input aria-label="版本反馈" maxLength={mode === 'pages' ? 1000 : 2000} placeholder={mode === 'feedback' ? '例如：将第 2 页正文设为 18 磅深蓝色' : '新增页正文（可选）'} value={instruction} onChange={e => setInstruction(e.target.value)}/>
      <Button disabled={busy || !(mode === 'pages' ? pageTitle : instruction).trim()}>生成新版本</Button>
    </form>
    {stale && <p>大纲或模板已更新。 <Button disabled={busy} onClick={rebuild}>重新构建</Button></p>}
    {error ? <p role="alert">{error} <Button onClick={() => setRetry(n => n + 1)}>重试预览</Button></p>
      : url ? <iframe title="PPT 页面预览" src={url} /> : <p role="status">正在渲染演示文稿…</p>}
  </section>
}
