import test from 'node:test'
import assert from 'node:assert/strict'
import { clearAccessPermissions, readAccessPermissions, rememberAccessPermission, saveAccessPermissions } from '../src/lib/accessPermissions.ts'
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
    requests.push(JSON.parse(options.body.get('access_permissions')))
    return new Response('event: result\ndata: {"task_id":"task"}\n\n', { headers: { 'content-type': 'text/event-stream' } })
  }
  try {
    rememberAccessPermission('network:web-research')
    const input = { message: '计算', file: null, previousTaskId: null }
    await streamChat(input, new AbortController().signal, () => {})
    saveAccessPermissions({ ...readAccessPermissions(), fullAccess: true })
    await streamChat({ ...input, previousTaskId: 'task', permissionId: 'question' }, new AbortController().signal, () => {})
    clearAccessPermissions()
    await streamChat(input, new AbortController().signal, () => {})
    assert.deepEqual(requests, [
      { full_access: false, scopes: ['network:web-research'] },
      { full_access: true, scopes: ['network:web-research'] },
      { full_access: false, scopes: [] },
    ])
  } finally { globalThis.fetch = originalFetch }
})

test('本地存储不可用或内容损坏时默认不授权', () => {
  globalThis.localStorage = storage()
  // 旧版完全访问未包含全部文件操作，升级后仍需显式同意。
  localStorage.setItem('ppt-agent.access-permissions.v2', JSON.stringify({ fullAccess: true, scopes: [] }))
  assert.equal(readAccessPermissions().fullAccess, false)
  localStorage.setItem('ppt-agent.access-permissions.v3', '{')
  assert.deepEqual(readAccessPermissions(), { fullAccess: false, scopes: [] })
  globalThis.localStorage = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') } }
  assert.equal(rememberAccessPermission('file:read:demo.txt'), false)
  assert.deepEqual(readAccessPermissions(), { fullAccess: false, scopes: [] })
})
