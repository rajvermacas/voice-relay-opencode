// The settings page: shows the saved settings (never the key itself) and saves changes.
'use strict'

const given = location.hash.slice(1)
if (given) {
  sessionStorage.setItem('token', given)
  history.replaceState(null, '', location.pathname)
}
const token = sessionStorage.getItem('token')
const form = document.getElementById('form')
const status = document.getElementById('status')

async function api(path, body) {
  const init = { headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' } }
  if (body !== undefined) Object.assign(init, { method: 'POST', body: JSON.stringify(body) })
  const reply = await fetch(path, init)
  const data = await reply.json().catch(() => ({}))
  if (!reply.ok) throw new Error(data.detail ?? `the server answered ${reply.status}`)
  return data
}

function show(values) {
  for (const input of form.elements) {
    if (input.name && input.name in values) input.value = values[input.name]
  }
  form.elements.openrouter_api_key.value = ''
  document.getElementById('key-state').textContent = values.openrouter_api_key_set
    ? 'A key is saved. Type a new one only to replace it.'
    : 'No key is saved yet. The voice agent needs one.'
}

async function load() {
  try {
    show(await api('/control/settings'))
    status.textContent = ''
  } catch (error) {
    status.textContent = token ? `Could not load the settings: ${error.message}` : 'Open this page with /voice-relay settings in OpenCode.'
    status.classList.add('bad')
  }
}

form.addEventListener('submit', async event => {
  event.preventDefault()
  const values = Object.fromEntries(new FormData(form))
  try {
    show(await api('/control/settings', values))
    status.textContent = 'Saved.'
    status.classList.remove('bad')
  } catch (error) {
    status.textContent = `Not saved: ${error.message}`
    status.classList.add('bad')
  }
})

document.getElementById('back').addEventListener('click', event => {
  event.preventDefault()
  location.assign(`/voice#${token ?? ''}`)
})
load()
