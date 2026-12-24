// 用 Node 内置测试运行器验证界面合并逻辑，不需要启动浏览器或模型。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mergeOutline } from '../src/lib/mergeOutline.ts'

const oldPoint = { content: '北海', point_ids: ['p1'] }
const newPoint = { content: '白沙滩', point_ids: ['p2'] }
const page = { role: 'content', title: '概览', bullets: [oldPoint] }
const base = { title: '玻璃海', slides: [page, { role: 'closing', title: '结束', bullets: [] }] }
const incoming = { title: '专题', slides: [{ ...page, title: '涠洲岛' }] }

test('新专题可重复引用旧资料，放在结束页之前，不修改原对象', () => {
  const merged = mergeOutline(base, incoming, { outline_action: 'append' }, new Set())
  assert.deepEqual(merged.changed, [1])
  assert.deepEqual(merged.outline.slides.map(s => s.title), ['概览', '涠洲岛', '结束'])
  assert.equal(base.slides.length, 2)
})

test('指定页补充时页内去重，改写只替换目标页', () => {
  const delta = { ...incoming, slides: [{ ...page, bullets: [oldPoint, newPoint] }] }
  const plan = { outline_action: 'extend', target_title: '概览' }
  const merged = mergeOutline(base, delta, plan, new Set())
  assert.deepEqual(merged.outline.slides[0].bullets, [oldPoint, newPoint])
  const rewritten = mergeOutline(base, incoming, { ...plan, outline_action: 'replace' }, new Set())
  assert.equal(rewritten.outline.slides[0].title, '涠洲岛')
  assert.equal(rewritten.outline.slides[1], base.slides[1])
})

test('原页改名或资料已手工删除时不覆盖现有大纲', () => {
  assert.equal(mergeOutline(base, incoming, { outline_action: 'replace', target_title: '旧名' }, new Set()).outline, base)
  assert.equal(mergeOutline(base, incoming, null, new Set(['p1'])).outline, base)
})

test('保留手工编辑，重复投递完整页面时只追加一次', () => {
  const edited = { title: '用户标题', slides: [{ ...page, title: '手工编辑的页面' }] }
  const first = mergeOutline(edited, incoming, null, new Set())
  assert.equal(first.outline.title, edited.title)
  assert.deepEqual(first.outline.slides[0], edited.slides[0])
  const repeated = mergeOutline(first.outline, incoming, null, new Set())
  assert.equal(repeated.outline.slides.length, 2)
  assert.deepEqual(repeated.changed, [])
})
