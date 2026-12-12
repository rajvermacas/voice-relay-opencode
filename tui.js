// The TUI side of the voice relay: shows the server plugin's notices as toasts, since OpenCode plugins have no
// status line. A notice says what keeps the voice from working, or that a /voice-relay linked the session.
import { NOTICES } from './server.js'

export default {
  id: 'voice-relay-opencode',
  setup(context) {
    return context.client.rpc(NOTICES).events.on('notice', ({ data }) => {
      context.ui.toast.show({ title: 'Voice relay', message: data.message, variant: data.variant, sessionID: data.sessionID, duration: 8000 })
    })
  },
}
