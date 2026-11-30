import { useEffect, useState } from 'react'
import { Download } from 'lucide-react'
import { Button } from './ui/button'
import { fetchPreview } from '../api/client'

export function PresentationPreview({ id, title, stale, rebuild, busy }: {
  id: string; title: string; stale: boolean; rebuild: () => void; busy: boolean
}) {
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
    <header><h2>{title}</h2><a className="preview-download" href={'/ppt-agent/v1/presentations/' + id + '/download'} download><Download size={16} aria-hidden="true" />下载 PPTX</a></header>
    {stale && <p>大纲或模板已更新。 <Button disabled={busy} onClick={rebuild}>重新构建</Button></p>}
    {error ? <p role="alert">{error} <Button onClick={() => setRetry(n => n + 1)}>重试预览</Button></p>
      : url ? <iframe title="PPT 页面预览" src={url} /> : <div className="preview-loading" role="status">
          <div className="preview-slide-placeholder" aria-hidden="true"><i /><i /><i /></div>
          <span>正在渲染演示文稿…</span>
        </div>}
  </section>
}
