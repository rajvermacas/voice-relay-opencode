// The OpenCode plugin, against a fake relay: a close unlinks even while the turn cancel hangs,
// and a plugin reload links its sessions again instead of ending the voice link.
// Run with: node --test tests/plugin.test.mjs
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, readFile, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'

const home = await mkdtemp(path.join(tmpdir(), 'voice-relay-'))
process.env.VOICE_RELAY_HOME = home
await writeFile(path.join(home, 'token'), 'secret\n') // the plugin authenticates with it
const plugin = (await import('../opencode/server.js')).default

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

function fake() {
  const state = {
    linked: false,
    closed: false, // closed by voice on the server while the plugin missed the close command
    unlinked: 0,
    linkCalls: 0,
    interrupts: 0,
    queue: [],
    waiters: [],
    hangInterrupt: false,
    release: undefined,
  }
  const gate = new Promise(resolve => { state.release = resolve })
  // newest waiter only: a disposed instance's poll may still wait here, and must not eat the command
  const notify = () => state.waiters.pop()?.()

  globalThis.fetch = async (url, init = {}) => {
    const route = new URL(url).pathname
    const json = (status, body) => new Response(JSON.stringify(body), { status })
    if (route === '/claude/health') return json(200, { service: 'voice-relay', problems: [] })
    if (route === '/claude/link') {
      if (state.closed && JSON.parse(init.body).restore) return new Response(null, { status: 410 })
      state.closed = false
      state.linked = true
      state.linkCalls += 1
      return json(200, { name: 'Projects' })
    }
    if (route === '/claude/unlink') {
      state.linked = false
      state.unlinked += 1
      return new Response(null, { status: 204 })
    }
    if (route === '/claude/next') {
      if (state.closed) return new Response(null, { status: 410 })
      if (!state.linked) return new Response(null, { status: 409 })
      while (!state.queue.length) {
        if (!state.linked) return new Response(null, { status: 204 })
        await Promise.race([new Promise(resolve => state.waiters.push(resolve)), sleep(3000)])
        if (state.late) { // a 410 that was already on its way when the operator linked again
          state.late = false
          return new Response(null, { status: 410 })
        }
      }
      return json(200, state.queue.shift())
    }
    return new Response(null, { status: 204 })
  }

  const events = []
  let wake
  async function* stream() {
    while (true) {
      if (!events.length) await new Promise(resolve => { wake = resolve })
      yield events.shift()
    }
  }
  const push = event => { events.push(event); wake?.(); wake = null }

  let command, promptHook
  const ctx = {
    options: { port: 7860 },
    location: { directory: '/work/Projects' },
    rpc: { register: async () => ({ events: { emit: async () => undefined } }) },
    command: { transform: async add => add({ add: handler => { command = handler } }) },
    session: {
      hook: async (name, fn) => { promptHook = fn },
      get: async () => ({ location: { directory: '/work/Projects' } }),
      prompt: async () => undefined,
      context: async () => [],
      interrupt: async () => {
        state.interrupts += 1
        if (state.hangInterrupt) await gate
      },
    },
    event: { subscribe: () => stream() },
  }
  return { state, ctx, push, wake: notify, run: text => command.execute({ sessionID: 'ses_1', prompt: { text } }) }
}

after(async () => { delete globalThis.fetch })

test('a close unlinks even while the running turn is slow to cancel', async () => {
  const relay = fake()
  const done = await plugin.setup(relay.ctx)
  relay.state.hangInterrupt = true
  await relay.run('')
  await sleep(200)
  relay.push({ type: 'session.execution.started', data: { sessionID: 'ses_1' } })
  await sleep(500) // let the plugin record the running turn before the close arrives
  relay.state.queue.push({ kind: 'close', text: '' })
  relay.wake()
  await sleep(1500)

  assert.equal(relay.state.interrupts, 1)
  assert.equal(relay.state.unlinked, 1, 'the session unlinked while the interrupt still hung')
  assert.equal(relay.state.linked, false)
  await done()
})

test('a plugin reload links its sessions again', async () => {
  const relay = fake()
  await writeFile(path.join(home, 'opencode-links.json'), JSON.stringify(['ses_1']))
  const first = await plugin.setup(relay.ctx)
  await sleep(300)
  assert.equal(relay.state.linkCalls, 1)
  await first() // dispose, as a config change does
  const second = await plugin.setup(relay.ctx)
  await sleep(400)
  assert.equal(relay.state.linkCalls, 2, 'the new instance linked the session again')
  relay.state.queue.push({ kind: 'close', text: '' })
  relay.wake()
  const links = () => readFile(path.join(home, 'opencode-links.json'), 'utf8').then(JSON.parse, () => [])
  for (let tries = 0; tries < 20 && (await links()).length > 0; tries += 1) await sleep(200)
  assert.deepEqual(await links(), [], 'an explicit close is forgotten, so a reload cannot relink it')
  await second()
})

test('a session closed by voice while the plugin missed the close stays closed, even after a reload', async () => {
  const relay = fake()
  const links = () => readFile(path.join(home, 'opencode-links.json'), 'utf8').then(JSON.parse, () => [])
  await writeFile(path.join(home, 'opencode-links.json'), JSON.stringify(['ses_1']))
  const first = await plugin.setup(relay.ctx)
  await sleep(300)
  assert.equal(relay.state.linkCalls, 1)

  // the server dropped the link on a repeat close; the plugin's next poll is refused with 410
  relay.state.linked = false
  relay.state.closed = true
  relay.wake()
  for (let tries = 0; tries < 20 && (await links()).length > 0; tries += 1) await sleep(200)
  assert.deepEqual(await links(), [], 'the closed session is forgotten')
  assert.equal(relay.state.linkCalls, 1, 'and never linked again on its own')
  await first()

  // a stale links file (say, a close missed while the plugin was down) cannot resurrect it either
  await writeFile(path.join(home, 'opencode-links.json'), JSON.stringify(['ses_1']))
  const second = await plugin.setup(relay.ctx)
  await sleep(400)
  assert.equal(relay.state.linked, false, 'the reload\'s relink was refused')
  assert.deepEqual(await links(), [], 'and the refused id was forgotten')
  await second()
})

test('a late 410 does not end a link the operator just made again', async () => {
  const relay = fake()
  const links = () => readFile(path.join(home, 'opencode-links.json'), 'utf8').then(JSON.parse, () => [])
  await writeFile(path.join(home, 'opencode-links.json'), JSON.stringify(['ses_1']))
  const dispose = await plugin.setup(relay.ctx)
  await sleep(300)
  relay.state.late = true // the waiting poll's answer is a 410 from before the new link
  await relay.run('') // the operator's /voice-relay
  await sleep(300)
  assert.equal(relay.state.linkCalls, 2)
  relay.wake()
  await sleep(300)
  assert.equal(relay.state.late, false, 'the stale 410 was delivered')
  assert.deepEqual(await links(), ['ses_1'], 'and the session is still remembered')
  relay.state.queue.push({ kind: 'close', text: '' })
  relay.wake()
  for (let tries = 0; tries < 20 && (await links()).length > 0; tries += 1) await sleep(200)
  assert.deepEqual(await links(), [], 'the link still polls: it takes the next close')
  await dispose()
})
