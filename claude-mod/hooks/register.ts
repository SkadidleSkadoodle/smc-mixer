import type { Register, EngineInterface } from 'claude-code'

// Claude app mod (session-scoped): drives the SMC-Mixer status light from Claude's turns.
// The bridge runs on your Windows PC; a cloud session reaches it through the linked-computer tools.
// Install for a session: copy this folder into the session's dev-mods folder (Claude does this on request).
const SERVER = 'remote-devices'
const LIGHT_TOOL = 'SMC_Mixer__smc_light'   // the SMC Mixer extension's tool (once it has reloaded)
// Fallback: a Desktop Commander shell tool. The plugin id is per install; change it to yours.
const SHELL_TOOL = 'plugin_8d52a3a6-3a2d-4a54-8d1d-e08585a97642_desktop-commander__start_process'

type State = 'waiting' | 'done' | 'off'

async function light($: EngineInterface, state: State): Promise<void> {
  try {
    const r = await $.mcp.call(SERVER, LIGHT_TOOL, { state })
    if (!r.isError) return
  } catch {
    // tool not loaded yet: fall through to the bridge's HTTP API
  }
  try {
    await $.mcp.call(SERVER, SHELL_TOOL, {
      command: `Invoke-RestMethod -Method Post http://127.0.0.1:47910/api/light -Headers @{'X-SMC'='1'} ` +
        `-ContentType application/json -Body '{"state":"${state}"}' | Out-Null`,
      timeout_ms: 8000,
    })
  } catch {
    // laptop asleep or not linked: the light just doesn't change
  }
}

export const register: Register = on => {
  // a new turn: Claude is working, light off
  on('turn.start', ($, e, next) => {
    if (!e.agentId) void light($, 'off')
    return next(e)
  })

  // the response is finished: solid (interrupted or failed: off)
  on('turn.complete', async ($, e, next) => {
    const done = await next(e)
    if (!e.agentId) void light($, e.reason === 'answer' ? 'done' : 'off')
    return done
  })

  // Claude asked you something and is waiting for your pick: blink until you answer
  on('tool.call', { tool: 'AskUserQuestion' }, async ($, e, next) => {
    void light($, 'waiting')
    const answered = await next(e)
    void light($, 'off')
    return answered
  })
}
