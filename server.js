// Voice relay for OpenCode 2.x (Promise plugin API): the OpenCode side of the voice bridge. It links a session to
// this repository's own voice server (./voice), runs the voice agent's commands in it, and reports back.
// Install: add { "package": "/Users/mrinalraj/Projects/voice-relay-opencode" } to "plugins" in
// ~/.config/opencode/opencode.json, then run /voice-relay in a session. Option: "port" (7870).
import { execFile } from 'node:child_process'
import { readFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const RETRY_MS = 5000
const START_MS = 600_000 // the first start installs the server's Python packages
const LINE_CHARS = 400
const TARGET_CHARS = 60
const HISTORY_CHARS = 24_000 // the newest messages of the session, about 6k tokens
const MESSAGE_CHARS = 4_000
const SERVICE = 'voice-relay-opencode'
const TOKEN_FILE = path.join(homedir(), '.config', SERVICE, 'token')
const VOICE_PROJECT = path.join(path.dirname(fileURLToPath(import.meta.url)), 'voice')
const UV = 'https://docs.astral.sh/uv/getting-started/installation/'
export const NOTICES = {
  id: 'voice-relay-opencode',
  methods: {},
  events: {
    notice: {
      schema: {
        type: 'object',
        properties: { sessionID: { type: 'string' }, message: { type: 'string' }, variant: { type: 'string' } },
        required: ['sessionID', 'message', 'variant'],
      },
    },
  },
}
const STOPPED = 'The operator stopped the previous request before it finished. Resume it only if this prompt asks for it.'
const ABORTED = '(The operator stopped this turn before it finished.)'
const FAILED = '(This turn failed before it finished.)'
const SOURCE = 'voice-relay' // metadata on voice tasks, so they are not echoed back as typed prompts
const EVENTS = [
  'session.execution.started', 'session.execution.succeeded', 'session.execution.interrupted', 'session.execution.failed',
  'session.text.ended', 'session.tool.input.started', 'session.tool.called', 'session.step.ended', 'permission.asked', 'session.deleted',
]

export default {
  id: 'voice-relay-opencode',
  async setup(ctx) {
    const relay = { ctx, base: `http://127.0.0.1:${ctx.options.port || 7870}`, links: new Map(), asked: new Set(), alive: true }
    await ctx.command.transform(editor =>
      editor.add({
        name: 'voice-relay',
        description: 'Talk to this session by voice. /voice-relay settings, off (unlink), quit (stop the voice server).',
        execute: async ({ sessionID, prompt }) => command(relay, sessionID, prompt.text.trim()),
      }),
    )
    relay.rpc = await ctx.rpc.register(NOTICES, {})
    await ctx.session.hook('prompt', e => submitted(relay, e))
    void watch(relay, ctx.event.subscribe({ types: EVENTS }))
    return async () => {
      relay.alive = false
      await Promise.all([...relay.links.values()].map(link => stop(relay, link, '/session/unlink')))
    }
  },
}

async function command(relay, sessionID, args) {
  const link = relay.links.get(sessionID)
  if (args === 'off' || args === 'quit') {
    if (link) await stop(relay, link, '/session/unlink')
    if (args === 'quit') await call(relay, { sessionID }, '/control/quit', {})
    return
  }
  if (args === 'settings') {
    const started = await ready(relay)
    if (started === true) await call(relay, { sessionID }, '/control/open', { page: 'settings' })
    else await tell(relay, sessionID, [started])
    return
  }
  void connect(relay, sessionID, true)
}

/** Links the session to the voice server, starting the server first when it is not up, and opens the voice
 * window unless one is open. */
async function connect(relay, sessionID, open) {
  const link = relay.links.get(sessionID) ?? { sessionID, attempt: 0, text: '', tools: [], names: new Map() }
  relay.links.set(sessionID, link)
  const attempt = ++link.attempt // a newer /voice-relay or off ends an older connect
  link.on = false
  const started = await ready(relay)
  if (started !== true) return tell(relay, sessionID, [started])
  if (link.attempt !== attempt) return
  const linked = await linkSession(relay, link)
  if (linked === undefined) return tell(relay, sessionID, ['The voice server did not accept the link. Run /voice-relay again.'])
  link.on = true
  if (!link.polling) void poll(relay, link)
  if (open) await call(relay, link, '/control/open', { page: open === 'settings' || linked.length > 0 ? 'settings' : 'voice' })
  if (open) await tell(relay, sessionID, linked, `Voice link on as ${link.name}.`)
}

/** Shows the operator a toast in OpenCode (through tui.js): what is wrong, or that all is well. A message to
 * the session would reach the model at its next turn, so notices go over the plugin's RPC events instead. */
async function tell(relay, sessionID, problems, fine) {
  const message = problems.length > 0 ? problems.join(' ') : fine
  const variant = problems.length > 0 ? 'warning' : 'success'
  if (message) await relay.rpc?.events.emit('notice', { sessionID, message, variant }).catch(() => undefined)
}

async function stop(relay, link, route) {
  link.attempt += 1
  link.on = false
  link.abort?.abort()
  relay.links.delete(link.sessionID)
  await call(relay, link, route, {})
}

/** True once the voice server answers, else why it could not start. */
async function ready(relay) {
  return (await up(relay)) || (await start(relay))
}

async function start(relay) {
  const args = ['run', '--frozen', '--no-dev', '--quiet', '--project', VOICE_PROJECT, SERVICE, 'start']
  const env = { ...process.env, VOICE_RELAY_OPENCODE_PORT: String(relay.ctx.options.port || 7870) }
  return new Promise(resolve => {
    execFile('uv', args, { cwd: VOICE_PROJECT, env, timeout: START_MS }, (error, stdout, stderr) => {
      if (error === null) return resolve(true)
      if (error.code === 'ENOENT') return resolve(`Install uv to run the voice server: ${UV}`)
      const said = `${stderr}\n${stdout}`.trim().split('\n').at(-1)
      resolve(`The voice server did not start: ${said || error.message}`)
    })
  })
}

async function linkSession(relay, link) {
  const session = await relay.ctx.session.get({ sessionID: link.sessionID }).catch(() => undefined)
  const cwd = session?.location?.directory ?? relay.ctx.location?.directory ?? process.cwd()
  const folder = cwd.split(/[\\/]/).filter(Boolean).at(-1) ?? 'session'
  const reply = await call(relay, link, '/session/link', { name: folder, cwd })
  if (reply.status !== 200) return undefined
  const linked = JSON.parse(reply.text)
  link.name = linked.name
  return linked.problems ?? []
}

async function poll(relay, link) {
  link.polling = true
  while (link.on && relay.alive) {
    const { status, text } = await call(relay, link, '/session/next')
    if (!link.on || !relay.alive) break
    if (status === 409) {
      if ((await linkSession(relay, link)) === undefined) await pause(RETRY_MS)
    } else if (status === 200) {
      await run(relay, JSON.parse(text), link).catch(() => undefined)
    } else if (status !== 204) {
      await pause(RETRY_MS)
    }
  }
  link.polling = false
}

async function run(relay, command, link) {
  const { session } = relay.ctx
  if (command.kind === 'task') {
    void session.prompt({ sessionID: link.sessionID, text: command.text, metadata: { source: SOURCE } }).catch(() => undefined)
  } else if (command.kind === 'context') {
    await call(relay, link, '/session/history', { history: await history(relay, link.sessionID) })
  } else if (link.running) {
    await session.interrupt({ sessionID: link.sessionID })
    link.stopped = true
  }
}

/** Tells the next prompt that a voice abort cut the last turn short, and reports typed prompts to the voice agent. */
function submitted(relay, e) {
  const link = relay.links.get(e.sessionID)
  if (!link?.on) return void claim(relay, e.sessionID)
  if (link.stopped) e.prompt.text = `${STOPPED}\n\n${e.prompt.text}`
  link.stopped = false
  if (e.metadata?.source !== SOURCE && e.prompt.text.trim() !== '') void report(relay, link, 'typed', e.prompt.text)
}

/** Links a session the voice server opened (by voice) at its first prompt. Asks once per session, and only a
 * server that already runs: a session nobody opened by voice costs one refused local connection. */
async function claim(relay, sessionID) {
  if (relay.asked.has(sessionID)) return
  relay.asked.add(sessionID)
  const cwd = relay.ctx.location?.directory ?? process.cwd()
  const reply = await call(relay, { sessionID }, '/session/claim', { cwd })
  if (reply.status === 200 && JSON.parse(reply.text).claimed) await connect(relay, sessionID, false)
}

async function watch(relay, events) {
  for await (const event of events) {
    const link = relay.links.get(event.data?.sessionID)
    if (link?.on) await observe(relay, link, event).catch(() => undefined)
  }
}

async function observe(relay, link, { type, data }) {
  if (type === 'session.execution.started') Object.assign(link, { running: true, text: '', tools: [], names: new Map() })
  else if (type === 'session.text.ended') link.text = data.text
  else if (type === 'session.tool.input.started') link.names.set(data.id, data.name)
  else if (type === 'session.tool.called') link.tools.push(`${link.names.get(data.id) ?? 'tool'} ${target(data.input)}`.trim())
  else if (type === 'session.step.ended' && data.finish === 'tool-calls') {
    const line = progress(link.text, link.tools)
    Object.assign(link, { text: '', tools: [] })
    if (line !== '') await report(relay, link, 'progress', line)
  } else if (type === 'permission.asked') {
    await report(relay, link, 'waiting', `${data.action} ${clip(data.resources.join(' '), TARGET_CHARS)}`.trim())
  } else if (type === 'session.deleted') {
    await stop(relay, link, '/session/unlink')
  } else if (type.startsWith('session.execution.')) {
    const answer = { succeeded: link.text.trim(), interrupted: ABORTED, failed: FAILED }[type.split('.').at(-1)]
    Object.assign(link, { running: false, text: '', tools: [] })
    await report(relay, link, 'answer', answer || '(The turn ended without a reply.)')
  }
}

function report(relay, link, kind, text) {
  return call(relay, link, '/session/report', { kind, text })
}

async function up(relay) {
  return fetch(`${relay.base}/health`)
    .then(async reply => reply.status === 200 && (await reply.json()).service === SERVICE)
    .catch(() => false)
}

/** One server call: a POST with a body, else a long-poll GET the link can abort. Status 0 means no answer. */
async function call(relay, link, route, body) {
  const token = await readFile(TOKEN_FILE, 'utf8').then(text => text.trim(), () => undefined)
  if (token === undefined) return { status: 0, text: '' }
  const headers = { authorization: `Bearer ${token}`, 'content-type': 'application/json', 'x-opencode-session': link.sessionID }
  if (body === undefined) link.abort = new AbortController()
  const init = body === undefined ? { headers, signal: link.abort.signal } : { method: 'POST', headers, body: JSON.stringify(body) }
  const reply = await fetch(`${relay.base}${route}`, init).catch(() => undefined)
  return reply === undefined ? { status: 0, text: '' } : { status: reply.status, text: await reply.text().catch(() => '') }
}

async function history(relay, sessionID) {
  const rows = (await relay.ctx.session.context({ sessionID }))
    .map(row => ({ role: row.type, text: (row.type === 'assistant' ? said(row.content) : (row.text ?? '')).trim() }))
    .filter(row => (row.role === 'user' || row.role === 'assistant') && row.text !== '')
    .map(row => `${row.role === 'user' ? 'Operator' : 'OpenCode'}: ${clip(row.text, MESSAGE_CHARS)}`)
  const kept = []
  let size = 0
  for (let index = rows.length - 1; index >= 0; index -= 1) {
    if (size + rows[index].length > HISTORY_CHARS) break
    kept.unshift(rows[index])
    size += rows[index].length
  }
  const omitted = rows.length - kept.length
  return [omitted > 0 ? `(${omitted} earlier messages omitted)` : '', ...kept].filter(Boolean).join('\n\n')
}

/** What an assistant message said, without its reasoning and tool parts. */
function said(content) {
  return (content ?? []).filter(part => part.type === 'text').map(part => part.text).join('\n')
}

function clip(text, chars) {
  return text.length <= chars ? text : `${text.slice(0, chars)} (cut)`
}

function progress(text, tools) {
  const said = text.trim().slice(0, LINE_CHARS)
  return [said, tools.length > 0 && `tools: ${tools.join(', ')}`].filter(Boolean).join(' | ')
}

function target(input) {
  if (typeof input !== 'object' || input === null) return ''
  const named = input.file_path ?? input.filePath ?? input.path ?? input.pattern ?? input.command
  return typeof named === 'string' ? named.slice(0, TARGET_CHARS) : ''
}

function pause(ms) {
  return new Promise(resolve => setTimeout(resolve, ms))
}
