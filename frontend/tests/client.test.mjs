import test from 'node:test'
import assert from 'node:assert/strict'
import { streamChat, listTemplates } from '../src/api/client.ts'

test('事件流跨 UTF-8 字节分片、心跳及 CRLF 仍按顺序解析', async () => {
  const original = globalThis.fetch
  const bytes = new TextEncoder().encode(': heartbeat\r\n\r\nevent: thinking\r\ndata: {"text":"正在思考"}\r\n\r\nevent: result\r\ndata: {"task_id":"abc"}\r\n\r\n')
  globalThis.fetch = async () => new Response(new ReadableStream({ start(controller) { for (const byte of bytes) controller.enqueue(Uint8Array.of(byte)); controller.close() } }), { headers: { 'content-type': 'text/event-stream' } })
  try {
    const events = []
    await streamChat({ message: '测试', file: null, templateKey: null, previousTaskId: null }, new AbortController().signal, (event) => events.push(event))
    assert.deepEqual(events.map((event) => event.event), ['thinking', 'result'])
    assert.equal(events[0].data.text, '正在思考')
  } finally { globalThis.fetch = original }
})

test('模板空页仍继续读取后续页', async () => {
  const original = globalThis.fetch
  let count = 0
  globalThis.fetch = async (url) => {
    count++
    if (count === 1) return Response.json({ items: [], is_truncated: true, next_continuation_token: 'next' })
    assert.match(String(url), /continuation_token=next/)
    return Response.json({ items: [{ object_key: 'a.pptx' }], is_truncated: false, next_continuation_token: null })
  }
  try { assert.equal((await listTemplates(new AbortController().signal))[0].object_key, 'a.pptx') }
  finally { globalThis.fetch = original }
})


test('只有授权卡片提交问题编号，键入相同文字仍然是普通聊天', async () => {
  const original = globalThis.fetch
  const forms = []
  // 不连接后端，只检查浏览器实际交给 fetch 的表单字段。
  globalThis.fetch = async (_address, options) => {
    forms.push(options.body)
    return new Response('event: result\ndata: {"task_id":"demo"}\n\n', { headers: { 'content-type': 'text/event-stream' } })
  }
  try {
    const input = { message: '允许一次', previousTaskId: 'demo', file: null }
    await streamChat(input, new AbortController().signal, () => {})
    await streamChat({ ...input, permissionId: 'card' }, new AbortController().signal, () => {})
    assert.equal(forms[0].has('permission_id'), false)
    assert.equal(forms[1].get('permission_id'), 'card')
    assert.equal(forms[1].get('previous_task_id'), 'demo')
  } finally {
    globalThis.fetch = original
  }
})
