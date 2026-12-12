// The voice window: the microphone and speaker over WebRTC, the linked sessions, and the conversation.
'use strict'

const token = takeToken()
const $ = id => document.getElementById(id)
let peer = null
let mic = null

function takeToken() {
  // The token comes in the URL fragment, which is never sent to a server; keep it for this tab only.
  const given = location.hash.slice(1)
  if (given) {
    sessionStorage.setItem('token', given)
    history.replaceState(null, '', location.pathname)
  }
  return sessionStorage.getItem('token')
}

async function api(path, body) {
  const init = { headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' } }
  if (body !== undefined) Object.assign(init, { method: 'POST', body: JSON.stringify(body) })
  const reply = await fetch(path, init)
  if (!reply.ok) throw new Error(`${path} answered ${reply.status}`)
  return reply.status === 204 ? null : reply.json()
}

function status(text, bad = false) {
  $('status').textContent = text
  $('status').classList.toggle('bad', bad)
}

async function connect() {
  if (peer) return disconnect()
  $('connect').disabled = true
  status('Connecting…')
  try {
    mic = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } })
    peer = new RTCPeerConnection()
    // One audio line both ways: the microphone goes out on it and the agent's voice comes back on it. A second,
    // receive-only line would get a silent track of its own, and the speaker would end up playing that one.
    mic.getTracks().forEach(track => peer.addTrack(track, mic))
    peer.ontrack = event => {
      if (event.track.kind !== 'audio') return
      $('speaker').srcObject = new MediaStream([event.track])
      $('speaker').play().catch(() => status('Click anywhere on this page to hear the agent.', true))
    }
    peer.onconnectionstatechange = () => {
      if (peer?.connectionState === 'connected') status('Listening. Speak to your sessions.')
      if (['failed', 'closed', 'disconnected'].includes(peer?.connectionState)) disconnect('The voice link dropped. Connect again.')
    }
    await peer.setLocalDescription(await peer.createOffer())
    await gathered(peer)
    const answer = await api('/voice/offer', { sdp: peer.localDescription.sdp, type: peer.localDescription.type })
    await peer.setRemoteDescription(answer)
    $('connect').textContent = 'Disconnect'
    $('mute').disabled = false
  } catch (error) {
    disconnect(error.name === 'NotAllowedError' ? 'The browser did not allow the microphone.' : `Could not connect: ${error.message}`)
  } finally {
    $('connect').disabled = false
  }
}

function gathered(connection) {
  // Sends the offer once its network candidates are in, so one round trip sets the link up.
  if (connection.iceGatheringState === 'complete') return Promise.resolve()
  return new Promise(resolve => {
    const done = () => connection.iceGatheringState === 'complete' && resolve()
    connection.addEventListener('icegatheringstatechange', done)
    setTimeout(resolve, 2000)
  })
}

function disconnect(reason = 'Not connected.') {
  peer?.close()
  mic?.getTracks().forEach(track => track.stop())
  peer = mic = null
  $('connect').textContent = 'Connect'
  $('mute').disabled = true
  setMuted(false)
  status(reason, reason !== 'Not connected.')
}

function setMuted(muted) {
  mic?.getAudioTracks().forEach(track => { track.enabled = !muted })
  $('mute').setAttribute('aria-pressed', String(muted))
  $('mute').textContent = muted ? 'Unmute' : 'Mute'
  if (peer) status(muted ? 'Muted. The agent cannot hear you.' : 'Listening. Speak to your sessions.')
}

function render(list, items, draw, empty) {
  list.replaceChildren(...(items.length ? items.map(draw) : [Object.assign(document.createElement('li'), { className: 'empty', textContent: empty })]))
}

function sessionItem(session) {
  const item = document.createElement('li')
  const name = Object.assign(document.createElement('span'), { className: 'name', textContent: session.name, title: session.cwd })
  item.append(name)
  if (session.waiting) item.append(Object.assign(document.createElement('span'), { className: 'badge waiting', textContent: `waits for approval: ${session.waiting}` }))
  else if (session.running) item.append(Object.assign(document.createElement('span'), { className: 'badge running', textContent: 'working' }))
  else item.append(Object.assign(document.createElement('span'), { className: 'badge', textContent: 'idle' }))
  return item
}

function lineItem(line) {
  return Object.assign(document.createElement('li'), { className: line.from, textContent: line.text })
}

async function refresh() {
  try {
    const [state, talk] = await Promise.all([api('/control/state'), api('/control/conversation')])
    render($('sessions'), state.sessions, sessionItem, 'No session is linked. Run /voice-relay in an OpenCode session.')
    const drawn = $('conversation').children.length
    render($('conversation'), talk.lines, lineItem, 'Nothing said yet.')
    if (talk.lines.length !== drawn) $('conversation').lastElementChild?.scrollIntoView({ block: 'nearest' })
  } catch (error) {
    status(token ? 'The voice server does not answer. Run /voice-relay in OpenCode to start it.' : 'Open this window with /voice-relay in OpenCode.', true)
  }
}

$('connect').addEventListener('click', () => connect())
$('mute').addEventListener('click', () => setMuted($('mute').getAttribute('aria-pressed') !== 'true'))
$('settings').addEventListener('click', event => { event.preventDefault(); location.assign(`/settings#${token ?? ''}`) })
window.addEventListener('pagehide', () => disconnect())
document.addEventListener('click', () => { if ($('speaker').srcObject && $('speaker').paused) $('speaker').play().catch(() => undefined) })
/** What keeps the voice from working, checked now and then: each check asks the providers. */
async function checkProblems() {
  const { problems } = await api('/control/problems').catch(() => ({ problems: [] }))
  $('problems').hidden = problems.length === 0
  $('problems').replaceChildren(...problems.map(text => Object.assign(document.createElement('li'), { textContent: text })))
}

refresh()
setInterval(refresh, 1500)
if (token) { checkProblems(); setInterval(checkProblems, 30000) }
if (token) connect()
