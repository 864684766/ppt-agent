import type { Outline } from '../api/contracts'

/** 字段名称与可编辑大纲位置对应，页码和要点编号从 1 开始。 */
export function buildIssues(outline: Outline, templateKey: string | null): string[] {
  const issues: string[] = []
  if (!templateKey?.trim()) issues.push('请先从模板库选择一份模板。')
  if (!outline.title.trim()) issues.push('大纲标题不能为空。')
  if (!outline.slides.length || outline.slides.length > 50) issues.push('大纲需要 1 至 50 页。')
  if (!outline.slides.some(s => s.role === 'content')) issues.push('大纲至少需要一张内容页。')
  outline.slides.forEach((slide, i) => {
    if (!slide.title.trim()) issues.push(`第 ${i + 1} 页标题不能为空。`)
    if (slide.role === 'content' && !slide.bullets.length) issues.push(`第 ${i + 1} 页至少需要一条要点。`)
    slide.bullets.forEach((bullet, n) => {
      if (!bullet.content.trim()) issues.push(`第 ${i + 1} 页要点 ${n + 1} 不能为空。`)
      if (!bullet.point_ids.length || bullet.point_ids.some(id => !id.trim())) issues.push(`第 ${i + 1} 页要点 ${n + 1} 缺少来源编号。`)
    })
  })
  return issues
}
