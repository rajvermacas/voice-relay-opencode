// Voice relay for OpenCode 2.x (Promise plugin API). The OpenCode side of the voice bridge: it speaks the same
// /claude/* protocol as the Claude Code module (hooks/register.ts) and starts the same voice server, from this repo.
// Install: add { "package": "<this repo>/opencode" } to "plugins" in ~/.config/opencode/opencode.json, then run
// /voice-relay in a session. A session the voice agent opened links itself at its first prompt.
// Options: "port" (7860), "root" (the folder that holds the voice server; this repo by default).
import { execFile } from 'node:child_process'
import { appendFile, mkdir, readFile, realpath, rename, stat, writeFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const RETRY_MS = 5000
const CLOSE_MS = 120_000 // after a close, a turn that starts in this time is stopped at once
const START_MS = 600_000 // the first start installs the server
const LINE_CHARS = 400
const TARGET_CHARS = 60
const HISTORY_CHARS = 24_000 // the newest messages of the session, about 6k tokens
const MESSAGE_CHARS = 4_000
const TOKEN_FILE = path.join(process.env.VOICE_RELAY_HOME ?? path.join(homedir(), '.config/voice-relay'), 'token') // as the server finds it
const LINKS_FILE = path.join(process.env.VOICE_RELAY_HOME ?? path.join(homedir(), '.config/voice-relay'), 'opencode-links.json') // the sessions to link again after a reload
const EVENT_LOG = path.join(path.dirname(LINKS_FILE), 'event-probe.jsonl') // every subscribed event, for debugging
const EVENT_LOG_BYTES = 20 * 1024 * 1024 // past this the log moves to .1, and an older .1 to .2: two kept, as for server.log
const SERVER_ROOT = fileURLToPath(new URL('..', import.meta.url))
const STOPPED = 'The operator stopped the previous request before it finished. Resume it only if this prompt asks for it.'
const ABORTED = '(The operator stopped this turn before it finished.)'
const FAILED = '(This turn failed before it finished.)'
const SERVER_FAILED = 'The voice server did not start. Check that uv is installed, then run /voice-relay again. Logs: ~/.config/voice-relay.'
const SOURCE = 'voice-relay' // metadata on voice tasks, so they are not echoed back as typed prompts
const EVENTS = [
  'session.execution.started', 'session.execution.succeeded', 'session.execution.interrupted', 'session.execution.failed',
  'session.text.ended', 'session.tool.input.started', 'session.tool.called', 'session.step.ended', 'permission.asked', 'session.deleted',
]

/** Toasts for the TUI plugin (tui.js), since OpenCode plugins have no status line of their own. */
export const NOTICES = {
  id: 'voice-relay',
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

export default {
  id: 'voice-relay',
  async setup(ctx) {
    const relay = { ctx, base: `http://127.0.0.1:${ctx.options.port || 7860}`, links: new Map(), closing: new Set(), alive: true }
    relay.rpc = await ctx.rpc.register(NOTICES, {})
    await ctx.command.transform(editor =>
      editor.add({
        name: 'voice-relay',
        description: 'Talk to this session by voice. /voice-relay settings, off, quit.',
        execute: async ({ sessionID, prompt }) => command(relay, sessionID, prompt.text.trim()),
      }),
    )
    await ctx.session.hook('prompt', e => submitted(relay, e))
    relay.events = ctx.event.subscribe({ types: EVENTS })
    void watch(relay, relay.events)
    void relink(relay) // after a plugin reload (a config change), link the sessions again
    return async () => {
      // a reload disposes the plugin: stop polling, but keep the links, so the next instance
      // links them again instead of the whole voice link silently ending
      relay.alive = false
      relay.closing.clear() // the old instance must not stop turns the new one owns
      void relay.events.return?.()
      for (const link of relay.links.values()) {
        link.attempt += 1
        link.on = false
        link.abort?.abort()
      }
    }
  },
}

async function command(relay, sessionID, args) {
  const link = relay.links.get(sessionID)
  if (args === 'off' || args === 'quit') {
    await forget(sessionID) // an explicit off: the next reload must not link it again
    if (link) await stop(relay, link, args === 'quit' ? '/desktop/quit' : '/claude/unlink')
    else if (args === 'quit') await call(relay, { sessionID }, '/desktop/quit', {})
    return tell(relay, sessionID, args === 'quit' ? 'Voice server stopped for all sessions.' : 'Voice link off.', 'info')
  }
  if (args === 'settings') {
    if (await ready(relay)) await call(relay, { sessionID }, '/desktop/open', { page: 'settings' })
    else await tell(relay, sessionID, SERVER_FAILED, 'warning')
    return
  }
  await tell(relay, sessionID, 'Starting the voice link…', 'info')
  void connect(relay, sessionID)
}

/** Links the session and opens the voice window, which asks for any missing key itself. A claimed session was
 * opened from the voice window, so `claim` passes its link reply instead and the window stays as it is. */
async function connect(relay, sessionID, claimed, quiet = false) {
  const link = relay.links.get(sessionID) ?? { sessionID, attempt: 0, text: '', tools: [], names: new Map() }
  relay.links.set(sessionID, link)
  const attempt = ++link.attempt // a newer /voice-relay or off ends an older connect
  link.on = false
  if (claimed) link.name = claimed
  else if (!(await ready(relay))) return tell(relay, sessionID, SERVER_FAILED, 'warning')
  else if (link.attempt !== attempt) return
  else {
    const status = await linkSession(relay, link, quiet)
    if (status === 410) return closed(relay, link, attempt)
    if (status !== 200) return tell(relay, sessionID, 'The voice server did not accept the link. Run /voice-relay again.', 'warning')
  }
  if (!quiet) await remember(sessionID) // a relink at reload is already remembered, and must not resurrect a close
  link.on = true
  if (!link.polling) void poll(relay, link)
  if (!claimed) await call(relay, link, '/desktop/open', { page: 'client' })
  const window = claimed ? '' : ` The voice window is at ${relay.base}/voice.`
  if (!quiet) await tell(relay, sessionID, `Voice link on as ${link.name}.${window}`, 'success')
}

/** Links again the sessions linked before a plugin reload, once their server answers. */
async function relink(relay) {
  const ids = await remembered()
  if (!ids.length) return
  for (const sessionID of ids) {
    if (!relay.alive) return
    const session = await relay.ctx.session.get({ sessionID }).catch(() => undefined)
    if (!session) {
      writeLog({ type: 'relink', sessionID, folder: relay.ctx.location?.directory, decision: 'forgot: the session is gone' })
      await forget(sessionID) // the session is gone: nothing to link
      continue
    }
    const { owned, decision, mine, theirs } = await owns(relay, session)
    writeLog({ type: 'relink', sessionID, folder: mine, sessionFolder: theirs, decision })
    if (owned) await connect(relay, sessionID, undefined, true).catch(() => undefined)
  }
}

/**
 * Decides whether this plugin instance serves the session's folder. OpenCode loads one instance per
 * folder it opens, and all of them read the same links file: only the session's own instance may
 * link it again, or each instance would poll for it and post its answer once more. Both folders
 * are compared as real paths, so a symlink or another capitalization still matches; a subfolder
 * does not, or the instance for the home folder would own every session under it. With either
 * folder unknown it links, so the link is never lost, and the log says so.
 */
async function owns(relay, session) {
  const mine = relay.ctx.location?.directory
  const theirs = session.location?.directory
  if (!mine || !theirs) return { owned: true, decision: 'linked: a folder is unknown, so every instance may link it', mine, theirs }
  const [a, b] = await Promise.all([mine, theirs].map(folder => realpath(folder).catch(() => path.resolve(folder))))
  return a === b
    ? { owned: true, decision: 'linked: its folder is this instance\'s', mine: a, theirs: b }
    : { owned: false, decision: 'skipped: another instance serves its folder', mine: a, theirs: b }
}

/** The sessions linked before a reload: an explicit off, close or delete removes one. */
async function remembered() {
  return readFile(LINKS_FILE, 'utf8')
    .then(text => JSON.parse(text))
    .then(ids => (Array.isArray(ids) ? ids.filter(id => typeof id === 'string') : []))
    .catch(() => [])
}

async function remember(sessionID) {
  const ids = await remembered()
  if (ids.includes(sessionID)) return
  await writeLinks([...ids, sessionID])
}

async function forget(sessionID) {
  const ids = await remembered()
  if (ids.includes(sessionID)) await writeLinks(ids.filter(id => id !== sessionID))
}

async function writeLinks(ids) {
  await mkdir(path.dirname(LINKS_FILE), { recursive: true, mode: 0o700 }).catch(() => undefined)
  await writeFile(LINKS_FILE, JSON.stringify(ids), { mode: 0o600 }).catch(() => undefined)
}

async function tell(relay, sessionID, message, variant) {
  await relay.rpc?.events.emit('notice', { sessionID, message, variant }).catch(() => undefined)
}

async function stop(relay, link, path) {
  link.attempt += 1
  link.on = false
  link.abort?.abort()
  relay.links.delete(link.sessionID)
  await call(relay, link, path, {})
}

async function ready(relay) {
  return (await up(relay)) || (await start(relay))
}

async function start(relay) {
  const root = relay.ctx.options.root ?? SERVER_ROOT
  const args = ['run', '--frozen', '--no-dev', '--quiet', '--project', root, 'voice-relay', 'start']
  const env = { ...process.env, VOICE_RELAY_PORT: String(relay.ctx.options.port || 7860) }
  return new Promise(resolve => {
    execFile('uv', args, { cwd: root, env, timeout: START_MS }, error => resolve(error === null))
  })
}

/** Links the session and gives the status. `restore` marks a link the plugin makes on its own, which the
 * server refuses (410) for a session the operator closed by voice. */
async function linkSession(relay, link, restore) {
  const body = { ...(await where(relay, link.sessionID)), agent: 'opencode', ...(restore && { restore: true }) }
  const reply = await call(relay, link, '/claude/link', body)
  if (reply.status === 200) link.name = JSON.parse(reply.text).name
  return reply.status
}

/** The session's folder, and its name for the voice agent. */
async function where(relay, sessionID) {
  const session = await relay.ctx.session.get({ sessionID }).catch(() => undefined)
  const cwd = session?.location?.directory ?? relay.ctx.location?.directory ?? process.cwd()
  return { name: cwd.split(/[\\/]/).filter(Boolean).at(-1) ?? 'session', cwd }
}

/** Links a session the voice agent opened. Awaited by the prompt hook, so the link is on before the turn starts. */
async function claim(relay, sessionID) {
  if (!(await up(relay))) return
  const reply = await call(relay, { sessionID }, '/claude/claim', await where(relay, sessionID))
  const claimed = reply.status === 200 ? JSON.parse(reply.text) : {}
  if (claimed.claimed) await connect(relay, sessionID, claimed.name)
}

async function poll(relay, link) {
  link.polling = true
  while (link.on && relay.alive) {
    const attempt = link.attempt // a /voice-relay while this poll waits makes its answer stale
    const { status, text } = await call(relay, link, '/claude/next')
    if (!link.on || !relay.alive) break
    if (link.attempt !== attempt) continue
    if (status === 410) {
      await closed(relay, link, attempt) // closed by voice while this poll missed the close command
    } else if (status === 409) {
      const linked = await linkSession(relay, link, true)
      if (linked === 410) await closed(relay, link, attempt)
      else if (linked !== 200) await pause(RETRY_MS)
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
    await call(relay, link, '/claude/context', { history: await history(relay, link.sessionID) })
  } else if (command.kind === 'close') {
    // stop the turn and end the link together: the interrupt is not awaited, so a slow cancel
    // cannot hold up the unlink, and the unlink is retried, so a failed call cannot leave a
    // zombie that keeps the session listed while nothing polls
    await closed(relay, link, link.attempt)
    let reply = await call(relay, link, '/claude/unlink', {})
    for (let tries = 0; reply.status !== 204 && tries < 3; tries += 1) {
      await pause(RETRY_MS)
      reply = await call(relay, link, '/claude/unlink', {})
    }
    if (reply.status !== 204) {
      // unlinked nowhere: link it again rather than strand it
      relay.closing.delete(link.sessionID)
      await tell(relay, link.sessionID, 'The voice link did not close; linking it again.', 'warning')
      await connect(relay, link.sessionID)
    }
  } else if (link.running) {
    // not awaited: a slow cancel must not block the poll fetching the next command (a close
    // queued behind it would leave the session linked after the operator heard it closed)
    link.stopped = true
    void session.interrupt({ sessionID: link.sessionID }).catch(() => undefined)
  }
}

/** Ends a link closed by voice here: stops its turn, and forgets it so no reload links it again.
 * `attempt` is the connect the close answers; a newer /voice-relay since then wins. */
async function closed(relay, link, attempt) {
  if (link.attempt !== attempt) return
  const running = link.running
  link.attempt += 1
  link.on = false
  link.abort?.abort()
  relay.links.delete(link.sessionID)
  await forget(link.sessionID)
  relay.closing.add(link.sessionID) // a task already in flight that starts now is stopped too
  setTimeout(() => relay.closing.delete(link.sessionID), CLOSE_MS).unref()
  if (running) {
    link.stopped = true
    void relay.ctx.session.interrupt({ sessionID: link.sessionID }).catch(() => undefined)
  }
}

/** Tells the next prompt that a voice abort cut the last turn short, and echoes typed prompts to the voice window. */
async function submitted(relay, e) {
  const link = relay.links.get(e.sessionID)
  if (!link?.on) return claim(relay, e.sessionID)
  if (link.stopped) e.prompt.text = `${STOPPED}\n\n${e.prompt.text}`
  link.stopped = false
  if (e.metadata?.source !== SOURCE && e.prompt.text.trim() !== '') void call(relay, link, '/claude/typed', { text: e.prompt.text })
}

async function watch(relay, events) {
  const copy = Math.random().toString(36).slice(2, 8) // names this plugin instance in the event log
  for await (const event of events) {
    if (!relay.alive) break // unloaded: a reload's new instance owns these sessions now
    try {
      logEvent(relay, copy, event)
    } catch {} // an event too odd to describe is skipped: logging must never stop the answers
    const link = relay.links.get(event.data?.sessionID)
    if (link?.on) await observe(relay, link, event).catch(() => undefined)
    else if (relay.closing.has(event.data?.sessionID) && event.type === 'session.execution.started') {
      // the link is closed, but a task it took before closing started now: stop it at once
      void relay.ctx.session.interrupt({ sessionID: event.data.sessionID }).catch(() => undefined)
    }
  }
}

/**
 * Appends every subscribed event to event-probe.jsonl, from every plugin instance, linked or not:
 * its id, sequence and ids, so a duplicate answer can be traced to the instance and event behind it.
 * Text and native payloads are left out; only the text's length is kept.
 */
function logEvent(relay, copy, event) {
  const { text, native, input, ...data } = event.data ?? {}
  const link = relay.links.get(data.sessionID)
  const line = {
    copy, folder: relay.ctx.location?.directory,
    linked: Boolean(link?.on), type: event.type, id: event.id, durable: event.durable, data,
    chars: text?.length, keys: Object.keys(event),
  }
  writeLog(line)
}

let logging = Promise.resolve() // one write at a time, so a rotation never races an append

/**
 * Appends one line to the event log, rotating a full log to .1 (and an older .1 to .2) first. Best effort:
 * it never throws, so logging cannot stop the event loop or a relink.
 */
function writeLog(line) {
  let entry
  try {
    entry = JSON.stringify({ at: new Date().toISOString(), pid: process.pid, ...line }) + '\n'
  } catch (error) { // a value JSON cannot hold, such as a BigInt
    entry = JSON.stringify({ at: new Date().toISOString(), pid: process.pid, type: line.type, unloggable: String(error) }) + '\n'
  }
  logging = logging.then(async () => {
    const size = await stat(EVENT_LOG).then(info => info.size, () => 0)
    if (size >= EVENT_LOG_BYTES) {
      await rename(`${EVENT_LOG}.1`, `${EVENT_LOG}.2`).catch(() => undefined)
      await rename(EVENT_LOG, `${EVENT_LOG}.1`).catch(() => undefined)
    }
    await appendFile(EVENT_LOG, entry)
  }).catch(() => undefined)
}

async function observe(relay, link, { type, id, data }) {
  if (type === 'session.execution.started') Object.assign(link, { running: true, text: '', message: '', tools: [], names: new Map() })
  else if (type === 'session.text.ended') Object.assign(link, { text: data.text, message: data.assistantMessageID ?? '' })
  else if (type === 'session.tool.input.started') link.names.set(data.id, data.name)
  else if (type === 'session.tool.called') link.tools.push(`${link.names.get(data.id) ?? 'tool'} ${target(data.input)}`.trim())
  else if (type === 'session.step.ended' && data.finish === 'tool-calls') {
    const line = progress(link.text, link.tools)
    Object.assign(link, { text: '', tools: [] })
    if (line !== '') await call(relay, link, '/claude/progress', { line })
  } else if (type === 'permission.asked') {
    await call(relay, link, '/claude/waiting', { action: `${data.action} ${clip(data.resources.join(' '), TARGET_CHARS)}`.trim() })
  } else if (type === 'session.deleted') {
    await forget(link.sessionID)
    await stop(relay, link, '/claude/unlink')
  } else if (type.startsWith('session.execution.')) {
    const ending = type.split('.').at(-1)
    const answer = { succeeded: link.text.trim(), interrupted: ABORTED, failed: FAILED }[ending]
    // the same id in every plugin instance, so the bridge forwards one copy: the final text's
    // message, or the turn-ended event itself when the turn ended without one
    const answerID = (ending === 'succeeded' && link.message) || id || ''
    Object.assign(link, { running: false, text: '', message: '', tools: [] })
    if (answer) await call(relay, link, '/claude/answer', { answer, id: answerID })
  }
}

async function up(relay) {
  return fetch(`${relay.base}/claude/health`)
    .then(async reply => reply.status === 200 && (await reply.text()).includes('voice-relay'))
    .catch(() => false)
}

/** One bridge call: a POST with a body, else a long-poll GET the link can abort. Status 0 means no answer. */
async function call(relay, link, route, body) {
  const token = await readFile(TOKEN_FILE, 'utf8').then(text => text.trim(), () => undefined)
  if (token === undefined) return { status: 0, text: '' }
  const headers = { authorization: `Bearer ${token}`, 'content-type': 'application/json', 'x-claude-session': link.sessionID }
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
