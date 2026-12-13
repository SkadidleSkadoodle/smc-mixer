"""SMC Mixer MCP server: lets Claude see and change the SMC-Mixer setup while chatting.

It talks to the running bridge's local API (http://127.0.0.1:47910). Config edits land in
smc_config.toml and the bridge applies them immediately; open Launcher pages update live.
"""
import os, subprocess, sys, time, tomllib
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

BASE = os.environ.get("SMC_URL", "http://127.0.0.1:47910")
REPO = Path(__file__).resolve().parent.parent
# The bridge needs the Python 3.12 that has requirements.txt installed. SMC_PYTHONW = full path to its pythonw.exe;
# otherwise the Windows py launcher picks it (pyw -3.12).
PYW = os.environ.get("SMC_PYTHONW")
PYW_CMD = [PYW] if PYW else ["pyw", "-3.12"]

VOICE_HELP = """The user has a small MIDI mixer (M-VAVE SMC-Mixer) on the desk. Holding one of its buttons opens this
Claude chat, turns on the app's dictation, and sends the question when the button is let go. So:
- Messages are dictated: expect misheard words, missing punctuation and cut-off endings. Go with the likely meaning; only ask back if it really matters.
- Both buttons talk to the same chat, so earlier questions are context, but a new question may be unrelated.
- S8 (no note on the message): answer in the chat as usual. Don't call smc_speak.
- R1 (the message ends with a note saying it was asked with the speak button): write the answer in the chat AND call
  smc_speak once with a version meant for the ear: the answer first, about 2 to 5 short sentences, in the language of the
  question, no markdown, lists, code, links or symbols. Say that details are in the chat when there are more. Don't mention the note or the tool.
- A message holding nothing but a note means the microphone caught no words: say so briefly.
- The speech plays on whatever output the user is listening to. Pressing either button stops it."""

mcp = FastMCP("SMC Mixer", instructions="Controls the user's SMC-Mixer. Some chats are asked out loud through a mixer "
              "button. If a message ends with a bracketed note about the speak button, follow it:\n" + VOICE_HELP)


def call(method, path, body=None, timeout=8):
    try:
        r = httpx.request(method, BASE + path, json=body, timeout=timeout, headers={"X-SMC": "1"})
    except httpx.TransportError:
        raise RuntimeError("The SMC bridge isn't running. Call smc_start_bridge to start it.")
    try:
        j = r.json()
    except Exception:
        j = {}
    if r.status_code >= 400 or j.get("ok") is False:
        raise RuntimeError(j.get("error") or f"bridge answered HTTP {r.status_code}")
    return j


def _config():
    return tomllib.loads(call("GET", "/api/config")["text"])


def _section_for(name):
    if name.startswith("fader") and name[5:].isdigit(): return "faders"
    if name.startswith("knob") and name[4:].isdigit(): return "knobs"
    return "buttons"


@mcp.tool()
def smc_status() -> dict:
    """Live state of the mixer: what each of the 8 strips controls right now (tab title, app, monitor content,
    device), its volume and fader position, which Select buttons are waiting for a tab click, Chrome tabs that
    are playing, monitors and output devices. Volumes are 0-100, except apps_with_audio: volume there is the app's
    own level in Windows on the current output (0-1) and silent_on lists outputs where it is at 0% or muted."""
    s = call("GET", "/api/status")
    p = lambda v: None if v is None else round(v * 100)
    strips = []
    for n in sorted(s.get("strips", {}), key=int):
        x = s["strips"][n]
        strips.append({"strip": int(n), "target": x.get("target"), "controls": x.get("controls"),
                       "volume": p(x.get("volume")), "fader": p(x.get("fader")),
                       "waiting_for_tab_click": x.get("waiting"), "picked_tab": x.get("picked")})
    ch = s.get("chrome") or {}
    return {
        "mixer_port": s.get("connected"),
        "chrome_extension_connected": ch.get("connected"),
        "strips": strips,
        "chrome_tabs": [{"id": t["id"], "title": t.get("title"), "playing": t.get("audible"), "monitor": t.get("monitor"),
                         "volume": p(t.get("vol")), "how": t.get("mode")} for t in ch.get("tabs", [])],
        "monitors": [{"n": m["n"], "size": f'{m["w"]}x{m["h"]}', "primary": m.get("primary")} for m in s.get("monitors", [])],
        "output_devices": s.get("devices"),
        "apps_with_audio": s.get("sessions"),
        "launcher_url": BASE,
    }


@mcp.tool()
def smc_get_config() -> str:
    """The full smc_config.toml (what every fader, knob and button does)."""
    return call("GET", "/api/config")["text"]


@mcp.tool()
def smc_set_strip(strip: int, target: str | None = None, step_percent: float | None = None, curve: float | None = None, remove: bool = False) -> dict:
    """Point a strip (fader N + knob N, 1-8) at something. The fader sets that volume 0-100%, the knob nudges it
    by step_percent per click (default 1).
    target: "master" | "mic" | "focused" | "monitor:N" (whatever plays on monitor N; numbered by [monitors] order in the config, not Windows' DISPLAYn) | "tab" (Chrome tab
    picked with the strip's Select button) | "device:<part of output device name>" | "window:<part of a window
    or tab title>" | an app exe like "Spotify.exe". curve sets the fader response: volume = position ** curve (1 linear, 1.5 gentle, 2 audio = halfway gives 25% (default),
    3 fine low end). remove=True deletes the strip so its fader and knob are free."""
    if not 1 <= strip <= 8: raise ValueError("strip must be 1-8")
    if remove:
        return call("POST", "/api/config/patch", {"section": "strips", "key": f"strip{strip}", "value": None})["result"]
    cur = dict(_config().get("strips", {}).get(f"strip{strip}", {}))
    cur.pop("range", None)
    if target is not None: cur["target"] = target
    if step_percent is not None: cur["step"] = round(step_percent / 100, 4)
    if curve is not None: cur["curve"] = max(0.5, min(4.0, float(curve)))
    if "target" not in cur: raise ValueError("this strip has no target yet; pass target")
    cur.setdefault("step", 0.01)
    return call("POST", "/api/config/patch", {"section": "strips", "key": f"strip{strip}", "value": cur})["result"]


@mcp.tool()
def smc_set_control(name: str, settings: dict | None = None) -> dict:
    """Assign or clear one control. name is a Mackie control name: faderN/knobN (only used when strip N isn't set
    up), muteN, soloN, recN, selectN, play, stop, record, rewind, forward, bank_left, bank_right, up, down, left,
    right, f1-f8, etc. settings=None clears it. Button settings examples:
      {"action": "mute", "target": "strip:3"}            mute whatever strip 3 controls (or any target string)
      {"action": "media", "key": "next", "app": "Spotify.exe"}   keys: play_pause next previous stop
                                                          (+ vol_up vol_down vol_mute without app)
      {"action": "keys", "keys": "ctrl+shift+m"}          keyboard shortcut (win, ctrl, alt, shift, f1.., plus, minus)
      {"action": "pick_tab", "strip": 5}                  Select-style tab picking for strip 5
      {"action": "solo", "strip": 3}                      solo strip 3 (mute every other strip; press again to undo)
      {"action": "pause", "strip": 3}                     pause/resume whatever strip 3 is playing
      {"action": "output_cycle"}                          next audio output device (optional "devices": [name parts])
      {"action": "brightness", "step": 10}                monitor brightness +/- step % over DDC/CI (optional "monitors": [1, 3])
      {"action": "desktop_reset", "desktop": 1}           double press: close every window/tab on virtual desktop N (force after 2 s)
      {"action": "status_light"}                          Claude status light (pressing it clears it)
      {"action": "ask_claude", "app": "same"}             hold to talk to the Claude app, let go to send (optional "speak": true = answer out loud too; same chat always, or "chat" = new each time, "code", "current")
      {"action": "run", "cmd": "start spotify:"}          or {"action": "open", "path": "C:\\\\..."}
    Knob (no strip): {"action":"scroll","axis":"v","amount":1} | {"action":"keys","cw":"ctrl+plus","ccw":"ctrl+minus"}
      | {"action":"media","cw":"next","ccw":"previous","app":"Spotify.exe"} | {"action":"volume_step","target":"master","step":0.01}
    Fader (no strip): {"action": "volume", "target": "Discord.exe"}"""
    return call("POST", "/api/config/patch", {"section": _section_for(name), "key": name, "value": settings})["result"]


@mcp.tool()
def smc_replace_config(toml_text: str) -> dict:
    """Replace the whole smc_config.toml (it is validated first; a bad file is refused and nothing changes).
    Prefer smc_set_strip / smc_set_control for small edits."""
    return call("PUT", "/api/config", {"text": toml_text})["result"]


@mcp.tool()
def smc_set_volume(strip: int, percent: float) -> dict:
    """Set the volume of whatever strip N controls right now, 0-100, as if its fader moved there."""
    return call("POST", "/api/volume", {"strip": strip, "volume": max(0.0, min(100.0, percent)) / 100})["result"]


@mcp.tool()
def smc_pick_tab(strip: int, title_contains: str | None = None, tab_id: str | None = None, mode: str | None = None) -> dict:
    """Give a strip a Chrome tab. Match by part of the tab title or URL (playing tabs win ties), or by tab_id from
    smc_status. mode="wait" acts like pressing its Select button (next tab click picks); mode="clear" disconnects."""
    return call("POST", "/api/pick", {"strip": strip, "title": title_contains, "tab_id": tab_id, "mode": mode})["result"]


@mcp.tool()
def smc_light(state: str) -> dict:
    """Claude status light on the mixer (the button mapped to "status_light", Select 8 by default):
    "waiting" blinks it (Claude needs the user), "done" lights it (Claude finished), "off" turns it off."""
    return call("POST", "/api/light", {"state": state})["result"]


@mcp.tool()
def smc_speak(text: str) -> dict:
    """Say an answer out loud on the output the user is listening to. Use it once per question when the message ends with
    the note that it was asked with the speak button (R1), or when asked to say something out loud. text: written for the
    ear, 2 to 5 short sentences, no markdown, code or links. Returns at once while it keeps talking."""
    return call("POST", "/api/speak", {"text": text}).get("result")


@mcp.tool()
def smc_voice_help() -> str:
    """What the mixer's ask-Claude buttons are and how to answer questions that came in through them."""
    return VOICE_HELP


@mcp.tool()
def smc_next_output() -> dict:
    """Switch Windows to the next active audio output device (headphones, speakers, monitor)."""
    return call("POST", "/api/output/next", {})["result"]


@mcp.tool()
def smc_log(lines: int = 50) -> list[str]:
    """Recent lines from smc_bridge.log (connections, picked tabs, errors)."""
    return call("GET", f"/api/log?lines={int(lines)}")["lines"]


@mcp.tool()
def smc_restart_bridge() -> str:
    """Restart the bridge so changes to smc_bridge.py / smc_web.py take effect. The UI (web/) and config don't
    need a restart."""
    call("POST", "/api/restart", {})
    for _ in range(40):
        time.sleep(0.5)
        try:
            call("GET", "/api/status", timeout=2); return "Bridge restarted."
        except Exception:
            pass
    return "Restart requested, but the bridge hasn't answered yet. Check smc_log."


@mcp.tool()
def smc_reload_extension() -> str:
    """Reload the SMC Tab Volume Chrome extension so edits in chrome-extension/ take effect."""
    call("POST", "/api/extension/reload", {})
    return "Extension reloading; it reconnects to the bridge within a few seconds."


@mcp.tool()
def smc_start_bridge() -> str:
    """Start the bridge if it isn't running."""
    try:
        call("GET", "/api/status", timeout=2); return "Already running."
    except Exception:
        pass
    subprocess.Popen([*PYW_CMD, str(REPO / "smc_bridge.py")], cwd=str(REPO),
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    for _ in range(30):
        time.sleep(0.5)
        try:
            call("GET", "/api/status", timeout=2); return "Bridge started."
        except Exception:
            pass
    return "Started it, but it isn't answering yet. Check smc_bridge.log in the repo."


@mcp.tool()
def smc_project_info() -> dict:
    """Where the project lives and how to change it (for editing the bridge, UI or extension)."""
    return {
        "repo": str(REPO), "launcher_url": BASE,
        "ui_files": [str(REPO / "web" / f) for f in ("index.html", "app.css", "app.js")],
        "ui_note": "Editing anything in web/ reloads open Launcher pages automatically; no restart needed.",
        "bridge_files": [str(REPO / "smc_bridge.py"), str(REPO / "smc_web.py"), str(REPO / "smc_ask.py"), str(REPO / "smc_speak.py")],
        "bridge_note": "After editing bridge code, call smc_restart_bridge.",
        "extension": str(REPO / "chrome-extension"),
        "extension_note": "After editing the extension, call smc_reload_extension.",
        "checks": "python tools\\selftest.py = offline logic checks, safe while the bridge runs. "
                  "python tools\\audio_diag.py = every app's Windows volume on every output device (--fix app.exe resets it).",
        "docs": str(REPO / "CLAUDE.md"),
    }


if __name__ == "__main__":
    mcp.run()
