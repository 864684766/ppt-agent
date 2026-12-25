import test from 'node:test'
import assert from 'node:assert/strict'
import { clearSkillPermissions, readSkillPermissions, rememberSkillPermission, saveSkillPermissions } from '../src/lib/skillPermissions.ts'
import { streamChat } from '../src/api/client.ts'

function storage() {
  const values = new Map()
  return { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key) }
}

test('每次聊天和授权回答都发送当前权限，清除后发送空快照', async () => {
  globalThis.localStorage = storage()
  const originalFetch = globalThis.fetch
  const requests = []
  globalThis.fetch = async (_url, options) => {
    requests.push(JSON.parse(options.body.get('skill_permissions')))
    return new Response('event: result\ndata: {"task_id":"task"}\n\n', { headers: { 'content-type': 'text/event-stream' } })
  }
  try {
    rememberSkillPermission('run:fitness:版本:bmi')
    const input = { message: '计算', file: null, previousTaskId: null }
    await streamChat(input, new AbortController().signal, () => {})
    saveSkillPermissions({ ...readSkillPermissions(), fullAccess: true })
    await streamChat({ ...input, previousTaskId: 'task', permissionId: 'question' }, new AbortController().signal, () => {})
    clearSkillPermissions()
    await streamChat(input, new AbortController().signal, () => {})
    assert.deepEqual(requests, [
      { full_access: false, scopes: ['run:fitness:版本:bmi'] },
      { full_access: true, scopes: ['run:fitness:版本:bmi'] },
      { full_access: false, scopes: [] },
    ])
  } finally { globalThis.fetch = originalFetch }
})

test('本地存储不可用或内容损坏时默认不授权', () => {
  globalThis.localStorage = storage()
  localStorage.setItem('ppt-agent.skill-permissions.v1', '{')
  assert.deepEqual(readSkillPermissions(), { fullAccess: false, scopes: [] })
  globalThis.localStorage = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') } }
  assert.equal(rememberSkillPermission('run:test'), false)
  assert.deepEqual(readSkillPermissions(), { fullAccess: false, scopes: [] })
})
