# SMC-Mixer: notes for Claude

An M-VAVE SMC-Mixer (8 knobs, 8 faders, 43 buttons, Mackie Control mode) driving Windows audio,
Spotify and individual Chromium tabs. Runs on Windows with Python 3.12 (started through the `py` launcher: `py -3.12`, `pyw -3.12`).
Personal notes for one machine go in `CLAUDE.local.md` (git-ignored).

## Pieces
| File | What it is | After editing |
|---|---|---|
| `smc_bridge.py` | The bridge: MIDI in/out, strips, audio (pycaw), Spotify via Windows media sessions, Chrome link (ws 127.0.0.1:47913), status/state files | `POST /api/restart` (or MCP `smc_restart_bridge`) |
| `smc_web.py` | Local HTTP server for the UI + JSON API on 127.0.0.1:47910 | restart the bridge |
| `web/index.html`, `web/app.css`, `web/app.js` | The Launcher UI (Keychron Launcher style) | nothing: open pages reload themselves when `web/` changes |
| `smc_config.toml` | The user's mapping (git-ignored; created from `smc_config.example.toml` on first run). Hot-reloaded within ~1 s. The UI and MCP write it in the same layout (`dump_config` / `serialize`) | nothing |
| `chrome-extension/` | MV3 extension (same folder works in Chrome, Brave, Edge; the bridge links several browsers at once, tab ids are `<browser>:<id>` like `brave:123`): per-tab volume in page (media elements + Web Audio gain), tab-capture fallback on icon click, tab/window state to the bridge | `POST /api/extension/reload` (MCP `smc_reload_extension`) |
| `mcp/` | FastMCP server (Claude Desktop extension `.mcpb`) that calls the bridge API | toggle "SMC Mixer" off/on in Claude Desktop > Settings > Extensions; `mcp/build.ps1` only for manifest changes |

Process model: `smc_bridge.py` with no flags is a small watcher that runs the real bridge as `smc_bridge.py --child` and restarts it if it exits (exit 75 = restart request, immediate; anything else = crash, restart after 2-60 s backoff). The child's stderr and native crash dumps go to `smc_crash.log`. `--learn` runs directly. On start the watcher relaunches itself through WMI (`detach()`, flag `--detached`) so it isn't killed when whatever started it closes: processes started from the Claude app's tools or a terminal sit in a kill-on-close job (the Claude app update at 13:34 on Oct 29 killed the bridge this way). `tools/survival_test.py` checks this. Always start the bridge with `smc_bridge.py` (no flags), never `--child` directly.

Runtime files (git-ignored): `smc_crash.log`, `smc_state.json` (picked tabs), `smc_status.json` (live snapshot), `smc_bridge.log`.

## Behaviour (intended; keep it this way)
- Strip N = fader N + knob N aimed at one target. Fader sets the volume 0-100 (bottom 0, top 100) through a per-strip response curve, volume = position ** curve (default 2: halfway = 25%). Knob nudges by `step` per click from the current volume. The next fader move snaps back to the fader position.
- Volume lives per target (`Ent`: a tab, an app's sessions, or an endpoint), not per strip, so two strips on the same tab/app always share one volume. A newly appearing, untouched target takes the strip's current fader position.
- Windows keeps a separate volume and mute for each app on each output device. The bridge reads app sessions from every active output (`Audio._scan`, default output first; each session has `.dev`, `.on_default`, `.level`), so setting, resetting and releasing an app applies to all outputs, and an app that starts playing on another output gets the strip's level there within a couple of seconds. Before Nov 13 2026 it only saw the default output, which left Chrome at 0% on the monitor and laptop speakers with nothing able to undo it.
- A linked browser (extension connected) is mixed per tab only. Its own Windows volume is put back to 100% and unmuted on every output on each tick (`normalize_linked`), unless the config aims something at that exe by name. A browser still counts as linked for 20 s after its extension drops (`ChromeLink.GRACE`), so a monitor fader doesn't grab the whole browser while the extension's worker restarts. Tabs in an Incognito window, or in a profile without the extension, are invisible to the bridge: no strip controls them while that browser is linked.
- A picked tab that disappears is kept until its browser has been linked for 30 s without the tab (or the same URL) coming back, so a browser restart doesn't lose picks. Select never picks browser-internal pages or the Launcher itself.
- Targets: `master`, `mic`, `focused`, `monitor:N` (the user's monitor number: `[monitors] order` in smc_config.toml lists monitors 1, 2, 3 as "WxH" (or DISPLAYn); unlisted ones follow left to right. Not Windows' DISPLAYn, which shuffles on replug; follows the top-most audible tab/app on that monitor, else what is shown), `tab` (picked with Select), `device:<name part>`, `window:<title part>`, `strip:N`, `App.exe`.
- Select (`pick_tab`): first press wipes the strip's tab, LED on, next Chrome tab click/switch is picked, LED off. Second press while lit: idle, connected to nothing.
- M buttons default to `strip:N` (mute what the strip controls; LED = muted).
- Record = Spotify play/pause. LED off by default, on only when the button paused Spotify, off again when Spotify plays.
- Mixer unplugged, or not plugged in when the bridge starts: `release()` puts every app the mixer has ever controlled (`apps` in smc_state.json) and every Chrome tab back to 100% and unmuted, and unmutes anything it muted. Master/device levels are left alone. Each app launch is reset once, so later changes in Windows stick. On reconnect nothing changes until a fader or knob moves.
- Button layout: S row = `solo` strip N (mutes every other strip's tabs/apps, never master/devices; only undoes its own mutes). R row = `pause` strip N (pauses what the strip plays: tab via the extension, app via Windows media session, master via the global key; LED lit while paused). Other button actions: `output_cycle` (next active output device), `pick_tab` (also overrides monitor auto-detect on a monitor strip), `status_light`, `status_light_toggle` (switches the light feature on/off, flashes on toggle, saved as `light_enabled` in smc_state.json; `POST /api/light/enabled`), `brightness` (monitor +/- step %, DDC/CI), `desktop_reset` (double press closes every window on virtual desktop N, forced after `force_after` s), `keys`, `run`, `open`, and `hold = { action = "hibernate", secs = 3 }` on any button. `smc_config.example.toml` is the default layout.
- Claude status light: `POST /api/light {state: waiting|done|off}` (MCP `smc_light`). Waiting blinks at 2 Hz (software blink, the hardware has none), done is solid, pressing the button clears it. `claude-mod/` is the Claude app mod that drives it from Claude's turns (session-scoped; copy into a session's dev-mods folder).
- Rewind/Forward = Spotify previous/next only (Windows media session, not global media keys).
- Connection: `[device] connection` = auto | usb | bluetooth (top-bar switch in the Launcher, applied via config/patch). Auto = USB when the cable is in, otherwise Bluetooth MIDI through Windows' BLE MIDI driver (`smc_ble.py`, WinRT, needs winrt-Windows.Devices.Midi + .Enumeration). Volumes reset 2 s after losing the mixer in USB mode, 15 s when Bluetooth could take over.
- Battery bar: Windows' cached Bluetooth battery property (cfgmgr32). Only refreshed while the mixer is on Bluetooth, so on USB the UI shows the last reading greyed out with its time.
- Launcher config handling: `web/app.js` has its own small TOML reader/writer. It passes through anything it has no editor for (the `[monitors]` section, `hold = {...}` on a button, list values) and keeps a button's `hold` and extra settings when its normal press is edited. Before Nov 13 2026 any save from the page dropped `[monitors]` and turned `hold` into the text "[object Object]". If you add a new kind of value to the config, add it to `tools/ui_toml_test.js`.
- Extension reloads (1.2.0+): tab volumes are handed to the next run through `chrome.storage.local` (`carry`), because session storage is wiped by a reload, and already-open tabs get a fresh relay script on install. A page with no volume on record is left as it is (`hello` answers `v: null`).
- Tab capture can't be automatic: Chrome only allows it after a click on the extension icon (or Alt+Shift+V).
- LEDs (tested on an SMC-Mixer, Oct 2026): button LEDs are on/off only (note velocity 0 vs anything else; no blink value, no brightness).
  The LEDs under the knobs are fader soft-takeover indicators: sending a pitch bend for strip N makes LED N blink while the
  physical fader doesn't match that position. They can't be lit steadily on this firmware, and knob-ring CCs (0x30+) do nothing.
  The bridge leaves them off; the Launcher shows a knob LED when the strip is playing above 0%.

## API (smc_web.py)
`GET /api/status`, `GET /api/events` (SSE: status, reload), `GET|PUT /api/config`, `POST /api/config/patch {section,key,value}`,
`POST /api/volume {strip,volume}`, `POST /api/reset` (Reset volumes button: every app session and tab to 100% + unmuted, speakers unmuted, solo/pause cleared; master level untouched), `POST /api/pick {strip,tab_id|title|mode}`, `POST /api/restart`, `POST /api/extension/reload`, `GET /api/log?lines=`.
Writes need header `X-SMC: 1`; only Host 127.0.0.1/localhost:47910 is answered. API calls run on the bridge thread via `Api.call` (COM objects and MIDI live there), never touch pycaw from the HTTP thread.

## Working on it
- Tests: `tools\selftest.cmd` runs the offline checks (bridge logic in `tools/selftest.py` with a stub `ChromeLink` and fake audio sessions; the Launcher's TOML reader/writer in `tools/ui_toml_test.js`). Safe while the real bridge runs; run it after touching `smc_bridge.py` or `web/app.js` and add a check for each bug fixed. Don't open the MIDI port while the real bridge runs (WinMM ports are exclusive).
- "No sound from X": run `python tools\audio_diag.py` first. It prints every app's Windows volume on every output device (`--fix app.exe` puts one app back to 100% everywhere). `GET /api/status` shows the same per app as `sessions[].volume` (current output) and `sessions[].silent_on` (outputs where it is at 0% or muted).
- Hardware quirk seen on at least one unit: the two top-right caps are misprinted. Top (printed SHIFT) is really BT; bottom (printed BT) is really SHIFT. SHIFT + right arrow toggles DAW/CC mode (arrow lit = CC mode, bridge stops responding).

- Audio scanning (sessions every 2 s, active output devices every 30 s) runs on its own thread; COM is multi-threaded (`sys.coinit_flags = 0` before importing comtypes). Never call slow Windows enumeration on the bridge thread: it used to stall fader handling for up to 2.8 s.
- Long-running asyncio tasks must be strongly referenced (asyncio keeps only weak refs). ChromeLink._serve stores `self._task`; without it the GC destroyed the task and the bridge died (Oct 29, 'Task was destroyed but it is pending!').
