# SMC-Mixer bridge

Turns an **M-VAVE SMC-Mixer** (8 faders, 8 endless knobs, 43 buttons) into a hands-on volume controller for Windows:
per app, per monitor and per browser tab, with Spotify transport buttons and a Keychron-Launcher-style web editor
at **http://127.0.0.1:47910** for remapping every control.

## Features
- **Per-target volume.** Each strip (fader + knob) controls master, the mic, an app (`Spotify.exe`), an output device,
  a window, whatever is playing on monitor N, or a single browser tab. Faders set 0-100% through a response curve;
  knobs nudge from there. Two strips on the same target share one volume.
- **Per-tab browser volume** through a small MV3 extension (Chrome, Brave, Edge, several at once). Media elements and
  Web Audio are scaled in-page; tab capture is the fallback for anything else (click the icon or Alt+Shift+V).
- **Monitor strips** follow the loudest tab or app on that screen automatically. Select overrides it with a tab you click.
- **Buttons**: mute, solo, pause per strip, Spotify previous/next/play-pause, cycle audio output, monitor brightness
  (DDC/CI), key combos, run a command, open a folder, hold-to-hibernate, double-press to close every window on a
  virtual desktop. All of it is in `smc_config.toml` and editable from the Launcher.
- **USB or Bluetooth MIDI** (auto switches), with a battery bar on Bluetooth.
- **Safe on unplug**: every app and tab the mixer touched goes back to 100% and unmuted.
- **Optional Claude integration**: an MCP server (`mcp/`) so Claude can read and change the mapping from chat, and a
  status light that blinks a mixer LED while Claude is waiting on you (`claude-mod/`), and a hold-to-talk button that
  asks the Claude desktop app a question out loud (`ask_claude`), with spoken answers, hands-free replies and repeat. With
  [VB-CABLE](https://vb-audio.com/Cable/) it listens through every microphone and passes on the one that hears you best.
- **"Hey Claude"** starts a question without a button. The wake words are recognized offline on your PC by a small
  Whisper model. Simple requests are done right away without Claude: music, volume, brightness, outputs, timers,
  reminders, scenes and Snapmural wallpapers.
- **Two double taps on Bluetooth headphones** start a question too, and only then is the headphones' microphone opened.
- **Spotify by name** (optional): songs, queue, playlists and likes through Spotify's Web API with your own app's
  Client ID, set up in the Launcher's Voice tab.

## Requirements
- Windows 10/11
- Python **3.12** with the `py` launcher (python.org installer). python-rtmidi has no 3.13 wheel yet.
- An M-VAVE SMC-Mixer in Mackie Control (DAW) mode
- Node.js only for `tools\selftest.cmd`

## Install
```
git clone https://github.com/martingomezmejia-ctrl/smc-mixer
cd smc-mixer
py -3.12 -m pip install -r requirements.txt
start_bridge.cmd
```
`start_bridge.cmd` starts the bridge hidden and opens the Launcher. The first run creates `smc_config.toml` from
`smc_config.example.toml`; your mapping lives there and is not tracked by git.

Optional:
| Script | What it does |
|---|---|
| `install_autostart.ps1` | Starts the bridge at Windows login (`-Remove` to undo) |
| `install_extension.ps1 [-Browser brave\|edge]` | Opens the extensions page so you can load `chrome-extension/` unpacked (once per browser) |
| `py -3.12 smc_whisper.py --get` | Downloads the recognizer for "Hey Claude" (about 75 MB, once) |
| `mcp\build.ps1` | Builds and installs the **SMC Mixer** Claude Desktop extension |

Find a control's name with `py -3.12 smc_bridge.py --learn` (stop the bridge first; the MIDI port is exclusive).

## Default layout
| Strip | Fader + knob |
|---|---|
| 1 | Master volume |
| 2-4 | Whatever is playing on monitors 1-3 |
| 5-7 | A browser tab picked with that strip's Select button |
| 8 | Spotify |

M = mute, S = solo, R = pause what the strip plays. Rewind / Forward / Record = Spotify previous / next / play-pause.
Up / Down = monitor brightness. Select 1 cycles the audio output. Number your monitors under `[monitors] order` if
left-to-right isn't how you count them.

## How it works
`smc_bridge.py` reads MIDI (mido + python-rtmidi, or WinRT for Bluetooth), sets Windows session volumes with pycaw,
talks to Spotify through Windows media sessions and to the browser extension over a local WebSocket (127.0.0.1:47913).
`smc_web.py` serves the Launcher and a JSON API on 127.0.0.1:47910 (localhost only, writes need an `X-SMC: 1` header).
A small watcher process restarts the bridge if it crashes. `CLAUDE.md` has the detailed design notes.

## Troubleshooting
- `tools\selftest.cmd` runs the offline checks (safe while the bridge runs).
- `py -3.12 tools\audio_diag.py` lists every app's Windows volume on every output device; `--fix chrome.exe` resets one app to 100% everywhere.
- Mixer not responding: it may be in CC mode. SHIFT + right arrow toggles DAW/CC mode (arrow lit = CC). On some units the top-right SHIFT and BT caps are swapped.
- `py -3.12 tools\probe_headphones.py` shows which touch gestures of your headphones reach Windows.
- Logs: `smc_bridge.log` and `smc_crash.log` in the repo folder.

## License
MIT
