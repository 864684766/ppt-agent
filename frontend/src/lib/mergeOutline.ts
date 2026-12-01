import type { Outline } from '../api/contracts'

/** 后端续轮包含历史资料；保留已有页面，仅将未出现过的来源要点追加为新页面。 */
export function mergeOutline(previous: Outline | null, incoming: Outline, removed: ReadonlySet<string> = new Set()): Outline {
  if (!previous) return incoming
  const seen = new Set(previous.slides.flatMap((slide) => slide.bullets.flatMap((bullet) => bullet.point_ids)))
  const slides = incoming.slides.flatMap((slide) => {
    const bullets = slide.bullets.filter((bullet) => bullet.point_ids.some((id) => !seen.has(id)) && !bullet.point_ids.some(id => removed.has(id)))
    for (const bullet of bullets) for (const id of bullet.point_ids) seen.add(id)
    return bullets.length ? [{ ...slide, bullets, visual: bullets.length === slide.bullets.length ? slide.visual : null }] : []
  })
  return insertAddedPages(previous, slides)
}

/** 正文统一插在结束页之前，同一成品任务的重复完成通知按要点编号去重。 */
export function insertAddedPages(base: Outline, pages: Outline['slides']): Outline {
  const closing = base.slides.findIndex(s => s.role === 'closing')
  const seen = new Set(base.slides.map(s => JSON.stringify(s)))
  const additions = pages.filter(s => !seen.has(JSON.stringify(s)))
  if (!additions.length) return base
  const slides = [...base.slides]
  slides.splice(closing < 0 ? slides.length : closing, 0, ...additions)
  return {...base, slides}
}
