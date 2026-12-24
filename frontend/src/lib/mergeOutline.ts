import type { Outline, PagePlan } from '../api/contracts'

/**
 * previous 是发送前的可编辑大纲，incoming 只含本轮页面，plan 决定新增还是修改。
 * removed 保存用户手动删除的要点编号。返回合并结果及本轮变化位置，不能安全修改时给出原因。
 */
export function mergeOutline(previous: Outline | null, incoming: Outline, plan: PagePlan | null, removed: ReadonlySet<string>) {
  const unchanged = (notice: string) => ({ outline: previous, changed: [] as number[], notice })
  if (!previous) return { outline: incoming, changed: [] as number[], notice: '' }
  // 只过滤用户明确删除的要点。资料在别的页用过，仍可支撑新专题。
  const additions = incoming.slides.flatMap(page => {
    const bullets = page.bullets.filter(b => !b.point_ids.some(id => removed.has(id)))
    return bullets.length ? [{ ...page, bullets, visual: bullets.length === page.bullets.length ? page.visual : null }] : []
  })
  if (!additions.length) return unchanged('本轮没有可添加的要点，已保留原大纲。')
  const slides = [...previous.slides]
  const action = plan?.outline_action ?? 'append'
  if (action === 'extend' || action === 'replace') {
    // 手工改名、删除或同名页会让定位失效。避免用过期下标覆盖另一页。
    const matches = slides.filter(page => page.title === plan?.target_title)
    if (matches.length !== 1 || matches[0].role !== 'content')
      return unchanged('无法唯一定位原页，已保留大纲。请核对页标题。')
    const original = matches[0]
    const index = slides.indexOf(original)
    if (action === 'extend') {
      // 补充只在目标页内按文字去重，保留用户手工编辑的标题和正文。
      const seen = new Set(original.bullets.map(b => b.content.trim()))
      const bullets = [...original.bullets]
      for (const bullet of additions.flatMap(page => page.bullets)) {
        if (seen.has(bullet.content.trim())) continue
        bullets.push(bullet)
        seen.add(bullet.content.trim())
      }
      if (bullets.length === original.bullets.length) return unchanged('该页已有这些要点，未重复添加。')
      slides[index] = { ...original, bullets, visual: null }
    } else {
      if (additions.length !== 1) return unchanged('本轮未生成唯一的替换页，已保留原页。')
      slides[index] = additions[0]
    }
    return { outline: { ...previous, slides }, changed: [index], notice: '已更新第 ' + (index + 1) + ' 页。' }
  }
  // 相同标题和相同正文才是重复页，引用相同但主题不同的页面仍可新增。
  const signature = (page: Outline['slides'][number]) =>
    JSON.stringify([page.title.trim(), page.bullets.map(b => b.content.trim())])
  const seenPages = new Set(slides.map(signature))
  const fresh = additions.filter(page => {
    const key = signature(page)
    if (seenPages.has(key)) return false
    seenPages.add(key)
    return true
  })
  if (!fresh.length) return unchanged('已有相同标题和内容的页面，未重复添加。')
  if (slides.length + fresh.length > 50) return unchanged('新增后超过 50 页，已保留原大纲。')
  const closing = slides.findIndex(page => page.role === 'closing')
  const start = closing < 0 ? slides.length : closing
  slides.splice(start, 0, ...fresh)
  return { outline: { ...previous, slides }, changed: fresh.map((_, i) => start + i),
    notice: '本轮新增 ' + fresh.length + ' 页。' }
}
