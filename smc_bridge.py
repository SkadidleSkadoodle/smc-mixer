"""SMC-Mixer bridge: maps the M-VAVE SMC-Mixer (Mackie Control mode) to Windows actions.

  pythonw smc_bridge.py          run hidden (what the Startup shortcut does)
  python  smc_bridge.py          run with console output
  python  smc_bridge.py --learn  print the name of every control you touch, no actions

Config: smc_config.toml   (hot reloaded)
State:  smc_state.json    (picked tabs, apps the mixer has set, Claude light on/off; survives restarts)
Status: smc_status.json   (live view for SMC Launcher: monitors, devices, sessions, strip levels)
Log:    smc_bridge.log

Strips: [strips] stripN = { target = "...", step = 0.01, curve = 2 }
  fader N sets the volume 0-100% (volume = position ** curve), knob N nudges it by step per click and the
  next fader move snaps back to the fader. A strip owns fader N and knob N. A strip with
  knob = { action = "brightness", step = 2 } turns knob N into a brightness knob for its monitor:N instead.
Targets: master | mic | focused | monitor:N | tab | strip:N | device:<name part> | window:<title part> | app.exe
CLAUDE.md explains how the pieces fit together.
"""
import os, sys, re, time, json, ctypes, subprocess, logging, tomllib, threading, asyncio, collections, uuid, winreg
from ctypes import wintypes
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")       # before numpy loads: its maths library otherwise starts a thread and
                                                         # reserves 30 MB for every processor core (710 MB here), all unused

import mido
sys.coinit_flags = 0          # COINIT_MULTITHREADED: audio objects usable from any thread
import comtypes
import comtypes.client
from comtypes import CLSCTX_ALL
from pycaw.pycaw import (AudioUtilities, AudioSession, IAudioEndpointVolume, IAudioSessionControl2,
                         IAudioSessionManager2)
import psutil
from pynput.keyboard import Controller as KB, Key
from pynput.mouse import Controller as Mouse

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "smc_config.toml")
EXAMPLE_CFG = os.path.join(HERE, "smc_config.example.toml")
if not os.path.exists(CFG_PATH) and os.path.exists(EXAMPLE_CFG):   # first run: start from the example mapping
    import shutil; shutil.copyfile(EXAMPLE_CFG, CFG_PATH)
STATE_PATH = os.path.join(HERE, "smc_state.json")
STATUS_PATH = os.path.join(HERE, "smc_status.json")
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(message)s",
    handlers=[logging.FileHandler(os.path.join(HERE, "smc_bridge.log"))]
    + ([logging.StreamHandler()] if sys.stdout and not os.environ.get("SMC_SUPERVISED") else []),
)
log = logging.getLogger()
clamp = lambda v: 0.0 if v < 0 else 1.0 if v > 1 else v

# ---------- Mackie Control note names ----------
NOTES = {}
for i in range(8):
    NOTES[i] = f"rec{i+1}"
    NOTES[8 + i] = f"solo{i+1}"
    NOTES[16 + i] = f"mute{i+1}"
    NOTES[24 + i] = f"select{i+1}"
    NOTES[32 + i] = f"knob{i+1}_push"
    NOTES[54 + i] = f"f{i+1}"
    NOTES[104 + i] = f"fader{i+1}_touch"
NOTES.update({
    40: "track", 41: "send", 42: "pan", 43: "plugin", 44: "eq", 45: "instrument",
    46: "bank_left", 47: "bank_right", 48: "channel_left", 49: "channel_right",
    50: "flip", 51: "global", 52: "name_value", 53: "smpte_beats",
    70: "shift", 71: "option", 72: "control", 73: "alt",
    74: "read", 75: "write", 76: "trim", 77: "touch", 78: "latch", 79: "group",
    80: "save", 81: "undo", 82: "cancel", 83: "enter", 84: "marker", 85: "nudge",
    86: "cycle", 87: "drop", 88: "replace", 89: "click", 90: "solo_global",
    91: "rewind", 92: "forward", 93: "stop", 94: "play", 95: "record",
    96: "up", 97: "down", 98: "left", 99: "right", 100: "zoom", 101: "scrub",
})
NAME_TO_NOTE = {v: k for k, v in NOTES.items()}

# ---------- screens and windows ----------
user32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi
try:
    user32.SetProcessDPIAware()
except Exception:
    pass

class MONITORINFOEX(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]

MONENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]

_exe_cache = {}
def pid_exe(pid):
    e = _exe_cache.get(pid)
    if e is None:
        try:
            e = psutil.Process(pid).name().lower()
        except Exception:
            e = ""
        if len(_exe_cache) > 2000:
            _exe_cache.clear()
        _exe_cache[pid] = e
    return e

def focused_exe():
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
    return pid_exe(pid.value) or None

class Screens:
    """Monitor list plus, per exe, the monitor of its top-most visible window."""
    def __init__(self):
        self.monitors, self.hmon_to_n, self.exe_mon, self.windows, self.top_on = [], {}, {}, [], {}
        self.rects = []      # (x, y, w, h) of each entry in self.windows, same index
        self._mt = self._wt = 0

    def refresh_monitors(self, force=False):
        if not force and time.time() - self._mt < 5:
            return
        self._mt = time.time()
        mons = []
        def cb(h, hdc, r, l):
            mi = MONITORINFOEX(); mi.cbSize = ctypes.sizeof(MONITORINFOEX)
            user32.GetMonitorInfoW(h, ctypes.byref(mi))
            m = re.search(r"DISPLAY(\d+)", mi.szDevice)
            rc = mi.rcMonitor
            mons.append({"n": int(m.group(1)) if m else len(mons) + 1, "device": mi.szDevice.replace("\\\\.\\", ""),
                         "x": rc.left, "y": rc.top, "w": rc.right - rc.left, "h": rc.bottom - rc.top,
                         "primary": bool(mi.dwFlags & 1), "_h": int(h or 0)})
            return 1
        user32.EnumDisplayMonitors(None, None, MONENUMPROC(cb), 0)
        self._renumber(mons)
        mons.sort(key=lambda m: m["n"])
        if force or [(m["n"], m["device"]) for m in mons] != [(m["n"], m["device"]) for m in self.monitors]:
            log.info("monitors: %s", ", ".join(f'{m["n"]}={m["w"]}x{m["h"]}@{m["x"]},{m["y"]}' for m in mons))
        self.monitors = mons
        self.hmon_to_n = {m["_h"]: m["n"] for m in mons}

    order = []      # [monitors] order from the config: monitor 1, 2, 3... as "WxH" (or DISPLAYn)

    def _renumber(self, mons):
        """Number monitors the way you number them, not by Windows' DISPLAYn (which shuffles on replug):
        monitors listed in [monitors] order (matched by resolution or DISPLAYn) get 1, 2, 3...; the rest
        follow left to right (then top to bottom)."""
        left = sorted(mons, key=lambda m: (m["x"] + m["w"] / 2, m["y"]))
        n, taken = 0, set()
        for want in self.order:
            w = str(want).lower().replace(" ", "").replace("×", "x")
            hit = next((m for m in left if id(m) not in taken and
                        (f'{m["w"]}x{m["h"]}' == w or m["device"].lower() == w)), None)
            n += 1
            if hit: hit["n"] = n; taken.add(id(hit))
        for m in left:
            if id(m) not in taken:
                n += 1; m["n"] = n

    def refresh_windows(self, force=False):
        if not force and time.time() - self._wt < 0.5:
            return
        self._wt = time.time()
        self.refresh_monitors()
        mons_by_exe, wins = {}, []
        def cb(hwnd, l):
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or user32.GetWindow(hwnd, 4):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n == 0:
                return True
            cloaked = ctypes.c_int(0)
            dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            if cloaked.value:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = pid_exe(pid.value)
            mon = self.hmon_to_n.get(int(user32.MonitorFromWindow(hwnd, 2) or 0))
            wins.append((buf.value, exe, mon))
            rc = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rc))
            rects.append((rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top))
            if exe and mon:
                mons_by_exe.setdefault(exe, set()).add(mon)
                top_on.setdefault((exe, mon), len(wins) - 1)   # z-order index of the exe's top window on that monitor
            return True
        top_on, rects = {}, []
        user32.EnumWindows(WNDENUMPROC(cb), 0)
        self.top_on = top_on
        # an app with windows on several monitors has one audio stream, so it can't be placed: 0 = several
        self.exe_mon = {e: (next(iter(s)) if len(s) == 1 else 0) for e, s in mons_by_exe.items()}
        self.windows, self.rects = wins, rects

screens = Screens()

# ---------- audio ----------
def _endpoint(dev):
    if hasattr(dev, "EndpointVolume"):
        return dev.EndpointVolume
    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return iface.QueryInterface(IAudioEndpointVolume)

# VB-CABLE carries the microphones to Claude (smc_mics.py): muting it or setting an app's level on it would silence them
CABLE = re.compile(r"^CABLE\b|VB-Audio", re.I)

class Audio:
    """Resolves a target string to a list of (key, kind, volume_obj). kind 'ep' = endpoint, 'app' = session.
    Scanning Windows for sessions and devices is slow (up to seconds), so it runs on its own thread and the
    fader thread only ever reads the latest lists.

    Windows keeps a separate volume and mute for every app on every output device. Sessions are therefore
    read from all active outputs, not just the default one, so an app's level is set, reset and checked on
    each of them. (Reading only the default output is how Chrome ended up at 0% on the monitor and the
    laptop speakers on Nov 13 2026 with nothing in the bridge able to see or undo it.)"""
    def __init__(self):
        self.spk = self.mic = None
        self.sessions = []          # (exe, pid, session) on every active output, default output first;
                                    # each session carries .dev (device id), .on_default and .level (volume, muted)
        self.devices = {}           # friendly name -> endpoint volume (active output devices)
        self.device_ids = {}        # friendly name -> device id
        self.default_id = None      # id of the current default output
        self._outputs = {}          # device id -> pycaw device (active outputs), for reading their app sessions
        self._rescan = False        # re-read the device list on the next scan
        self._names = {}            # device id -> friendly name
        self._wake = threading.Event()
        self._scan(full=True)       # first scan before the bridge starts handling the mixer
        threading.Thread(target=self._loop, daemon=True, name="audio-scan").start()

    def _scan(self, full=False):
        spk = mic = None
        default_id = self.default_id
        try:
            # not AudioUtilities.GetSpeakers: that reads every property of the device, 75 ms of processor time each time
            d = AudioUtilities.GetDeviceEnumerator().GetDefaultAudioEndpoint(0, 1)     # output, multimedia
            default_id = d.GetId()
            spk = _endpoint(d)
        except Exception as e: log.warning("speaker endpoint: %s", e)
        try: mic = _endpoint(AudioUtilities.GetMicrophone())
        except Exception as e: log.warning("mic endpoint: %s", e)
        if full or self._rescan or default_id != self.default_id or not self._outputs:
            if self._rescan: self._names = {}
            self._rescan = False
            devs, ids, outs = {}, {}, {}
            try:
                col = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(0, 1)    # active outputs only
                for i in range(col.GetCount()):
                    try:
                        d = col.Item(i); dev_id = d.GetId()
                        if dev_id not in self._names: self._names[dev_id] = AudioUtilities.CreateDevice(d).FriendlyName    # slow, so once
                        name = self._names[dev_id]
                        if not CABLE.search(name): devs[name], ids[name], outs[dev_id] = _endpoint(d), dev_id, d
                    except Exception:
                        pass
                self.devices, self.device_ids, self._outputs = devs, ids, outs
            except Exception as e:
                log.warning("output device list: %s", e)
        ss = []
        for dev_id, d in sorted(self._outputs.items(), key=lambda kv: kv[0] != default_id):
            try:
                # a fresh session manager every time: a kept one doesn't reliably list sessions opened later
                mgr = d.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
                en = mgr.GetSessionEnumerator()
                for i in range(en.GetCount()):
                    ctl = en.GetSession(i)
                    if ctl is None: continue
                    s = AudioSession(ctl.QueryInterface(IAudioSessionControl2))
                    try:
                        pid = s.ProcessId
                        exe = psutil.Process(pid).name().lower() if pid else ""
                    except Exception:
                        exe = ""
                    if not exe: continue
                    s.dev, s.on_default = dev_id, dev_id == default_id
                    try:
                        v = s.SimpleAudioVolume
                        s.level = (v.GetMasterVolume(), bool(v.GetMute()))
                    except Exception:
                        s.level = (None, False)
                    ss.append((exe, pid, s))
            except Exception as e:
                self._rescan = True                  # unplugged or switched off: re-read the device list next time
                log.info("an output device went away (%s), re-reading the device list", e)
        self.default_id = default_id
        self.spk, self.mic, self.sessions = spk, mic, ss

    def device_name(self, dev_id):
        return next((n for n, i in self.device_ids.items() if i == dev_id), "another output")

    def rescan(self):
        """Re-read devices and sessions now (after switching the output device)."""
        self._rescan = True
        self._wake.set()

    def _loop(self):
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        last_full = time.time()
        while True:
            self._wake.wait(2); self._wake.clear()
            try:
                full = time.time() - last_full > 30
                self._scan(full)
                if full: last_full = time.time()
            except Exception as e:
                log.warning("audio scan: %s", e)

    def refresh(self, force=False):
        """Never blocks: a forced refresh just wakes the scanner early."""
        if force: self._wake.set()

    def _apps(self, exes, active_only=False):
        out = []
        for exe, pid, s in self.sessions:
            if exe in exes and (not active_only or s.State == 1):
                out.append((f"app:{exe}:{pid}", "app", s.SimpleAudioVolume))
        return out

    def resolve(self, target):
        t = (target or "").strip()
        tl = t.lower()
        if tl == "master": return [("ep:master", "ep", self.spk)] if self.spk else []
        if tl == "mic": return [("ep:mic", "ep", self.mic)] if self.mic else []
        if tl == "focused":
            e = focused_exe(); return self._apps({e}) if e else []
        if tl.startswith("monitor:"):
            try: n = int(tl.split(":", 1)[1])
            except ValueError: return []
            screens.refresh_windows()
            exes = {e for e, m in screens.exe_mon.items() if m == n}
            return self._apps(exes, active_only=True)
        if tl.startswith("device:"):
            part = tl.split(":", 1)[1]
            return [(f"ep:{name}", "ep", v) for name, v in self.devices.items() if part and part in name.lower()]
        if tl.startswith("window:"):
            part = tl.split(":", 1)[1]
            screens.refresh_windows()
            exes = {exe for title, exe, _ in screens.windows if part and part in title.lower()}
            return self._apps(exes)
        hits = self._apps({tl})
        if not hits:
            self.refresh(force=True); hits = self._apps({tl})
        return hits

    def set(self, target, v):
        v = clamp(v); objs = self.resolve(target)
        for _, kind, o in objs:
            if kind == "ep": o.SetMasterVolumeLevelScalar(v, None)
            else: o.SetMasterVolume(v, None)
        return objs

    def get(self, target):
        objs = self.resolve(target)
        if not objs: return None
        _, kind, o = objs[0]
        return o.GetMasterVolumeLevelScalar() if kind == "ep" else o.GetMasterVolume()

    def step(self, target, d):
        cur = self.get(target)
        if cur is not None: self.set(target, cur + d)

    def get_mute(self, target):
        objs = self.resolve(target)
        return bool(objs[0][2].GetMute()) if objs else None

    def set_mute(self, target, m):
        for _, _, o in self.resolve(target): o.SetMute(int(m), None)

# ---------- keyboard / mouse ----------
kb, mouse = KB(), Mouse()
SPECIAL = {
    "ctrl": Key.ctrl, "shift": Key.shift, "alt": Key.alt, "win": Key.cmd,
    "tab": Key.tab, "enter": Key.enter, "esc": Key.esc, "space": Key.space,
    "left": Key.left, "right": Key.right, "up": Key.up, "down": Key.down,
    "home": Key.home, "end": Key.end, "pageup": Key.page_up, "pagedown": Key.page_down,
    "backspace": Key.backspace, "delete": Key.delete, "printscreen": Key.print_screen,
    "plus": "=", "minus": "-",
    **{f"f{i}": getattr(Key, f"f{i}") for i in range(1, 21)},
}
MEDIA_VK = {"next": 0xB0, "previous": 0xB1, "stop": 0xB2, "play_pause": 0xB3,
            "vol_mute": 0xAD, "vol_down": 0xAE, "vol_up": 0xAF}

def press_combo(combo):
    keys = [SPECIAL.get(k.strip().lower(), k.strip().lower()) for k in combo.split("+") if k.strip()]
    for k in keys: kb.press(k)
    for k in reversed(keys): kb.release(k)

def media(name):
    vk = MEDIA_VK[name]
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, 2, 0)

# ---------- per-app media control (Windows media sessions, e.g. Spotify only) ----------
class Smtc:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.mgr = None
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def _run(self, coro, timeout=1.5):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _manager(self):
        if self.mgr is None:
            from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
            self.mgr = await M.request_async()
        return self.mgr

    async def _pause_playing(self, skip):
        out = []
        for s in (await self._manager()).get_sessions():
            aid = s.source_app_user_model_id or ""
            if not aid or any(k in aid.lower() for k in skip): continue
            if int(s.get_playback_info().playback_status) == 4 and await s.try_pause_async(): out.append(aid)
        return out

    def pause_playing(self, skip=()):
        """Pause every app playing through Windows media controls, except names in skip. Returns their ids,
        which command(id, "play") takes to resume them."""
        self.ours = time.time()
        try: return self._run(self._pause_playing(tuple(k.lower() for k in skip)), 2.5)
        except Exception as e:
            log.warning("pausing media apps: %s", e); return []

    async def _session(self, app):
        await self._manager()
        want = app.lower().removesuffix(".exe")
        for s in self.mgr.get_sessions():
            if want in (s.source_app_user_model_id or "").lower():
                return s
        return None

    async def _cmd(self, app, key):
        s = await self._session(app)
        if not s: return False
        fn = {"play_pause": s.try_toggle_play_pause_async, "next": s.try_skip_next_async,
              "previous": s.try_skip_previous_async, "stop": s.try_stop_async,
              "pause": s.try_pause_async, "play": s.try_play_async}.get(key)
        return bool(await fn()) if fn else False

    async def _playing(self, app):
        s = await self._session(app)
        return None if not s else int(s.get_playback_info().playback_status) == 4

    async def _now(self, app):
        s = await self._session(app)
        if not s: return None
        p = await s.try_get_media_properties_async()
        return {"title": p.title, "artist": p.artist, "album": p.album_title, "playing": int(s.get_playback_info().playback_status) == 4}

    def now(self, app):
        """What app has on, as Windows knows it: title, artist, album, playing. None = nothing, or no answer."""
        try: return self._run(self._now(app))
        except Exception as e: log.debug("media now %s: %s", app, e); return None

    ours = 0.0                                               # when the bridge itself last told an app to play or pause
    def command(self, app, key):
        self.ours = time.time()
        try:
            ok = self._run(self._cmd(app, key))
            if not ok: log.info("media %s -> %s: app not playing media or refused", key, app)
            return ok
        except Exception as e:
            log.warning("media %s -> %s: %s", key, app, e); return False

    # ----- moving through a song -----
    ahead, seeking, at = 0.0, False, None                    # s still to move; a move is running; (app, position, when) of the last one

    def seek(self, app, secs):
        """Move secs forward (or back) in what app is playing. Returns at once: clicks that come in quickly are added up."""
        self.loop.call_soon_threadsafe(self._seek_add, app, secs)

    def _seek_add(self, app, secs):
        self.ahead += secs
        if not self.seeking: self.seeking = True; self._seek_task = self.loop.create_task(self._seek(app))

    @staticmethod
    def song_pos(pos, end, age, playing, move):
        """Where to go: pos is where the app was age s ago, and apps only report that now and then."""
        return max(0.0, min(pos + (age if playing else 0.0) + move, max(0.0, end - 1.0)))

    async def _seek(self, app):
        try:
            while self.ahead:
                await asyncio.sleep(0.12)
                move, self.ahead = self.ahead, 0.0
                s = await self._session(app)
                if not s or not s.get_playback_info().controls.is_playback_position_enabled: log.info("seek in %s: it isn't playing, or doesn't allow it", app); return
                t, playing, now = s.get_timeline_properties(), int(s.get_playback_info().playback_status) == 4, time.time()
                pos, when, end = t.position.total_seconds(), t.last_updated_time.timestamp(), t.end_time.total_seconds()
                # right after a move the app still reports the old place
                if self.at and self.at[0] == app and self.at[3] == end and now - self.at[2] < 2 and when < self.at[2] + 0.5: pos, when = self.at[1], self.at[2]
                to = self.song_pos(pos, end, max(0.0, now - when), playing, move)
                if not await s.try_change_playback_position_async(int(to * 10_000_000)): log.info("seek in %s: refused", app); return
                self.at = (app, to, time.time(), end)
        except Exception as e: log.warning("seek in %s: %s", app, e)
        finally: self.seeking, self.ahead = False, 0.0

    def playing(self, app):
        try: return self._run(self._playing(app), 1.0)
        except Exception: return None

smtc = Smtc()
import smc_speak                                     # reads Claude's answers out loud
import smc_ask                                       # hold-to-talk button for the Claude app
import smc_follow
import smc_wake
import smc_taps                                      # two double taps on the headphones
import smc_commands                                  # "hey Claude, pause": what the mixer does itself
import smc_spotify_api                               # Spotify's own web API, once connected
import smc_voice                                     # the Launcher's Voice tab
import smc_chirp                                     # audio cue when Claude starts / stops listening
import smc_ble                                       # Bluetooth MIDI + battery (shares the Smtc event loop)

def media_to(key, app=None):
    """app set: send to that app's media session only. app empty: global media key (whatever Windows picks)."""
    if app: smtc.command(app, key)
    else: media(key)


# ---------- Chrome extension link (ws://127.0.0.1:47913, extension origins only) ----------
CHROMIUM_NAMES = {"chrome.exe": "Chrome", "brave.exe": "Brave", "msedge.exe": "Edge", "vivaldi.exe": "Vivaldi",
                  "opera.exe": "Opera", "chromium.exe": "Chromium"}
CHROMIUM = set(CHROMIUM_NAMES)

class ChromeLink:
    """Links any number of Chromium browsers running the SMC Tab Volume extension (Chrome, Brave, Edge...).
    Each browser numbers its tabs and windows from its own counter, so every id the rest of the bridge sees is
    prefixed with the browser ("brave:123"); send() strips the prefix and routes to the right browser."""
    PORT = 47913
    GRACE = 20                       # seconds a browser still counts as linked after its extension drops

    def __init__(self, loop):
        self.loop = loop
        self.gone = {}               # exe -> when its extension last disconnected
        self._closing = set()        # close() tasks for dead links (asyncio only keeps weak references)
        self.conns = {}              # "chrome" / "brave" / ... -> {ws, exe, name, windows, got_state}
        self.windows, self.tabs = [], {}
        self.clicks = collections.deque(maxlen=64)
        self.hands = collections.deque(maxlen=64)      # (monotonic time, browser): play/pause that came from outside the page (taps.js)
        self.generation = 0          # bumps on every (re)connect so tab volumes get re-sent
        asyncio.run_coroutine_threadsafe(self._serve(), loop)

    @property
    def connected(self):
        return any(c["got_state"] for c in list(self.conns.values()))

    @property
    def live_exes(self):
        """Browsers whose extension is connected right now."""
        return {c["exe"] for c in list(self.conns.values()) if c["got_state"] and c["exe"]}

    @property
    def linked_exes(self):
        """Browsers whose audio is handled per tab (so their whole-app audio session is left alone). A browser
        whose extension dropped a moment ago still counts: the extension's worker restarts now and then, and
        a monitor fader must not grab the whole browser for those few seconds."""
        now = time.time()
        return self.live_exes | {exe for exe, t in list(self.gone.items()) if now - t < self.GRACE}

    @property
    def browser_names(self):
        return sorted(c["name"] for c in list(self.conns.values()) if c["got_state"])

    def _rebuild(self):
        wins, tabs = [], {}
        for cid, c in list(self.conns.items()):
            for w in c["windows"]:
                wid = f"{cid}:{w['id']}"
                ts = []
                for x in w.get("tabs") or []:
                    t = {**x, "id": f"{cid}:{x['id']}", "raw": x["id"], "window": wid, "conn": cid,
                         "browser": c["name"], "exe": c["exe"]}
                    tabs[t["id"]] = t; ts.append(t)
                wins.append({**w, "id": wid, "tabs": ts, "conn": cid, "exe": c["exe"]})
        self.windows, self.tabs = wins, tabs        # swapped in one go; the main thread only reads them

    @staticmethod
    def _peer_exe(ws):
        """Which program opened this connection (chrome.exe, brave.exe, ...)."""
        try:
            port = ws.remote_address[1]
            for c in psutil.net_connections(kind="tcp4"):
                if c.pid and c.laddr and c.laddr.port == port and c.raddr and c.raddr.port == ChromeLink.PORT:
                    return psutil.Process(c.pid).name().lower()
        except Exception as e:
            log.info("couldn't tell which browser connected: %s", e)
        return None

    async def _serve(self):
        self._task = asyncio.current_task()   # asyncio keeps tasks weakly; without this the GC can destroy it
        try:
            from websockets.asyncio.server import serve
        except ImportError:
            log.error("websockets package missing, Chrome tab control is off"); return

        async def handler(ws):
            origin = (ws.request.headers.get("Origin", "") if ws.request else "") or ""
            if not origin.startswith("chrome-extension://"):
                await ws.close(1008, "extension only"); return
            exe = await asyncio.get_running_loop().run_in_executor(None, self._peer_exe, ws)
            stem = (exe or "browser").removesuffix(".exe")
            for ocid, oc in list(self.conns.items()):     # an older link from the same browser that no longer
                if oc["exe"] != exe: continue             # answers (after sleep): drop it so ids stay "chrome:..."
                try: await asyncio.wait_for(await oc["ws"].ping(), 2)
                except Exception:
                    if self.conns.get(ocid) is oc:
                        del self.conns[ocid]
                        log.info("%s: dropped a dead extension link", oc["name"])
                    t = asyncio.ensure_future(oc["ws"].close())
                    self._closing.add(t); t.add_done_callback(self._closing.discard)
            cid, k = stem, 2
            while cid in self.conns: cid, k = f"{stem}{k}", k + 1     # e.g. a second Chrome profile
            c = {"ws": ws, "exe": exe, "name": CHROMIUM_NAMES.get(exe, stem.title()), "windows": [], "got_state": False}
            self.conns[cid] = c
            self.generation += 1
            log.info("%s extension connected (%s)", c["name"], origin)
            try:
                async for raw in ws:
                    try: m = json.loads(raw)
                    except Exception: continue
                    t = m.get("type")
                    if t == "state":
                        c["windows"] = m.get("windows") or []
                        c["version"] = m.get("version") or "1.0.0"
                        c["got_state"] = True
                        self._rebuild()
                    elif t == "click" and isinstance(m.get("tab"), int):
                        self.clicks.append((time.time(), f"{cid}:{m['tab']}"))
                    elif t == "hand": self.hands.append((time.monotonic(), stem))
            except Exception as e:
                log.info("%s link closed: %s", c["name"], e)
            finally:
                if c["exe"] and c["got_state"]: self.gone[c["exe"]] = time.time()
                if self.conns.get(cid) is c:
                    del self.conns[cid]
                    self._rebuild()
                    log.info("%s extension disconnected", c["name"])

        while True:                                   # if the server ever stops, bring it back
            try:
                async with serve(handler, "127.0.0.1", self.PORT, max_size=4_000_000):
                    log.info("chrome link listening on 127.0.0.1:%s", self.PORT)
                    await asyncio.Event().wait()
            except asyncio.CancelledError:
                log.warning("chrome link server was cancelled, restarting it")
            except Exception as e:
                log.error("chrome link server failed: %s", e)
            await asyncio.sleep(2)

    def send(self, m):
        """Messages naming a tab go to that tab's browser (with its own id); anything else goes to every browser."""
        m = dict(m)
        if "tab" in m:
            t = self.tabs.get(m["tab"])
            c = self.conns.get(t["conn"]) if t else None
            if not c: return
            m["tab"] = t["raw"]
            targets = [c]
        else:
            targets = list(self.conns.values())
        data = json.dumps(m)
        for c in targets:
            asyncio.run_coroutine_threadsafe(c["ws"].send(data), self.loop)

    def window_monitors(self):
        """Browser window id -> (monitor, z-order index), by matching each window's active tab title to the
        real window title ("<tab title> - Google Chrome", "<tab title> - Brave", ...). Two windows can show
        tabs with the same title (two Sportsnet games), so every title match is also scored by how close the
        extension's window bounds are to the real window's rectangle, and the closest pairs win. Chrome's
        bounds are in its own DIPs (on one test setup the bridge's numbers x 0.8), so the scale that fits best
        is found first. Before Nov 23 2026 the first title match won, which swapped the two windows' monitors."""
        real = [(i, t, exe, mon) for i, (t, exe, mon) in enumerate(screens.windows) if exe in CHROMIUM and mon]
        rects = screens.rects
        pairs = []                      # (extension bounds or None, real rect or None, z index, window id, monitor)
        for w in self.windows:
            if w.get("state") == "minimized": continue
            act = next((x for x in w.get("tabs", []) if x.get("active")), None)
            title = ((act or {}).get("title") or "").strip()
            if not title: continue
            try: b = (int(w["left"]), int(w["top"]), int(w["width"]), int(w["height"]))
            except (KeyError, TypeError, ValueError): b = None
            for i, t, exe, mon in real:
                if (not w.get("exe") or exe == w["exe"]) and t.startswith(title[:80]):
                    pairs.append((b, rects[i] if i < len(rects) else None, i, w["id"], mon))
        scales = {round(b[2] / r[2], 3) for b, r, *_ in pairs if b and r and r[2] > 0} | {1.0}
        best = None
        for sc in sorted(scales):
            out, costs = self._assign(pairs, sc)
            key = (sum(min(c, 1e6) for c in costs.values()), sc)
            if best is None or key < best[0]: best = (key, out, costs, sc)
        _, out, costs, sc = best or (None, {}, {}, 1.0)
        sig = sorted((wid, m[0]) for wid, m in out.items())
        if sig != getattr(self, "_wm_sig", None):         # log only when the placement changes
            self._wm_sig = sig
            log.info("browser windows on monitors (scale %g): %s", sc, ", ".join(
                f"{wid}=M{m[0]} (off by {costs[wid]:g}px)" if costs[wid] < 1e9 else f"{wid}=M{m[0]} (title only)"
                for wid, m in sorted(out.items())))
        return out

    @staticmethod
    def _assign(pairs, sc):
        """Closest-first pairing of extension windows to real windows, with real rects scaled by sc.
        Cost = summed gap in x, y, width, height; unknown bounds = 1e9 (falls back to z-order like before)."""
        def cost(b, r):
            if not b or not r: return 1e9
            return round(sum(abs(a - c * sc) for a, c in zip(b, r)))
        out, used, costs = {}, set(), {}
        for c, i, wid, mon in sorted(((cost(b, r), i, wid, mon) for b, r, i, wid, mon in pairs), key=lambda p: (p[0], p[1])):
            if i in used or wid in out: continue
            out[wid] = (mon, i); used.add(i); costs[wid] = c
        return out, costs

# ---------- shared volume targets ----------
class Ent:
    """One thing that has a volume: an endpoint (ep), an app's audio sessions (app) or a Chrome tab (tab).
    Every strip aimed at the same thing shares this object, so their knobs and faders move one volume."""
    def __init__(self, key, kind, ref, label):
        self.key, self.kind, self.ref, self.label = key, kind, ref, label
        self.vol = None          # current volume 0..1 (None until we can read it)
        self.touched = False     # moved by a fader or knob since it appeared
        self.sig = None

class Strip:
    def __init__(self, n):
        self.n, self.target = n, None
        self.picked, self.waiting, self.wait_since = None, False, 0.0
        self.last_fader, self.keys = None, ()
        self.missing_t = 0.0             # when the picked tab was first found missing

def _atomic_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)

# ---------- config writer ----------
CFG_HEADER = """# SMC-Mixer mapping. Edited by SMC Launcher / Claude; the bridge reloads it within a second of saving.
# Control names: python smc_bridge.py --learn (stop the bridge first).
# targets: "master", "mic", "focused", "monitor:N", "device:<name part>", "window:<title part>", "tab", "strip:N", or "App.exe"
# strips: fader N sets the volume 0-100%, knob N nudges it by step per click; moving the fader snaps back to it
# "tab" strips control the Chrome tab picked with their Select button
"""

def _tv(v):
    if isinstance(v, bool): return "true" if v else "false"
    if isinstance(v, (int, float)): return repr(round(v, 4)) if isinstance(v, float) else str(v)
    if isinstance(v, dict): return _inline(v)
    if isinstance(v, list): return "[" + ", ".join(_tv(x) for x in v) + "]"
    return json.dumps(str(v))          # JSON string escapes are valid TOML basic strings

def _inline(d):
    keys = (["action"] if "action" in d else []) + [k for k in d if k != "action"]
    return "{ " + ", ".join(f"{k} = {_tv(d[k])}" for k in keys if d[k] is not None) + " }"

def _natural(k):
    m = re.match(r"(.*?)(\d+)$", k)
    return (m.group(1), int(m.group(2))) if m else (k, -1)

def dump_config(cfg):
    out = [CFG_HEADER.rstrip(), ""]
    order = ["device", "strips", "faders", "knobs", "buttons"] + sorted(k for k in cfg if k not in ("device", "strips", "faders", "knobs", "buttons"))
    for sec in order:
        body = cfg.get(sec, {})
        if not isinstance(body, dict): continue
        out.append(f"[{sec}]")
        for k in sorted(body, key=_natural):
            v = body[k]
            out.append(f"{k} = {_inline(v) if isinstance(v, dict) else _tv(v)}")
        out.append("")
    return "\n".join(out)

# ---------- monitor brightness (DDC/CI) ----------
class PHYSICAL_MONITOR(ctypes.Structure):
    _fields_ = [("hPhysicalMonitor", wintypes.HANDLE), ("szPhysicalMonitorDescription", wintypes.WCHAR * 128)]

class Brightness:
    """Monitor brightness over DDC/CI (VCP 0x10), on a worker thread since each DDC call takes 50-100 ms.
    Presses that arrive while it's busy are added up and applied in one go. pct = {monitor n: percent},
    re-read every 30 s so changes made with the monitor's own buttons show up in the Launcher."""
    POLL = 30
    def __init__(self):
        self.dx = ctypes.windll.dxva2
        self.pct = {}                       # monitor number -> brightness %
        self.pending = {(): 0}              # monitors key -> summed step (starts with one read of every monitor)
        self.on_change = None
        self.has_wmi = None                 # None = not checked yet, then True/False (laptop panel brightness)
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.wake.set()
        threading.Thread(target=self._loop, daemon=True, name="brightness").start()

    def step(self, delta, monitors=None):
        key = tuple(monitors) if monitors else ()
        with self.lock:
            self.pending[key] = self.pending.get(key, 0) + delta
        self.wake.set()

    def _physical(self, hmon):
        n = wintypes.DWORD()
        if not self.dx.GetNumberOfPhysicalMonitorsFromHMONITOR(wintypes.HMONITOR(hmon), ctypes.byref(n)) or not n.value:
            return []
        arr = (PHYSICAL_MONITOR * n.value)()
        if not self.dx.GetPhysicalMonitorsFromHMONITOR(wintypes.HMONITOR(hmon), n.value, arr):
            return []
        return list(arr)

    def _wmi(self, delta):
        """Built-in laptop panels don't speak DDC/CI; Windows exposes them through WMI instead."""
        ps = ("$b=Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop|Select -First 1;"
              "$v=[int]$b.CurrentBrightness;")
        if delta:
            ps += (f"$v=[Math]::Max(0,[Math]::Min(100,$v+({int(delta)})));"
                   "Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods|Select -First 1|"
                   "Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{Timeout=0;Brightness=[byte]$v}|Out-Null;")
        ps += "$v"
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                               text=True, timeout=8, creationflags=0x08000000)
            return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None
        except Exception:
            return None

    def _apply(self, key, delta):
        """delta 0 = just read the levels."""
        screens.refresh_monitors()
        mons = [m for m in screens.monitors if not key or m["n"] in key]
        done, pct = [], dict(self.pct)
        for m in mons:
            phys = self._physical(m["_h"])
            try:
                vals = []
                for p in phys:
                    cur, mx = wintypes.DWORD(), wintypes.DWORD()   # read every time: the monitor's own buttons may have changed it
                    if not self.dx.GetVCPFeatureAndVCPFeatureReply(p.hPhysicalMonitor, 0x10, None,
                                                                   ctypes.byref(cur), ctypes.byref(mx)):
                        continue
                    c, x = cur.value, mx.value or 100
                    if delta:
                        new = max(0, min(x, c + round(delta * x / 100)))
                        if self.dx.SetVCPFeature(p.hPhysicalMonitor, 0x10, new): c = new
                        else: log.info("brightness: monitor %s refused the change", m["n"])
                    vals.append(round(c * 100 / x))
                if not vals and self.has_wmi is not False:      # no DDC/CI: try the built-in panel
                    v = self._wmi(delta)
                    self.has_wmi = v is not None
                    if v is not None: vals.append(v)
                if vals:
                    pct[m["n"]] = round(sum(vals) / len(vals))
                    done.append(f'{m["n"]}={pct[m["n"]]}%')
                else:
                    pct.pop(m["n"], None)
            finally:
                if phys:
                    self.dx.DestroyPhysicalMonitors(len(phys), (PHYSICAL_MONITOR * len(phys))(*phys))
        if not key:                                          # forget monitors that are gone
            pct = {n: v for n, v in pct.items() if any(m["n"] == n for m in screens.monitors)}
        if delta and done: log.info("brightness %+d: %s", delta, ", ".join(done))
        if pct != self.pct:
            self.pct = pct
            if self.on_change: self.on_change()

    def _loop(self):
        while True:
            woke = self.wake.wait(self.POLL)
            self.wake.clear()
            with self.lock:
                jobs, self.pending = self.pending, {}
            if not woke and not jobs: jobs = {(): 0}
            for key, delta in jobs.items():
                try: self._apply(key, delta)
                except Exception as e: log.error("brightness: %s", e)

brightness = Brightness()

# ---------- desktop reset: close every window on one virtual desktop ----------
from comtypes import GUID, IUnknown, COMMETHOD, HRESULT

class IVirtualDesktopManager(IUnknown):
    _iid_ = GUID("{a5cd92ff-29be-454c-8d04-d82879fb3f1b}")
    _methods_ = [
        COMMETHOD([], HRESULT, "IsWindowOnCurrentVirtualDesktop", (["in"], wintypes.HWND, "hwnd"), (["out"], ctypes.POINTER(wintypes.BOOL), "on")),
        COMMETHOD([], HRESULT, "GetWindowDesktopId", (["in"], wintypes.HWND, "hwnd"), (["out"], ctypes.POINTER(GUID), "desk")),
        COMMETHOD([], HRESULT, "MoveWindowToDesktop", (["in"], wintypes.HWND, "hwnd"), (["in"], ctypes.POINTER(GUID), "desk")),
    ]
CLSID_VirtualDesktopManager = GUID("{aa509086-5ca9-4c25-8f95-589d3c07b48a}")

class DesktopReset:
    """Closes every app window and browser tab on virtual desktop N: a normal close first, then a forced kill
    of whatever is still there after `force_after` seconds. Processes that also have windows on another
    desktop (Chrome, Discord, Explorer...) only lose their windows here, never the whole process."""
    SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow"}
    NEVER_KILL = {"explorer.exe", "applicationframehost.exe", "textinputhost.exe", "shellexperiencehost.exe",
                  "startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe", "lockapp.exe", "dwm.exe",
                  "python.exe", "pythonw.exe", "py.exe", "conhost.exe", "windowsterminal.exe", "openconsole.exe"} | CHROMIUM
    KEEP_EXES = {"spotify.exe"}
    KEEP_URLS = ("http://127.0.0.1:47910", "http://localhost:47910")

    def __init__(self, link):
        self.link, self.busy = link, False

    @staticmethod
    def desktop_ids():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops") as k:
                raw, _ = winreg.QueryValueEx(k, "VirtualDesktopIDs")
            return [str(uuid.UUID(bytes_le=bytes(raw[i:i + 16]))) for i in range(0, len(raw) - 15, 16)]
        except OSError:
            return []

    def windows_on(self, mgr, desk):
        """[(hwnd, title, pid, exe)] of real app windows on the desktop with id `desk` (None = any desktop)."""
        out, own = [], os.getpid()
        def cb(hwnd, l):
            try:
                if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, 4): return True
                if user32.GetWindowLongW(hwnd, -20) & 0x80: return True            # tool window
                n = user32.GetWindowTextLengthW(hwnd)
                if not n: return True
                cls = ctypes.create_unicode_buffer(256); user32.GetClassNameW(hwnd, cls, 256)
                if cls.value in self.SHELL_CLASSES: return True
                pid = wintypes.DWORD(); user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == own: return True
                try: d = str(mgr.GetWindowDesktopId(hwnd)).strip("{}").lower()
                except Exception: return True
                if d == "00000000-0000-0000-0000-000000000000": return True     # not on any desktop (ghost/pinned)
                buf = ctypes.create_unicode_buffer(n + 1); user32.GetWindowTextW(hwnd, buf, n + 1)
                out.append((hwnd, buf.value, pid.value, pid_exe(pid.value), d))
            except Exception:
                pass
            return True
        user32.EnumWindows(WNDENUMPROC(cb), 0)
        return [(h, t, p, e) for h, t, p, e, d in out if desk is None or d == desk], out

    def run(self, desktop=1, force_after=2.0, dry=False):
        if self.busy: return
        self.busy = True
        threading.Thread(target=self._run, args=(desktop, force_after, dry), daemon=True, name="desktop-reset").start()

    def _run(self, desktop, force_after, dry=False):
        comtypes.CoInitialize()
        try:
            ids = self.desktop_ids()
            mgr = comtypes.client.CreateObject(CLSID_VirtualDesktopManager, interface=IVirtualDesktopManager)
            if ids:
                if desktop > len(ids):
                    log.info("desktop reset: there is no desktop %s", desktop); return
                desk = ids[desktop - 1].lower()
            elif desktop == 1:
                desk = None                                          # only one desktop has ever existed
            else:
                log.info("desktop reset: can't find the desktop list"); return
            wins, _ = self.windows_on(mgr, desk)
            if dry:
                log.info("desktop %s reset (dry run), would close: %s", desktop,
                         "; ".join(f"{exe}: {t[:60]}" for h, t, p, exe in wins if exe not in self.KEEP_EXES) or "nothing")
                return
            # browsers: close the tabs of their windows here (keeping the Launcher); unmatched windows get WM_CLOSE
            keep_hwnds, closed_tabs = set(), 0
            bwins = list(self.link.windows) if self.link.connected else []
            for h, title, pid, exe in wins:
                if exe not in CHROMIUM: continue
                w = next((w for w in bwins if (not w.get("exe") or w["exe"] == exe) and any(
                          x.get("active") and (x.get("title") or "").strip() and title.startswith((x.get("title") or "").strip()[:80])
                          for x in w.get("tabs", []))), None)
                if not w: continue
                bwins.remove(w)
                tabs = w.get("tabs", [])
                kept = [t for t in tabs if (t.get("url") or "").startswith(self.KEEP_URLS)]
                for t in tabs:
                    if t not in kept:
                        self.link.send({"type": "close_tab", "tab": t["id"]}); closed_tabs += 1
                if kept: keep_hwnds.add(h)
            closed = 0
            for h, title, pid, exe in wins:
                if h in keep_hwnds or exe in self.KEEP_EXES: continue
                user32.PostMessageW(h, 0x0010, 0, 0)                     # WM_CLOSE
                closed += 1
            log.info("desktop %s reset: %d windows, %d tabs", desktop, closed, closed_tabs)
            time.sleep(force_after)
            left, every = self.windows_on(mgr, desk)
            left = [w for w in left if w[0] not in keep_hwnds and w[3] not in self.KEEP_EXES]
            first = {p: e for h, t, p, e in wins if h not in keep_hwnds and e not in self.KEEP_EXES}
            killed, spared = [], []
            for pid in set(first) | {w[2] for w in left}:      # also apps that hid to the tray instead of closing
                if not psutil.pid_exists(pid): continue
                exe = first.get(pid) or next(w[3] for w in left if w[2] == pid)
                elsewhere = any(d != desk for _, _, p, _, d in every if p == pid) if desk else False
                if exe in self.NEVER_KILL or elsewhere:
                    if not any(w[2] == pid for w in left): continue  # its desktop windows did close
                    for h, title, p, e in left:                     # still try to get the window itself closed
                        if p == pid: user32.PostMessageW(h, 0x0010, 0, 0)
                    spared.append(exe); continue
                try: psutil.Process(pid).kill(); killed.append(exe)
                except Exception as e: log.info("desktop reset: couldn't end %s: %s", exe, e)
            if killed or spared:
                log.info("desktop reset: ended %s%s", ", ".join(killed) or "nothing",
                         f"; left running (windows on other desktops or system): {', '.join(sorted(set(spared)))}" if spared else "")
        except Exception as e:
            log.error("desktop reset failed: %s", e)
        finally:
            self.busy = False
            comtypes.CoUninitialize()

class WakeCommand:
    """What smc_wake asks after the wake words; runs on its thread."""
    def __init__(self, b): self.b = b
    def __eq__(self, o): return isinstance(o, WakeCommand)
    def hint(self): return self.b.quick.hint()
    def __call__(self, text, over):
        q = self.b.quick
        if not text:
            log.info("hey Claude: nothing was said after it")
            try: self.b.api.call(self.b.end_early)
            except Exception as e: log.warning("hey Claude, turning the sound back up: %s", e)
            smc_chirp.play("cancel"); return "done"
        cmd = q.parse(text)
        if cmd and over:
            try: self.b.api.call(lambda: (self.b.end_early(), q.run(cmd)))
            except Exception as e: log.warning("quick command %s: %s", cmd[0], e); smc_chirp.play("error")
            return "done"
        return "more" if cmd or smc_commands.could(text, q.scenes()) else "ask"

# ---------- bridge ----------
def share_ask(cfg):
    """[voice] holds the settings of every ask_claude button ("hey Claude" and replies borrow them too). A button only
    needs its own app; anything else set on a button itself wins for that button."""
    for a in (cfg.get("buttons") or {}).values():
        if isinstance(a, dict) and a.get("action") == "ask_claude":
            for k, v in (cfg.get("voice") or {}).items():
                if v != "" and k not in ("action", "hold"): a.setdefault(k, v)

class Bridge:
    def __init__(self, learn=False):
        self.learn = learn
        self.audio = Audio()
        self.link = ChromeLink(smtc.loop)
        self.cfg, self.cfg_mtime = {}, 0
        self.inp = self.out = None
        self.leds, self.paused_by_btn = {}, {}
        self.via, self.lost_t = None, None                 # "usb" / "bluetooth"; when the mixer went missing
        self.ble = smc_ble.BleLink(smtc.loop)
        self.batt = smc_ble.BatteryLog(os.path.join(HERE, "battery_log.csv"))
        self._zombies = []                                   # USB ports whose device vanished (never closed, see close_ports)
        self.strips, self.ents = {}, {}
        self.state_dirty, self.state_t = False, 0
        self.wake, self.wake_cfg, self.woke = None, {}, False # "hey Claude": listener, its settings; it started this question
        self.last_status = None
        self.status_snapshot, self.status_due, self.status_t = None, False, 0
        self.restart_pending = False
        self.log, self.CFG_PATH = log, CFG_PATH
        import smc_web
        self.api = smc_web.Api(self, HERE)
        if not learn: self.api.start()
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                saved = json.load(f)
        except Exception:
            saved = {}
        self.saved_picked = {int(k): v for k, v in saved.get("picked", {}).items()}
        self.quick, self.voice = smc_commands.Quick(self, brightness, smtc, saved.get("timers") or [], smc_spotify_api.Spotify(local=lambda: smtc.now("Spotify.exe"))), smc_voice.Voice(self)
        self.wake_enabled, self.wake_mode = bool(saved.get("wake_enabled", False)), saved.get("wake_mode")   # see start_wake
        self.light_enabled = bool(saved.get("light_enabled", True))   # the Claude light feature, switched by a button
        self.toggle_anim = None                              # (start time, pattern) flashed on the toggle button
        self.anims = {}                                      # note -> (start time, pattern): feedback flashes
        self.controlled_apps = set(saved.get("apps", []))   # exes the mixer has ever set (reset when it's unplugged)
        self.released, self.reset_pids, self.tabs_reset_gen = False, set(), None
        self.muted_eps, self.muted_tabs = set(), set()
        self.soloed, self.solo_muted = set(), set()          # soloed strip numbers; entity keys solo muted
        self.paused, self.paused_t = {}, {}                  # strip -> entity keys its R button paused
        self.light, self.light_t, self.light_on = "off", 0.0, False   # Claude status light: off|waiting|done
        self.load_cfg()
        brightness.on_change = lambda: setattr(self, "status_due", True)
        self.desk_reset, self.reset_armed, self.reset_note = DesktopReset(self.link), 0, None
        self.holds = {}                                       # note -> pending press-and-hold timer
        self.ask = smc_ask.AskClaude(smc_ask.Windows(pid_exe))   # hold a button, ask Claude out loud
        c = saved.get("ask_chat")
        if isinstance(c, dict) and smc_ask.CHAT_ID.fullmatch(str(c.get("id"))): self.ask.chat = c
        self.ask.follow_code = bool(saved.get("ask_follow_code"))     # R7 keeps following a Code session after a restart
        if isinstance(saved.get("ask_sent_new"), (int, float)): self.ask.sent_new = float(saved["ask_sent_new"])
        self.ask.on_chat = lambda: setattr(self, "state_dirty", True)
        self.ask.desk.on_mic = lambda: setattr(self, "state_dirty", True)
        mb = saved.get("mic_back")
        if isinstance(mb, dict) and mb.get("to") and isinstance(mb.get("was"), dict):      # died mid-question on the headphones' mic
            self.ask.desk.swapped = mb; self.ask.desk.mic_back()
        self.ask_quiet_on = True                              # this question mutes the speakers while it listens
        self.ask_quiet_done, self.ask_learn_t = False, 0
        self.ask_chirp, self.ask_heard = True, False          # play a cue when listening starts / stops
        self.ask_pause, self.ask_paused = True, None          # pause non-live media while listening; what was paused
        self.ask_quiet_at, self.ask_stop_chirp_at = 0.0, 0.0  # mute after the start cue; stop cue after unmuting
        self.ask_level, self.ask_end_t, self.duck_until = None, 0.0, 0.0   # headphones' normal volume; when listening last ended; turn them up then
        self.ask_hp, self.cue_was, self.ask_cue_at = False, None, 0.0      # sound is on headphones; their volume before a cue; start cue due
        k = saved.get("ask_keep")                            # % of the volume that stays while you talk, set with a knob; None = the buttons' settings
        self.ask_keep, self.preview_until = k if isinstance(k, (int, float)) else None, 0.0
        self.early_go, self.early_at, self.early_until = None, 0.0, 0.0      # after "hey Claude": settings to turn the sound down with, when, and until when
        self.ask_duck = 0                                     # how much quieter headphones get while Claude listens (0-1)
        self.ask_speaker_vol = 0                              # part of their volume speakers keep while Claude listens (0 = mute)
        self.ducked = {k: v for k, v in (saved.get("ducked") or {}).items() if isinstance(v, list) and len(v) == 2}   # name -> [level before, level set]
        self.quieted = set(saved.get("quieted", []))         # outputs muted for a question, to be unmuted again
        self.speaker = smc_speak.Speaker()
        self.speaker.hold = lambda: self.asking() or time.time() < self.speak_after
        self.hp_ok, self.hp_used, self.hp_last, self.hp_look, self.hp_normal = False, time.time(), 0.0, 0.0, {}     # see drive_hp
        self.taps_q, self.touched_t = None, 0.0
        self.cue_go, self.cue_back = None, 0.0                # see drive_cue
        self.taps = None if self.learn else smc_taps.Watch(smtc, self.taps_go, lambda: time.time() - max(self.touched_t, smtc.ours), self.tap_hands)
        self.speak_after = 0.0                                # headphones need a moment to leave call mode
        self.last_answer = str(saved.get("last_answer") or "")    # for the repeat_answer button
        self.follow_go = None                                 # a voice answered: start a question with these microphones
        self.follow, self.ask_drop_at = None, 0.0             # hands-free follow-up (trial); cancel cue due
        self.ask_t0, self.ask_last = float("inf"), None       # when the ask button was last pressed; (its note, app) or None
        th = saved.get("think")                              # the sent question Claude is thinking about, see think_start
        self.think = th if isinstance(th, dict) and {"note", "app", "t", "code", "wait", "queued"} <= set(th) else None
        # the last spoken question went to Claude Code; its answer was read out loud. Saved, so a restart in the
        # middle of a question (Claude working on the bridge itself) doesn't forget it was a spoken one
        self.voice_code, self.voice_done = bool(saved.get("voice_code", True)), bool(saved.get("voice_done", False))
        self.voice_end = 0.0                                  # when a spoken question's "done" was last ignored
        self.ask_unmuted = None                               # the mic was muted before the question: mute it again after
        self._norm_log = {}                                   # exe -> last time its Windows level was put back

    def load_cfg(self):
        try:
            m = os.path.getmtime(CFG_PATH)
            if m == self.cfg_mtime: return
            with open(CFG_PATH, "rb") as f:
                self.cfg = tomllib.load(f)
            self.cfg_mtime = m
            share_ask(self.cfg)
            order = list((self.cfg.get("monitors") or {}).get("order") or [])
            if order != Screens.order:
                Screens.order = order
                screens.refresh_monitors(force=True)
            lit = [n for n, on in self.leds.items() if on]
            self.leds = {}
            for note in lit:                              # a button taken out of the config must not stay lit
                if NOTES.get(note) not in self.cfg.get("buttons", {}): self.led(note, False)
            log.info("config loaded")
        except Exception as e:
            log.error("config error, keeping previous: %s", e)
            try: self.cfg_mtime = os.path.getmtime(CFG_PATH)
            except Exception: pass

    # ----- entities -----
    def ent(self, key, kind, ref, label):
        e = self.ents.get(key)
        if e is None:
            e = self.ents[key] = Ent(key, kind, ref, label)
        e.ref, e.label = ref, label
        if e.vol is None:
            e.vol = self.ent_get(e)               # None = pick up the app's own level once it shows up
        return e

    def app_ent(self, exe): return self.ent(f"app:{exe}", "app", exe, exe.removesuffix(".exe"))
    def tab_ent(self, t): return self.ent(f"tab:{t['id']}", "tab", t["id"], t.get("title") or "Chrome tab")

    def _sessions(self, exe): return [s for x, pid, s in self.audio.sessions if x == exe]

    def ent_get(self, e):
        try:
            if e.kind == "ep": return e.ref.GetMasterVolumeLevelScalar()
            if e.kind == "app":
                ss = self._sessions(e.ref)
                return ss[0].SimpleAudioVolume.GetMasterVolume() if ss else None
            if e.kind == "tab":
                t = self.link.tabs.get(e.ref)
                return float(t.get("vol", 1)) if t else None
        except Exception:
            return None

    def ent_sig(self, e):
        if e.kind == "app":                    # a new process, or the app opening a stream on another output
            return tuple(sorted((pid, s.dev) for x, pid, s in self.audio.sessions if x == e.ref))
        if e.kind == "tab": return self.link.generation
        return "ep"

    def ent_apply(self, e):
        if e.vol is None: return
        v = clamp(e.vol)
        if e.kind == "ep":
            e.ref.SetMasterVolumeLevelScalar(v, None)
        elif e.kind == "app":
            self.note_app(e.ref)
            for s in self._sessions(e.ref): s.SimpleAudioVolume.SetMasterVolume(v, None)
        elif e.kind == "tab":
            self.link.send({"type": "set", "tab": e.ref, "v": round(v, 4)})
        e.sig = self.ent_sig(e)

    def ent_mute_get(self, e):
        try:
            if e.kind == "ep": return bool(e.ref.GetMute())
            if e.kind == "app":
                ss = self._sessions(e.ref)
                return bool(ss[0].SimpleAudioVolume.GetMute()) if ss else None
            if e.kind == "tab":
                t = self.link.tabs.get(e.ref)
                return bool(t.get("muted")) if t else None
        except Exception:
            return None

    def ent_mute_set(self, e, m):
        if e.kind == "ep":
            e.ref.SetMute(int(m), None)
            (self.muted_eps.add if m else self.muted_eps.discard)(e.key)
        elif e.kind == "app":
            self.note_app(e.ref)
            for s in self._sessions(e.ref): s.SimpleAudioVolume.SetMute(int(m), None)
        elif e.kind == "tab":
            self.link.send({"type": "mute", "tab": e.ref, "muted": bool(m)})
            (self.muted_tabs.add if m else self.muted_tabs.discard)(e.ref)

    # ----- mixer unplugged (or not plugged in yet): hand volume back to Windows -----
    def note_app(self, exe):
        if exe and exe not in self.controlled_apps:
            self.controlled_apps.add(exe); self.state_dirty = True

    def release(self, why):
        """Apps and Chrome tabs the mixer controls go back to 100% and unmuted; anything the mixer muted is
        unmuted. Master and output device levels are left alone so speakers never jump to full volume."""
        if self.released: return
        self.released, self.reset_pids, self.tabs_reset_gen = True, set(), None
        log.info("mixer %s: resetting app and tab volumes to default", why)
        for e in list(self.ents.values()):
            if e.kind == "ep" and e.key in self.muted_eps:
                try: e.ref.SetMute(0, None)
                except Exception: pass
        self.muted_eps.clear()
        for e in self.ents.values():                     # forget fader/knob levels; a reconnect starts fresh
            e.vol, e.touched, e.sig = None, False, None
        for st in self.strips.values():
            st.last_fader = None
        self.paused_by_btn = {}
        self.soloed.clear(); self.solo_muted.clear(); self.paused.clear()
        self.release_tick()
        self.status_due = True

    def reset_all(self, why="reset button"):
        """Reset volumes (Launcher button, works with or without the mixer plugged in): every app session and
        every Chrome tab back to 100% and unmuted, speakers unmuted, anything the mixer muted unmuted, solo
        and pauses cleared. Master level is left where it is so the speakers never jump to full volume."""
        apps, tabs = set(), 0
        try:
            if self.audio.spk: self.audio.spk.SetMute(0, None)
        except Exception as ex: log.warning("reset: unmute speakers: %s", ex)
        for e in list(self.ents.values()):
            if e.kind == "ep" and (e.key in self.muted_eps or e.key != "ep:mic"):
                try: e.ref.SetMute(0, None)
                except Exception: pass
        self.muted_eps.clear()
        for exe, pid, ses in list(self.audio.sessions):
            try:
                v = ses.SimpleAudioVolume
                v.SetMasterVolume(1.0, None); v.SetMute(0, None)
                apps.add(exe)
                self.reset_pids.add((pid, ses.dev))
            except Exception as ex:
                log.warning("reset %s: %s", exe, ex)
        if self.link.connected:
            for tid in list(self.link.tabs):
                self.link.send({"type": "set", "tab": tid, "v": 1.0})
                self.link.send({"type": "mute", "tab": tid, "muted": False})
                tabs += 1
            self.tabs_reset_gen = self.link.generation
        self.muted_tabs.clear()
        for e in self.ents.values():                     # forget fader/knob levels until a control moves
            e.vol, e.touched, e.sig = None, False, None
        for st in self.strips.values():
            st.last_fader = None
        self.paused_by_btn = {}
        self.soloed.clear(); self.solo_muted.clear(); self.paused.clear()
        try: self.sync_leds()
        except Exception: pass
        self.status_due = True
        log.info("%s: %d apps and %d tabs back to 100%%, unmuted", why, len(apps), tabs)
        return {"apps": sorted(a.removesuffix(".exe") for a in apps), "tabs": tabs,
                "chrome": bool(self.link.connected)}

    def api_reset(self):
        return self.reset_all()

    def release_tick(self):
        """Runs every second while the mixer is away, so apps opened later (Spotify after a reboot) and a
        Chrome extension that connects later are reset too. Each app launch is reset once, so changing it
        in Windows afterwards sticks."""
        done = set()
        for exe, pid, ses in self.audio.sessions:        # on every output device, see Audio
            key = (pid, ses.dev)
            if exe in self.controlled_apps and key not in self.reset_pids:
                self.reset_pids.add(key)
                try:
                    v = ses.SimpleAudioVolume
                    if v.GetMasterVolume() < 0.999 or v.GetMute():
                        v.SetMasterVolume(1.0, None); v.SetMute(0, None)
                        done.add(exe)
                except Exception as ex:
                    log.warning("reset %s: %s", exe, ex)
        if done: log.info("reset %s to 100%%", ", ".join(sorted(done)))
        if self.link.connected and self.tabs_reset_gen != self.link.generation:
            self.tabs_reset_gen = self.link.generation
            for tid, t in self.link.tabs.items():
                if float(t.get("vol", 1) or 1) < 0.999:
                    self.link.send({"type": "set", "tab": tid, "v": 1.0})
                if tid in self.muted_tabs:
                    self.link.send({"type": "mute", "tab": tid, "muted": False})
            self.muted_tabs.clear()

    def normalize_linked(self):
        """A linked browser is mixed tab by tab, so its own level in Windows has to sit at 100% and unmuted on
        every output device. Anything lower scales or silences all of its tabs while the Launcher still shows
        normal tab volumes. It gets left low when a monitor fader had the whole browser for a while (extension
        not connected) or on an output that wasn't the default at the time. A browser that the config aims at
        by name ("chrome.exe" as a target) is skipped: that strip or button owns its level."""
        live = self.link.live_exes
        if not live: return
        named = {str(v.get("target", "")).strip().lower() for sec in ("strips", "faders", "knobs", "buttons")
                 for v in self.cfg.get(sec, {}).values() if isinstance(v, dict)}
        fixed = {}
        for exe, pid, s in self.audio.sessions:
            if exe not in live or exe in named: continue
            vol, muted = s.level
            if vol is None or (vol >= 0.999 and not muted): continue
            try:
                v = s.SimpleAudioVolume
                v.SetMasterVolume(1.0, None); v.SetMute(0, None)
                s.level = (1.0, False)
                fixed.setdefault(exe, []).append(f"{round(vol * 100)}%{' and muted' if muted else ''} on {self.audio.device_name(s.dev)}")
            except Exception as ex:
                log.warning("normalize %s: %s", exe, ex)
        for exe, was in fixed.items():
            e = self.ents.get(f"app:{exe}")
            if e: e.vol, e.touched, e.sig = None, False, None
            if time.time() - self._norm_log.get(exe, 0) > 60:      # never floods the log if something fights it
                self._norm_log[exe] = time.time()
                log.info("%s is mixed per tab, but its own Windows volume was %s: set back to 100%%", exe, "; ".join(was))
            self.status_due = True

    # ----- what a target string points at right now -----
    def resolve_target(self, target, depth=0):
        tl = (target or "").strip().lower(); A = self.audio
        if tl.startswith("strip:"):
            if depth > 1: return []
            try: st = self.strip(int(tl[6:]))
            except ValueError: return []
            return self.strip_ents(st, depth + 1) if st else []
        if tl == "master": return [self.ent("ep:master", "ep", A.spk, "Master")] if A.spk else []
        if tl == "mic": return [self.ent("ep:mic", "ep", A.mic, "Mic")] if A.mic else []
        if tl.startswith("device:"):
            part = tl[7:]
            return [self.ent(f"ep:dev:{name}", "ep", v, name) for name, v in A.devices.items() if part and part in name.lower()]
        if tl == "focused":
            exe = focused_exe()
            if exe in self.link.linked_exes:
                w = next((w for w in self.link.windows if w.get("focused") and w.get("exe") == exe), None)
                t = next((x for x in (w or {}).get("tabs", []) if x.get("active")), None)
                return [self.tab_ent(self.link.tabs.get(t["id"], t))] if t else []
            return [self.app_ent(exe)] if exe else []
        if tl.startswith("monitor:"):
            try: return self.monitor_ents(int(tl[8:]))
            except ValueError: return []
        if tl.startswith("window:"):
            part = tl[7:]
            if not part: return []
            out = []
            if self.link.connected:
                out += [self.tab_ent(x) for x in self.link.tabs.values() if part in (x.get("title") or "").lower()]
            screens.refresh_windows()
            exes = {exe for title, exe, _ in screens.windows
                    if exe and part in title.lower() and exe not in self.link.linked_exes}
            return out + [self.app_ent(x) for x in sorted(exes)]
        if tl in ("tab", ""): return []
        return [self.app_ent(tl)]

    def monitor_ents(self, n):
        """What monitor n is playing: the top-most audible thing on it (a Chrome tab or an app window);
        if nothing is audible, the top-most thing shown there that can make sound."""
        screens.refresh_windows()
        linked = self.link.connected
        audible, shown = [], []
        if linked:
            wm = self.link.window_monitors()
            for t in self.link.tabs.values():
                m = wm.get(t.get("window"))
                if not m or m[0] != n: continue
                if t.get("audible"): audible.append((m[1] - (0.5 if t.get("active") else 0), "tab", t))
                elif t.get("active"): shown.append((m[1], "tab", t))
        for exe, pid, s in self.audio.sessions:
            if exe in self.link.linked_exes: continue
            if screens.exe_mon.get(exe) != n: continue
            z = screens.top_on.get((exe, n), 9999)
            (audible if s.State == 1 else shown).append((z, "app", exe))
        pick = min(audible, key=lambda x: x[0], default=None) or min(shown, key=lambda x: x[0], default=None)
        if not pick: return []
        return [self.tab_ent(pick[2])] if pick[1] == "tab" else [self.app_ent(pick[2])]

    # ----- strips -----
    def strip_cfg(self, n):
        sc = self.cfg.get("strips", {}).get(f"strip{n}")
        return sc if sc and sc.get("target") and sc.get("action", "strip") != "none" else None

    def strip(self, n):
        sc = self.strip_cfg(n)
        if not sc:
            self.strips.pop(n, None); return None
        st = self.strips.get(n)
        if st is None:
            st = self.strips[n] = Strip(n)
            st.picked = self.saved_picked.get(n)
        st.target = sc["target"]
        return st

    def strip_ents(self, st, depth=0):
        if st.waiting: return []                       # Select was pressed: wiped, waiting for a tab click
        if st.picked:
            t = self.link.tabs.get(st.picked.get("id")) if self.link.connected else None
            return [self.tab_ent(t)] if t else []
        return self.resolve_target(st.target, depth)

    def strip_curve(self, n):
        """Fader response: volume = position ** curve. 1 = linear, 2 = audio (halfway = 25%, default)."""
        return max(0.5, min(4.0, float((self.strip_cfg(n) or {}).get("curve", 2.0))))

    def adopt(self, e, st):
        """A target newly under a strip: pick up its own level; if nothing has touched it yet and the
        strip's fader has a known position, the fader wins and sets it."""
        if e.vol is None:
            e.vol = self.ent_get(e)
            if e.vol is None: return False
        if not e.touched and st.last_fader is not None:
            e.vol, e.touched = st.last_fader ** self.strip_curve(st.n), True
            self.ent_apply(e)
        return True

    # ----- Select button: pick a Chrome tab -----
    def drain_clicks(self):
        while self.link.clicks:
            ts, tab = self.link.clicks.popleft()
            waiting = [st for st in self.strips.values() if st.waiting and ts >= st.wait_since]
            if not waiting: continue
            t = self.link.tabs.get(tab)
            url = (t or {}).get("url") or ""
            if url.startswith(("chrome://", "chrome-extension://", "devtools://", "edge://", "brave://", "vivaldi://",
                               "opera://", "about:") + DesktopReset.KEEP_URLS): continue    # browser pages and the Launcher itself
            for st in waiting:
                st.waiting, st.picked = False, {"id": tab, "url": url, "title": (t or {}).get("title")}
                log.info("strip %s picked tab: %s", st.n, st.picked["title"])
                self.status_due = True
                if t: self.adopt(self.tab_ent(t), st)
            self.state_dirty = True
            self.sync_pick_leds()

    def sync_pick_leds(self):
        for name, a in self.cfg.get("buttons", {}).items():
            if a.get("action") == "pick_tab" and name in NAME_TO_NOTE:
                st = self.strip(self.pick_strip_n(name, a))
                self.led(NAME_TO_NOTE[name], bool(st and st.waiting))

    @staticmethod
    def pick_strip_n(name, a):
        if a.get("strip"): return int(a["strip"])
        m = re.search(r"(\d+)$", name)
        return int(m.group(1)) if m else 0

    # ----- ports + LEDs -----
    def _pick(self, names):
        match = self.cfg.get("device", {}).get("port_match", "SMC-Mixer")
        c = [n for n in names if match in n and not n.startswith(("MIDIIN", "MIDIOUT"))]
        return c[0] if c else None

    def close_ports(self, gone=False):
        if gone and self.via == "usb":
            # The cable was pulled: closing a WinMM port whose device is gone corrupts the heap inside
            # rtmidi and kills the process (0xC0000374). Keep the dead ports referenced so they're never closed.
            self._zombies.extend(p for p in (self.inp, self.out) if p)
            del self._zombies[:-20]
        else:
            for p in (self.inp, self.out):
                try: p and p.close()
                except Exception: pass
        self.inp = self.out = None
        self.via = None

    def conn_mode(self):
        m = str(self.cfg.get("device", {}).get("connection") or "auto").lower()
        return m if m in ("auto", "usb", "bluetooth") else "auto"

    def ensure_ports(self):
        """[device] connection: "auto" = USB when the cable is in, otherwise Bluetooth; "usb" or "bluetooth" = only that."""
        mode = self.conn_mode()
        if mode != getattr(self, "_mode", None):
            if hasattr(self, "_mode"): log.info("connection mode: %s", mode)
            self._mode = mode
        usb = self._pick(mido.get_input_names())
        name = usb if mode != "bluetooth" else None
        self.ble.poll(self.cfg.get("device", {}).get("port_match", "SMC-Mixer"), want=mode != "usb" and not name)
        if name:
            if self.inp and self.inp.name == name: return True
            self.close_ports()
            self.inp = mido.open_input(name)
            oname = self._pick(mido.get_output_names())
            self.out = mido.open_output(oname) if oname else None
            self.leds, self.via = {}, "usb"
            log.info("connected over USB: in=%s out=%s", name, oname)
            return True
        port = self.ble.ready()
        if port and self.inp is port: return True
        self.close_ports(gone=not usb)                       # gone: the USB port isn't listed any more
        if not port: return False
        self.inp = self.out = port
        self.leds, self.via = {}, "bluetooth"
        log.info("connected over Bluetooth: %s", port.name)
        return True

    def led(self, note, on):
        # Kept without a mixer too, so the Launcher's virtual mixer shows the lights (connecting clears it anyway)
        if self.leds.get(note) != on:
            if self.out: self.out.send(mido.Message("note_on", note=note, velocity=127 if on else 0))
            self.leds[note] = on
            self.status_due = True

    def sync_leds(self):
        for name, a in self.cfg.get("buttons", {}).items():
            if name not in NAME_TO_NOTE: continue
            note, act = NAME_TO_NOTE[name], a.get("action")
            if note in self.anims: continue                  # a feedback flash is playing on it
            if act == "mute":
                ents = self.resolve_target(a.get("target"))
                m = self.ent_mute_get(ents[0]) if ents else None
                self.led(note, bool(m))
            elif act == "pick_tab":
                st = self.strip(self.pick_strip_n(name, a))
                self.led(note, bool(st and st.waiting))
            elif act == "solo":
                self.led(note, self.pick_strip_n(name, a) in self.soloed)
            elif act == "headphones_or_mute":               # feedback flashes only, dark otherwise
                self.led(note, False)
            elif act == "wake_toggle": self.led(note, False)     # feedback flashes only
            elif act == "status_light_toggle":
                self.led(note, self.toggle_led_on())         # dark except for the short on/off flash
            elif act == "pause":
                n = self.pick_strip_n(name, a)
                held = self.paused.get(n)
                if held and time.time() - self.paused_t.get(n, 0) > 4 and self.any_playing(held):
                    self.paused.pop(n, None); held = None    # it started playing some other way
                self.led(note, bool(held))
            elif act == "media" and a.get("app") and a.get("key") == "play_pause":
                # lit only while paused by this button; goes dark if the app starts playing some other way
                if self.paused_by_btn.get(note) and smtc.playing(a["app"]):
                    self.paused_by_btn[note] = False
                self.led(note, bool(self.paused_by_btn.get(note)))

    # ----- solo, per-strip pause, output switching, Claude status light -----
    def apply_solo(self):
        """Mute every strip that isn't soloed. Master and output devices are never muted (that would silence
        the soloed strip too). Only undoes mutes it made itself, so your own M-button mutes survive."""
        keep, want = set(), {}
        if self.soloed:
            for n, st in self.strips.items():
                ents = [e for e in self.strip_ents(st) if e.kind != "ep"]
                if n in self.soloed: keep |= {e.key for e in ents}
                else: want.update({e.key: e for e in ents})
            for k in keep: want.pop(k, None)
        for k in list(self.solo_muted):
            if k not in want:
                e = self.ents.get(k)
                try:
                    if e and self.ent_mute_get(e): self.ent_mute_set(e, False)
                except Exception: pass
                self.solo_muted.discard(k)
        for k, e in want.items():
            if k in self.solo_muted: continue
            try:
                if not self.ent_mute_get(e):
                    self.ent_mute_set(e, True); self.solo_muted.add(k)
            except Exception as ex:
                log.warning("solo mute %s: %s", k, ex)

    def media_ent(self, e, cmd):
        """Pause or play one target: a tab through the extension, an app through Windows media controls,
        master/a device with the global play/pause key."""
        if e.kind == "tab": self.link.send({"type": "media", "tab": e.ref, "cmd": cmd})
        elif e.kind == "app": smtc.command(e.ref, cmd)
        else: media("play_pause")

    def any_playing(self, keys):
        for k in keys:
            e = self.ents.get(k)
            if not e or e.kind == "ep": continue
            if e.kind == "tab" and (self.link.tabs.get(e.ref) or {}).get("audible"): return True
            if e.kind == "app" and smtc.playing(e.ref): return True
        return False

    def toggle_pause(self, n):
        st = self.strip(n)
        if not st: return
        held = self.paused.get(n)
        if held:                                            # second press: resume exactly what was paused
            for k in held:
                e = self.ents.get(k)
                if e: self.media_ent(e, "play")
            self.paused.pop(n, None)
        else:
            ents = self.strip_ents(st)
            if not ents: return
            for e in ents: self.media_ent(e, "pause")
            self.paused[n], self.paused_t[n] = [e.key for e in ents], time.time()
        self.sync_leds(); self.status_due = True

    def output_names(self, parts=None):
        names = sorted(self.audio.device_ids)
        if parts:
            names = list(dict.fromkeys(nm for p in parts for nm in names if str(p).lower() in nm.lower()))
        return names

    def current_output(self, ask=True):
        cur_id = self.audio.default_id
        if ask:
            try:                                             # ask Windows now: the scanner's copy can be stale
                d = AudioUtilities.GetSpeakers()
                cur_id = getattr(d, "id", None) or d.GetId()
            except Exception: pass
        return next((nm for nm, i in self.audio.device_ids.items() if str(i).lower() == str(cur_id).lower()), None)

    def cycle_output(self, parts=None):
        names = self.output_names(parts)
        if not names:
            log.info("no output devices to switch to"); return None
        cur = self.current_output()
        nxt = names[(names.index(cur) + 1) % len(names)] if cur in names else names[0]
        return self.set_output(nxt)

    def headphones_or_mute(self, name, note, a):
        """Headphones connected: switch to them (already on them: stay there), LED on for 2 s. Not connected:
        toggle a mute (default: what the strip with this button's number controls), LED blinks for 4 s."""
        hp = self.output_names([a.get("device", "Headphones")])
        if hp:
            if self.current_output() != hp[0]:
                self.set_output(hp[0])
            self.flash(note, [(True, 2.0)])
        else:
            self.flash(note, BLINK * 8)
            ents = self.resolve_target(a.get("mute") or f"strip:{self.pick_strip_n(name, a)}")
            if ents:
                new = not self.ent_mute_get(ents[0])
                for e in ents: self.ent_mute_set(e, new)
        self.sync_leds()

    def set_output(self, nxt):
        devs = dict(self.audio.device_ids)
        try:
            from pycaw.constants import ERole
            roles = [ERole.eConsole, ERole.eMultimedia]
        except Exception:
            roles = None
        AudioUtilities.SetDefaultDevice(devs[nxt], roles=roles)
        self.audio.default_id = devs[nxt]
        try: self.audio.spk = _endpoint(AudioUtilities.GetSpeakers())
        except Exception: pass
        self.audio.rescan()
        log.info("audio output -> %s", nxt)
        self.status_due = True
        return nxt

    def set_light(self, state):
        if state not in ("off", "waiting", "done"): raise ValueError("state must be off, waiting or done")
        if not self.light_enabled:
            state = "off"                                    # feature switched off: Claude's updates are ignored
        self.light, self.light_t = state, 0.0
        self.status_due = True
        return {"light": state, "enabled": self.light_enabled}

    def set_light_enabled(self, on):
        self.light_enabled = bool(on)
        if not self.light_enabled: self.light = "off"
        log.info("Claude status light %s", "on" if self.light_enabled else "off")
        self.toggle_anim = (time.time(), LIGHT_ON_PATTERN if self.light_enabled else LIGHT_OFF_PATTERN)
        self.state_dirty = self.status_due = True
        self.sync_leds()
        return {"enabled": self.light_enabled}

    def toggle_led_on(self):
        """Where the toggle button's flash is right now; False once the pattern has played out."""
        if not self.toggle_anim: return False
        t0, pattern = self.toggle_anim
        dt = time.time() - t0
        for on, dur in pattern:
            if dt < dur: return on
            dt -= dur
        self.toggle_anim = None
        return False

    def toggle_notes(self):
        return [NAME_TO_NOTE[n] for n, a in self.cfg.get("buttons", {}).items()
                if a.get("action") == "status_light_toggle" and n in NAME_TO_NOTE]

    def light_notes(self):
        return [NAME_TO_NOTE[n] for n, a in self.cfg.get("buttons", {}).items()
                if a.get("action") == "status_light" and n in NAME_TO_NOTE]

    def drive_light(self):
        """Blink at 2 Hz while Claude waits on you, solid when it has finished, dark otherwise."""
        if self.light == "waiting":
            if time.time() - self.light_t < 0.5: return
            self.light_t, self.light_on = time.time(), not self.light_on
            on = self.light_on
        else:
            on = self.light == "done"
        if not self.light_enabled: on = False
        for note in self.light_notes(): self.led(note, on)
        if self.toggle_anim:
            for note in self.toggle_notes(): self.led(note, self.toggle_led_on())
        self.drive_anims()

    def flash(self, note, pattern):
        """Play an on/off pattern [(on, secs), ...] on one button's LED, then let sync_leds take it back."""
        if note is None: return
        self.anims[note] = (time.time(), pattern)
        self.drive_anims()

    # ----- the ask button pulses slowly while Claude thinks (the LEDs are on/off only, so it can't fade) -----
    PULSE, CODE_MAX, CHAT_MAX, NO_SIGN = 1.5, 1800, 300, 30    # s lit and s dark; longest pulse; new Code session that never started

    def think_start(self, code=False):
        """A question was sent. code: Claude Code's hook confirmed it; then its "done" ends the pulse. Normal chats
        have no hooks: there it runs from sending until the spoken answer starts."""
        if not self.ask_last: return
        note, app = self.ask_last
        if code and app in ("chat", "same"): return          # that "off" came from some other Code session
        if self.think and not code: return
        self.think = {"note": note, "app": app, "t": time.time(), "code": code, "wait": False, "queued": False}
        self.state_dirty = True

    def think_stop(self, why=None):
        if not self.think: return
        note, self.think, self.state_dirty = self.think["note"], None, True
        if why: log.info("Claude thinking light: off, %s", why)
        if note != self.ask.note and note not in self.anims: self.led(note, False)

    def think_hook(self, state):
        """What Claude Code's hooks say about the question."""
        th = self.think
        if state == "off":
            if th and th["wait"]: th["wait"] = False; th["t"] = time.time()          # you answered its question
            elif time.time() - self.ask.sent_t < self.ASK_STARTS: self.think_start(code=True)
            elif th and th["queued"]: self.voice_code = True; self.think_start(code=True)
        elif th and state == "waiting": th["wait"] = th["code"]                      # it's your turn, so it isn't thinking
        elif th and state == "done":
            if th["code"]: self.think_stop()
            else: th["queued"] = th["app"] in ("code", "current")                    # an earlier turn ended, this one is next
        self.state_dirty = True

    def drive_think(self):
        th = self.think
        if not th: return
        dt = time.time() - th["t"]
        if th["app"] == "code" and not th["code"] and dt > self.NO_SIGN: return self.think_stop("Claude Code never started on the question")
        if dt > (self.CODE_MAX if th["code"] else self.CHAT_MAX): return self.think_stop("no sign of an answer for too long")
        note = th["note"]
        if note == self.ask.note or note in self.anims: return
        a = self.cfg.get("buttons", {}).get(next((n for n, k in NAME_TO_NOTE.items() if k == note), ""), {})
        if a.get("speak_light") and self.speaker.talking: return                     # solid while the answer is read out
        self.led(note, not th["wait"] and int(dt / self.PULSE) % 2 == 0)

    def drive_speak_light(self):
        """An ask_claude button with speak_light = true is lit exactly while an answer is being read out loud."""
        on = bool(self.speaker.talking) and not self.notice  # "Listening for ... is on" isn't an answer
        for name, a in self.cfg.get("buttons", {}).items():
            note = NAME_TO_NOTE.get(name)
            if note is None or a.get("action") != "ask_claude" or not a.get("speak_light"): continue
            if note == self.ask.note or note in self.anims: continue      # showing its own question right now
            if not on and self.think and self.think["note"] == note: continue        # pulsing
            self.led(note, on)

    def drive_anims(self):
        now = time.time()
        for note, (t0, pattern) in list(self.anims.items()):
            dt, on = now - t0, None
            for o, dur in pattern:
                if dt < dur: on = o; break
                dt -= dur
            if on is None:                                   # played out
                del self.anims[note]; self.led(note, False); self.sync_leds()
            else: self.led(note, on)

    def output_blinks(self, name, parts=None):
        """Select 8 feedback: headphones 1 blink, then 3, 5, ... for the other outputs in the rotation."""
        names = self.output_names(parts)
        names.sort(key=lambda nm: "headphone" not in nm.lower())          # headphones first, rest keep their order
        return 1 + 2 * names.index(name) if name in names else 1

    # ----- handlers -----
    def on_fader(self, idx, pitch):
        v = (pitch + 8192) / (8064 + 8192)
        v = 1.0 if v > 0.99 else 0.0 if v < 0.01 else v
        if self.learn: return print(f"fader{idx}  {v:.0%}")
        st = self.strip(idx)
        if st:
            st.last_fader = v
            for e in self.strip_ents(st):
                e.vol, e.touched = v ** self.strip_curve(idx), True   # fader position through the response curve
                self.ent_apply(e)
            return
        a = self.cfg.get("faders", {}).get(f"fader{idx}", {})
        if a.get("action") == "volume":
            self.audio.set(a["target"], v ** a.get("curve", 1.0))

    def on_knob(self, idx, val):
        d = val if val < 64 else -(val - 64)
        if self.learn: return print(f"knob{idx}  {'+' if d > 0 else ''}{d}")
        st = self.strip(idx)
        if st:
            kb = self.strip_cfg(idx).get("knob")
            if isinstance(kb, dict) and kb.get("action") == "brightness":
                # knob override: the fader keeps the strip's volume, the knob sets that monitor's brightness
                mons = kb.get("monitors")
                if not mons:
                    m = re.fullmatch(r"monitor:(\d+)", str(self.strip_cfg(idx).get("target", "")).strip().lower())
                    mons = [int(m.group(1))] if m else None
                brightness.step(round(d * float(kb.get("step", 2))), mons)
                return
            if isinstance(kb, dict) and kb.get("action") == "ask_level": return self.turn_keep(d * float(kb.get("step", 5)))
            if isinstance(kb, dict) and kb.get("action") == "seek":       # the fader keeps the volume, the knob moves through the song
                smtc.seek(kb.get("app", "Spotify.exe"), d * float(kb.get("step", 5)))
                return
            step = float(self.strip_cfg(idx).get("step", 0.01))
            for e in self.strip_ents(st):
                cur = e.vol if e.kind == "tab" else self.ent_get(e)
                if cur is None: cur = e.vol
                if cur is None: continue
                e.vol, e.touched = clamp(cur + d * step), True   # relative to wherever it is now
                self.ent_apply(e)
            return
        a = self.cfg.get("knobs", {}).get(f"knob{idx}", {})
        act = a.get("action")
        if act == "volume_step":
            self.audio.step(a["target"], d * a.get("step", 0.01))
        elif act == "scroll":
            amt = d * a.get("amount", 1) * (-1 if a.get("invert") else 1)
            if a.get("axis", "v") == "h": mouse.scroll(amt, 0)
            else: mouse.scroll(0, -amt)
        elif act == "keys":
            for _ in range(abs(d)): press_combo(a["cw"] if d > 0 else a["ccw"])
        elif act == "media":
            for _ in range(abs(d)): media_to(a["cw"] if d > 0 else a["ccw"], a.get("app"))

    POWER_CMDS = {"hibernate": ["shutdown", "/h"], "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                  "lock": ["rundll32.exe", "user32.dll,LockWorkStation"]}

    def on_button(self, note, down):
        self.touched_t = time.time()
        name = NOTES.get(note, f"note{note}")
        if self.learn:
            if down: print(name)
            return
        a = self.cfg.get("buttons", {}).get(name, {})
        if a.get("action") == "ask_claude":                   # needs the release too
            if down: self.ask_press(note, a)
            elif note == self.ask.note and self.ask.release():       # tapped again before it was sent: cancelled
                log.info("ask claude: cancelled before it was sent")
                if self.ask_chirp: self.ask_drop_at = time.time() + (0.45 if self.ask_heard else 0.05)    # after the stop cue
            return
        hold = a.get("hold")
        if isinstance(hold, dict) and hold.get("action"):
            # press-and-hold: holding for `secs` runs the hold action; a shorter press runs the normal one on release
            if down:
                old = self.holds.pop(note, None)
                if old: old.cancel()
                t = threading.Timer(float(hold.get("secs", 3)), self.run_hold, args=(note, name, hold))
                t.daemon = True; self.holds[note] = t; t.start()
            else:
                t = self.holds.pop(note, None)
                if t and t.is_alive():
                    t.cancel(); self.do_button(name, note, a)
            return
        if not down: return
        self.do_button(name, note, a)

    def ask_press(self, note, a, given=None):
        self.speaker.stop()                                  # pressing it also cuts off the last answer
        if self.follow and given is None and not self.ask.hands_free(): self.follow.stop()
        if not (self.ask.press(note, a, given) if given else self.ask.press(note, a)):                      # still busy with the last question
            if note == self.ask.note: self.ask.again()       # before it was sent: a tap cancels it, holding records on
            return
        self.woke = bool(a.get("how"))
        self.voice_code = self.voice_done = False; self.state_dirty = True
        self.think_stop(); self.ask_t0 = time.time()
        self.ask_last = (note, a.get("app", "same")) if a.get("think_light", True) is not False else None
        if self.light == "done": self.set_light("off")       # asking the next thing: the last one has been seen
        self.end_preview(); self.quick.quiet()               # the normal volume is read next
        self.ask_sound(a); hp = self.ask_hp
        self.ask_pause = a.get("pause_media", not hp and not self.ask_speaker_vol and self.ask_keep is None) is not False
        try:
            mic = self.audio.mic                             # kept: the default can be the headphones' by the time it's muted again
            if mic and mic.GetMute(): mic.SetMute(0, None); self.ask_unmuted = mic
        except Exception as e: log.warning("ask claude, unmuting the mic: %s", e)

    def ask_sound(self, a):
        """How far each output goes down for a question, from the button's settings and the knob."""
        hp = bool(smc_ask.HEADPHONES.search(self.current_output(ask=False) or ""))
        self.ask_hp = hp
        self.ask_duck = max(0, min(100, a.get("duck", 70))) / 100 if hp else 0
        if hp and time.time() - self.ask_end_t > 8 and self.current_output(ask=False) not in self.ducked:   # already down since the wake words; sooner, Bluetooth headphones can still be in call mode
            try: self.ask_level = self.hp_normal.get(self.current_output(ask=False)) if self.hp_call() else self.audio.devices[self.current_output(ask=False)].GetMasterVolumeLevelScalar()
            except Exception as e: self.ask_level = None; log.debug("ask claude, headphones' volume: %s", e)
        self.ask_quiet_on = a.get("mute_speakers", True) is not False
        self.ask_chirp = a.get("chirp", True) is not False
        self.ask_speaker_vol = max(0, min(100, a.get("speaker_volume", 0))) / 100
        # on headphones nothing reaches the microphone, so it only gets quieter (duck) and keeps playing; same for
        # speakers that are turned down instead of muted
        if self.ask_keep is not None: self.ask_duck, self.ask_speaker_vol = (1 - self.ask_keep / 100 if hp else 0), self.ask_keep / 100

    HP_REST = 15.0                                           # s without sound before the headphones' microphone is opened
    def drive_hp(self, now):
        """Whether "hey Claude" may listen through the headphones' microphone ([wake] headphones = false: never). An open
        one puts Bluetooth headphones in call mode, with poor sound and a volume of its own, so not while they play
        anything or an answer is on its way to them. With the sound on speakers it's always fine."""
        if (self.wake and self.wake.hp) or (self.follow and getattr(self.follow, "hp", False)): self.hp_last = now
        if now < self.hp_look: return
        self.hp_look = now + 0.5
        out = self.current_output(ask=False) or ""
        on_hp = bool(smc_ask.HEADPHONES.search(out))
        if on_hp:
            if self.think or self.asking() or self.speaker.busy() or (self.follow and self.follow.thread.is_alive()) or self.hp_playing(): self.hp_used = now
            if max(self.hp_last, self.ask_end_t) + 8 < now and not self.asking() and out not in self.ducked and not self.cue_was:
                try: self.hp_normal[out] = self.audio.devices[out].GetMasterVolumeLevelScalar()
                except Exception as e: log.debug("headphones' normal volume: %s", e)
        self.hp_ok = (self.cfg.get("wake") or {}).get("headphones", True) is not False and (not on_hp or now - self.hp_used > self.HP_REST)

    def hp_playing(self):
        for exe, pid, s in self.audio.sessions:
            try:
                if s.on_default and s.State == 1: return True
            except Exception: pass                           # it just closed
        return False

    def hp_call(self):
        """The sound is on headphones that "hey Claude" holds, or held a moment ago, in call mode."""
        return bool(time.time() - self.hp_last < 8 and smc_ask.HEADPHONES.search(self.current_output(ask=False) or ""))

    def drive_cue(self, now):
        """The cues of a reply on headphones: in call mode they have their own, far lower volume, so put it up meanwhile."""
        kind, self.cue_go = self.cue_go, None
        if kind:
            if not self.asking():
                self.ask_hp, self.ask_level = True, self.hp_normal.get(self.current_output(ask=False))
                self.cue_volume(True); self.cue_back = now + 1.1
            smc_chirp.play(kind)
        if self.cue_back and now >= self.cue_back and not self.asking() and not self.follow_go:
            self.cue_back = 0.0
            if self.cue_was: self.cue_volume(False)

    def drive_early(self, now):
        """After "hey Claude" the sound goes down with the chirp, not only once Claude is recording seconds later."""
        a, self.early_go = self.early_go, None
        if a:
            self.end_preview(); self.ask_sound(a)
            if a.get("late_chirp"): self.cue_volume(True); smc_chirp.play("start")
            # just late enough to hear the chirp; Bluetooth headphones play it 0.3 s late
            self.early_at = now + (0 if not self.ask_chirp else 0.5 if self.ask_hp else 0.16)
            self.early_until = now + (self.wake.FIRST if self.wake else 7) + 12      # normally ended long before
        if self.early_at and now >= self.early_at:
            self.early_at = 0.0
            if self.ask_quiet_on: self.ask_quiet_done = True; self.quiet_speakers(True); self.duck_headphones(True)

    def end_early(self):
        """It was a quick command, or nothing was said: the normal volume is back before anything else happens."""
        self.early_go, self.early_at, self.early_until = None, 0.0, 0.0
        if self.cue_was and not self.ask_heard: self.cue_volume(False)
        if self.ask_heard: return                            # a question with a button is already on
        self.ask_quiet_done = False
        if self.quieted: self.quiet_speakers(False)
        if self.ducked: self.unduck(list(self.ducked))

    def asking(self):
        """A question is being asked, or the sound it turned down isn't back yet. An answer that starts now would be
        heard by the microphones and change the same volumes (Dec 12 2026)."""
        return self.ask.state in ("opening", "listening") or self.ask.held_t is not None or time.time() - self.ask_end_t < 1.2

    def quiet_speakers(self, on):
        """Mute every output except headphones while Claude listens, so the mic only hears you. Outputs you had
        already muted are left alone. What was muted is saved at once, so a crash can't leave it that way."""
        before = set(self.quieted)
        if on and self.ask_speaker_vol: self.duck_speakers(); return
        if on:
            for name, ep in list(self.audio.devices.items()):
                if name in self.quieted or re.search(r"head(phone|set)|earbud", name, re.I): continue
                try:
                    if not ep.GetMute(): ep.SetMute(1, None); self.quieted.add(name)
                except Exception as e: log.warning("ask claude, muting %s: %s", name, e)
        else:
            for name in list(self.quieted):
                ep = self.audio.devices.get(name)
                if ep is None: continue                      # unplugged meanwhile: unmuted when it's back
                try: ep.SetMute(0, None); self.quieted.discard(name)
                except Exception as e: log.debug("ask claude, unmuting %s: %s", name, e)
        if self.quieted != before: self.save_state(); self.status_due = True

    def duck_speakers(self):
        """speaker_volume: turn every output except headphones down to that part of its volume, instead of muting it."""
        before = len(self.ducked)
        for name, ep in list(self.audio.devices.items()):
            if name in self.ducked or smc_ask.HEADPHONES.search(name): continue
            try:
                if ep.GetMute(): continue
                was = ep.GetMasterVolumeLevelScalar()
                ep.SetMasterVolumeLevelScalar(was * self.ask_speaker_vol, None)
                self.ducked[name] = [was, ep.GetMasterVolumeLevelScalar()]
                if name == self.current_output(ask=False): log.info("ask claude: %s down to %d%% (normally %d%%)", name, round(self.ducked[name][1] * 100), round(was * 100))
            except Exception as e: log.warning("ask claude, turning %s down: %s", name, e)
        if len(self.ducked) != before: self.save_state(); self.status_due = True

    KEEP = 30                                                # % while nothing was set with the knob
    def turn_keep(self, d):
        """A knob with action ask_level: how much of the sound stays while you talk to Claude, 0-100%. Heard at once
        during a question; otherwise the output drops to that level for a moment, so you can hear what you're setting."""
        self.ask_keep = max(0, min(100, (self.KEEP if self.ask_keep is None else self.ask_keep) + d))
        self.state_dirty = self.status_due = True
        now, keep = time.time(), self.ask_keep / 100
        if self.ask_quiet_done:                              # you're talking right now
            self.ask_duck, self.ask_speaker_vol = (1 - keep if self.ask_hp else 0), keep
            if self.quieted and keep: self.quiet_speakers(False)
            for name in list(self.ducked): self.relevel(name, self.ask_level if self.ask_hp and self.ask_level is not None and smc_ask.HEADPHONES.search(name) else self.ducked[name][0])
            if self.ask_quiet_on: self.quiet_speakers(True); self.duck_headphones(True)
        elif not (self.wake_busy() or self.speaker.talking or self.cue_was or now < self.duck_until):
            name = self.current_output(ask=False); ep = self.audio.devices.get(name)
            try:
                if ep is None or ep.GetMute(): return
                new = name not in self.ducked
                if new: self.ducked[name] = [ep.GetMasterVolumeLevelScalar()] * 2
                self.relevel(name, self.ducked[name][0]); self.preview_until = now + 1.5
                if new: self.save_state()                    # a crash can't leave it turned down
            except Exception as e: log.warning("sound while you talk, trying it on %s: %s", name, e)

    def relevel(self, name, normal):
        ep = self.audio.devices.get(name)
        if ep is None: return
        ep.SetMasterVolumeLevelScalar(normal * self.ask_keep / 100, None)
        self.ducked[name][1] = ep.GetMasterVolumeLevelScalar()

    def duck_level(self, now):
        return (now if self.ask_level is None else self.ask_level) * (1 - self.ask_duck)

    def headphones(self):
        name = self.current_output(ask=False)
        return (name, self.audio.devices.get(name)) if self.ask_hp else (name, None)

    def cue_volume(self, on):
        """Play a cue at the headphones' normal volume: in call mode, or turned down, it's too quiet to hear."""
        name, ep = self.headphones()
        try:
            if on:
                if ep is None or self.ask_level is None: return
                now = ep.GetMasterVolumeLevelScalar()
                if name in self.ducked:                      # listening is over: this replaces turning them back up
                    was, low = self.ducked.pop(name); self.save_state()
                    if abs(now - low) >= 0.03: return        # changed meanwhile: that wins
                else: was = now
                self.cue_was = [name, was]
                if now < self.ask_level - 0.02: ep.SetMasterVolumeLevelScalar(self.ask_level, None)
            elif self.cue_was:
                (n, was), self.cue_was = self.cue_was, None
                if n == name and ep and abs(ep.GetMasterVolumeLevelScalar() - self.ask_level) < 0.03: ep.SetMasterVolumeLevelScalar(was, None)
        except Exception as e: log.warning("ask claude, cue volume on %s: %s", name, e)

    def duck_headphones(self, on):
        """Turn the headphones down while Claude listens and back up after. A volume changed meanwhile wins.
        Windows keeps a second volume for Bluetooth headphones in call mode (their microphone open), which can be far
        lower: 7% next to 82% on the WH-1000XM4. So it's the normal volume, read before the question, that counts."""
        if on:
            name, ep = self.headphones()
            if not self.ask_duck or ep is None or name in self.ducked: self.cue_volume(False); return
            try:
                was = self.cue_was[1] if self.cue_was and self.cue_was[0] == name else ep.GetMasterVolumeLevelScalar()
                ep.SetMasterVolumeLevelScalar(self.duck_level(was), None)
                self.cue_was = None
                self.ducked[name] = [was, ep.GetMasterVolumeLevelScalar()]      # read back: Bluetooth rounds to its own steps
                log.info("ask claude: %s down to %d%% (normally %d%%)", name, round(self.ducked[name][1] * 100), round((self.ask_level or was) * 100))
            except Exception as e: log.warning("ask claude, turning %s down: %s", name, e); return
            self.save_state(); self.status_due = True
        else: self.unduck(list(self.ducked))

    def unduck(self, names):
        """Turn these outputs back up. A volume changed meanwhile wins."""
        before = len(self.ducked)
        for name in names:
            was, low = self.ducked[name]
            ep = self.audio.devices.get(name)
            if ep is None: continue                          # disconnected meanwhile: turned up when it's back
            try:
                if abs(ep.GetMasterVolumeLevelScalar() - low) < 0.03: ep.SetMasterVolumeLevelScalar(was, None)
                del self.ducked[name]
            except Exception as e: log.debug("ask claude, turning %s up: %s", name, e)
        if len(self.ducked) != before: self.save_state(); self.status_due = True

    def pause_for_ask(self):
        """While Claude listens: pause shows, videos and songs (they'd play on unheard); live streams keep going
        (pausing them only puts you behind). Tabs decide for themselves in page.js; apps go through Windows media
        controls, skipping linked browsers whose tabs were already handled."""
        tabs = [tid for tid, t in self.link.tabs.items() if t.get("audible")]
        for tid in tabs: self.link.send({"type": "media", "tab": tid, "cmd": "pause_vod"})
        held = {"tabs": tabs, "apps": []}
        def apps(): held["apps"] = smtc.pause_playing([n.removesuffix(".exe") for n in CHROMIUM_NAMES])
        held["thread"] = threading.Thread(target=apps, daemon=True); held["thread"].start()
        self.ask_paused = held

    def resume_after_ask(self):
        held, self.ask_paused = self.ask_paused, None
        for tid in held["tabs"]: self.link.send({"type": "media", "tab": tid, "cmd": "play"})   # only what it paused
        def run():
            held["thread"].join(4)
            for aid in held["apps"]: smtc.command(aid, "play")
            if held["apps"] or held["tabs"]: log.info("ask claude: resumed %s", ", ".join(held["apps"]) or "tabs")
        threading.Thread(target=run, daemon=True).start()

    def drive_follow(self):
        go, self.follow_go = self.follow_go, None
        if not go: return
        note, a, given = go
        if self.ask.busy():                                  # the button was faster
            for s in given[0].values(): s.close()
            return
        self.ask_press(note, a, given)

    def drive_ask(self):
        free = self.ask.hands_free()                         # turned down at once: it's already hearing the first words
        listening = (self.ask.state == "listening" or free) and not self.ask.up.is_set()
        now = time.time()
        self.drive_early(now)
        if listening != self.ask_heard:                      # audio cue, for when the LED can't be seen
            self.ask_heard = listening
            if listening:
                early, self.early_at, self.early_until, self.ask_quiet_done = now < self.early_until, 0.0, 0.0, False
                # let the cue play before it gets quiet; Bluetooth headphones play it a good 0.3 s late
                # hands-free has no start cue: it would play over the first words, and the open cue came before
                # (after "hey Claude" the start cue is already playing)
                self.ask_quiet_at = now + (0 if free and (early or not self.woke) or not self.ask_chirp else 0.85 if self.ask_hp else 0.16)
                if self.ask_chirp and not free:
                    if self.ask_hp: self.cue_volume(True)
                    self.ask_cue_at = now + (0.15 if self.ask_hp else 0)
                if self.ask_pause: self.pause_for_ask()
            else:
                self.ask_end_t = now
                self.ask_cue_at = 0.0
                if self.ask_chirp:
                    if self.ask_hp: self.cue_volume(True)
                    self.ask_stop_chirp_at = now + 0.15      # after the speakers are unmuted
                self.duck_until = now + (0.85 if self.ask_chirp else 0)    # call mode ends 2 s after the mic closes at the earliest
                if self.ask_paused: self.resume_after_ask()
        if listening and self.ask_quiet_on:
            if not self.ask_quiet_done and now >= self.ask_quiet_at:
                self.ask_quiet_done = True; self.quiet_speakers(True); self.duck_headphones(True)
        elif now >= self.early_until:
            self.ask_quiet_done = False
            if self.quieted: self.quiet_speakers(False)
            low = [n for n in self.ducked if now >= self.preview_until and not smc_ask.HEADPHONES.search(n)]
            if low: self.unduck(low)                         # speakers right away, so the stop cue is heard
            if now >= max(self.duck_until, self.preview_until):
                self.preview_until = 0.0
                if self.cue_was: self.cue_volume(False)
                if self.ducked: self.duck_headphones(False)
        if self.ask_cue_at and now >= self.ask_cue_at:
            self.ask_cue_at = 0.0; smc_chirp.play("start")
        if self.ask_stop_chirp_at and now >= self.ask_stop_chirp_at:
            self.ask_stop_chirp_at = 0.0; smc_chirp.play("stop")
        if self.ask_drop_at and now >= self.ask_drop_at:
            self.ask_drop_at = 0.0; smc_chirp.play("cancel")
        if self.ask.note is None: return
        ended = self.ask.state == "off" and not self.ask.busy()      # read before the LED: ending in between left it lit
        self.led(self.ask.note, self.ask.led())
        if self.ask.state in ("opening", "listening"): return
        if self.ask_unmuted:
            mic, self.ask_unmuted = self.ask_unmuted, None
            mic.SetMute(1, None)
        if ended:
            self.led(self.ask.note, False); self.ask.note = None
            if self.ask.sent_t >= self.ask_t0: self.think_start()

    def run_hold(self, note, name, hold):
        self.holds.pop(note, None)
        cmd = self.POWER_CMDS.get(hold["action"])
        if not cmd:
            log.info("%s hold: unknown action %s", name, hold["action"]); return
        log.info("%s held %ss: %s", name, hold.get("secs", 3), hold["action"])
        try: subprocess.Popen(cmd, creationflags=0x08000000)
        except Exception as e: log.error("%s hold: %s", name, e)

    def do_button(self, name, note, a):
        act = a.get("action")
        if act == "mute":
            ents = self.resolve_target(a.get("target"))
            if ents:
                m = self.ent_mute_get(ents[0])
                new = not m
                for e in ents: self.ent_mute_set(e, new)
                self.led(note, new)
        elif act == "pick_tab":
            st = self.strip(self.pick_strip_n(name, a))
            if not st:
                log.info("%s: strip %s isn't set up", name, self.pick_strip_n(name, a)); return
            if st.waiting:                               # second press: give up, connected to nothing
                st.waiting, st.picked = False, None
            else:                                        # first press: forget the tab, wait for the next click
                st.picked, st.waiting, st.wait_since = None, True, time.time()
                self.link.clicks.clear()
            self.state_dirty = True
            self.led(note, st.waiting)
        elif act == "solo":
            n = self.pick_strip_n(name, a)
            st = self.strip(n)
            if not st: return
            ents = self.strip_ents(st)
            if ents and all(e.kind == "ep" for e in ents):
                self.soloed.clear()                          # soloing master or a device clears every solo
            elif n in self.soloed: self.soloed.discard(n)
            else: self.soloed.add(n)
            self.apply_solo(); self.sync_leds(); self.status_due = True
        elif act == "pause":
            self.toggle_pause(self.pick_strip_n(name, a))
        elif act == "output_cycle":
            nxt = self.cycle_output(a.get("devices"))
            if nxt: self.flash(note, BLINK * self.output_blinks(nxt, a.get("devices")))
        elif act == "headphones_or_mute":
            self.headphones_or_mute(name, note, a)
        elif act == "status_light":
            self.set_light("off")                            # pressing it acknowledges
            self.think_stop("cleared by hand")               # and is the escape hatch for a pulse that won't end
        elif act == "status_light_toggle":
            self.set_light_enabled(not self.light_enabled)
        elif act == "wake_toggle": self.set_wake(not self.wake_enabled)
        elif act == "repeat_answer":                         # the last spoken answer once more; while one is playing: stop
            if self.speaker.busy():
                self.speaker.stop(); log.info("speaking: stopped with the button")
                if self.follow: self.follow.stop()
            elif self.last_answer: self.say_answer(self.last_answer); self.flash(note, [(True, 0.6)])
            else: self.flash(note, BLINK * 2)
        elif act == "ask_new_chat":
            # the next ask_claude question starts a new chat; earlier chats aren't touched, so one still answering
            # keeps going in the app while you ask the next thing
            self.ask.new_chat()
            log.info("ask claude: the next question starts a new chat")
            self.flash(note, BLINK * 2)
        elif act == "desktop_reset":
            now = time.time()
            if self.reset_armed and now - self.reset_armed <= float(a.get("window", 1.5)):
                self.reset_armed = 0; self.led(note, False)
                self.desk_reset.run(int(a.get("desktop", 1)), float(a.get("force_after", 2)), bool(a.get("dry")))
            else:
                self.reset_armed, self.reset_note = now, note; self.led(note, True)   # lit = armed, press again
        elif act == "brightness":
            brightness.step(int(a.get("step", 10)), a.get("monitors"))
        elif act == "keys": press_combo(a["keys"])
        elif act == "media":
            app = a.get("app")
            if app and a["key"] == "play_pause":
                was_playing = smtc.playing(app)
                media_to("play_pause", app)
                self.paused_by_btn[note] = bool(was_playing)     # lit = paused by this button
                self.led(note, bool(was_playing))
            else:
                media_to(a["key"], app)
        elif act == "run": subprocess.Popen(a["cmd"], shell=True)
        elif act == "open": os.startfile(a["path"])

    def handle(self, msg):
        self.status_due = True
        if msg.type == "pitchwheel":
            self._faders[msg.channel + 1] = msg.pitch
        elif msg.type == "control_change" and 16 <= msg.control <= 23:
            self.on_knob(msg.control - 15, msg.value)
        elif msg.type in ("note_on", "note_off"):
            if 104 <= msg.note <= 111: return
            self.on_button(msg.note, msg.type == "note_on" and msg.velocity > 0)

    # ----- local API (called on this thread through smc_web.Api.call) -----
    def _write_cfg_text(self, text):
        tomllib.loads(text)                                  # raises ValueError with the line on bad TOML
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, CFG_PATH)
        self.cfg_mtime = 0
        self.load_cfg()
        self.status_due = True

    def api_write_config(self, text):
        if not text.strip(): raise ValueError("empty config")
        self._write_cfg_text(text)
        return {"saved": True}

    def api_patch_config(self, section, key, value):
        if section not in ("device", "strips", "faders", "knobs", "buttons", "wake", "voice", "scenes"):
            raise ValueError("section must be device, strips, faders, knobs, buttons, wake, voice or scenes")
        if not key or not re.fullmatch(r"[A-Za-z0-9_]+", key): raise ValueError("bad key")
        with open(CFG_PATH, "rb") as f:
            cfg = tomllib.load(f)
        sec = cfg.setdefault(section, {})
        if value is None: sec.pop(key, None)
        else: sec[key] = value
        text = dump_config(cfg)
        self._write_cfg_text(text)
        return {"section": section, "key": key, "value": value}

    def api_sim(self, kind, n=None, value=None, name=None, down=None):
        """The Launcher's virtual mixer: the same handlers a real fader, knob or button runs, without the hardware."""
        if kind == "fader":
            n = int(n)
            if not 1 <= n <= 8: raise ValueError("fader 1-8")
            self.on_fader(n, round(clamp(float(value)) * (8064 + 8192) - 8192))
        elif kind == "knob":
            n, d = int(n), max(-63, min(63, int(value)))
            if not 1 <= n <= 8: raise ValueError("knob 1-8")
            if d: self.on_knob(n, d if d > 0 else 64 - d)
        elif kind == "button":
            note = NAME_TO_NOTE.get(str(name))
            if note is None or 104 <= note <= 111: raise ValueError(f"no button called {name}")
            if down: log.info("virtual mixer: %s", name)
            self.on_button(note, bool(down))
        else: raise ValueError("kind is fader, knob or button")
        self.status_due = True
        return {}

    def api_set_volume(self, n, vol):
        st = self.strip(n)
        if not st: raise ValueError(f"strip {n} isn't set up")
        ents = self.strip_ents(st)
        for e in ents:
            e.vol, e.touched = clamp(vol), True
            self.ent_apply(e)
        self.status_due = True
        return {"controls": [e.label for e in ents], "volume": round(clamp(vol), 3)}

    def api_pick(self, n, tab_id=None, title=None, mode=None):
        st = self.strip(n)
        if not st: raise ValueError(f"strip {n} isn't set up")
        if mode == "wait":
            st.picked, st.waiting, st.wait_since = None, True, time.time()
            self.link.clicks.clear()
        elif mode == "clear":
            st.picked, st.waiting = None, False
        else:
            if not self.link.connected: raise ValueError("the Chrome extension isn't connected")
            t = self.link.tabs.get(str(tab_id)) if tab_id is not None else None
            if t is None and title:
                tl = title.lower()
                hits = [x for x in self.link.tabs.values() if tl in (x.get("title") or "").lower() or tl in (x.get("url") or "").lower()]
                hits.sort(key=lambda x: (not x.get("audible"), not x.get("active")))
                t = hits[0] if hits else None
            if t is None: raise ValueError("no open Chrome tab matches that")
            st.waiting, st.picked = False, {"id": t["id"], "url": t.get("url"), "title": t.get("title")}
            self.adopt(self.tab_ent(t), st)
        self.state_dirty = self.status_due = True
        self.sync_pick_leds()
        return {"strip": n, "waiting": st.waiting, "picked": (st.picked or {}).get("title")}

    def api_reload_extension(self):
        if not self.link.connected: raise ValueError("no browser extension is connected")
        self.link.send({"type": "reload"})
        return {"reloading": True}

    ASK_STARTS = 20                                           # s from sending a question to Claude Code's "off"

    def api_light(self, state):
        """Claude Code's hooks send off (a prompt was submitted), waiting and done. A spoken question whose answer was
        read out loud doesn't light "done": hearing the answer already says so. The hooks don't say which session they
        come from, so a question counts as Claude Code's when an "off" follows right after it was sent."""
        if state == "failed":                                 # StopFailure hook: the turn died on an API error
            self.fail_t = time.time()                         # (usage limit, overload, auth): nothing will answer
            had = self.think
            self.think_stop("Claude Code stopped on an error")
            self.voice_code = self.voice_done = False; self.state_dirty = True
            if had: smc_chirp.play("error"); self.flash(had["note"], BLINK * 3)
            log.info("Claude light: off, the turn ended on an error")
            return self.set_light("off")
        self.think_hook(state)
        if state == "off":
            self.voice_done, self.voice_end = False, 0.0     # a new prompt: its "done" counts
            if time.time() - self.ask.sent_t < self.ASK_STARTS: self.voice_code = True
            self.state_dirty = True
        elif state == "waiting" and time.time() - getattr(self, "fail_t", 0.0) < 120:
            log.info("Claude light: ignored a reminder after an error")       # it isn't really waiting on you
            return {"light": self.light, "enabled": self.light_enabled}
        elif state == "waiting" and time.time() - self.voice_end < 120:
            log.info("Claude light: ignored a reminder after a spoken answer")   # "waiting for your input", a minute later
            return {"light": self.light, "enabled": self.light_enabled}
        elif state == "done" and self.voice_done:
            self.voice_code = self.voice_done = False; self.voice_end = time.time(); self.state_dirty = True
            log.info("Claude light: stays off, the answer was spoken")
            if self.light == "waiting": self.set_light("off")
            return {"light": self.light, "enabled": self.light_enabled}
        return self.set_light(state)

    def voice_on_strip(self):
        """True when a strip controls the voice (this process' own sound), so speaking must leave its level alone."""
        own = (pid_exe(os.getpid()) or "").lower()
        return any(str(s.get("target", "")).lower() == own for s in self.cfg.get("strips", {}).values() if isinstance(s, dict))

    def api_speak(self, text, stop=False):
        if stop: self.speaker.stop(); return {"speaking": False}
        n = self.say_answer(text)
        self.last_answer = str(text)
        self.voice_done = self.voice_code; self.state_dirty = True
        if self.think and not self.think["code"]: self.think_stop()      # a normal chat: this is the answer
        self.start_follow()
        return {"speaking": True, "characters": n, "output": self.current_output(ask=False)}

    def words_in(self, x):
        """What sound x says, from the "hey Claude" recognizer; None when that can't tell (off, or Windows' one)."""
        e = self.wake and self.wake.ears
        if not e or not getattr(e, "can", False): return None
        try: return e.hear(x, "-")[2]
        except Exception as e: log.info("follow-up: the recognizer didn't answer (%s)", e); return None

    def start_follow(self):
        """After the answer, listen for a reply and send it: with follow_up = true in [voice] or on an ask_claude button
        ("trial" = only log the verdict), and always while "hey Claude" is on ([wake] follow_secs, 0 = don't). With the sound on
        headphones their own microphone opens only once the answer is over, because it spoils what they play; the time
        to reply starts when it's live ([wake] follow_secs_headphones, else follow_secs)."""
        if self.follow: self.follow.stop(); self.follow = None
        name, a = next(((n, x) for n, x in self.cfg.get("buttons", {}).items() if x.get("action") == "ask_claude" and x.get("follow_up")), (None, None))
        w = self.cfg.get("wake") or {}
        if not a and self.wake_live():
            name, a = self.wake_button()
            if a: a = {**a, "follow_up": True}
        if not a: return
        a = {"follow_secs": w.get("follow_secs", 5), **a}     # the Voice tab's slider, also with "hey Claude" off
        if float(a["follow_secs"]) <= 0: return
        on_hp = bool(smc_ask.HEADPHONES.search(self.current_output(ask=False) or ""))
        secs = float(w.get("follow_secs_headphones", a["follow_secs"]) if on_hp else a["follow_secs"])
        if secs <= 0: return
        use = smc_wake.usable if on_hp else lambda n: True
        late = (lambda n: bool(smc_ask.HEADPHONES.search(n))) if on_hp else lambda n: False
        def cue(kind):
            if on_hp: self.cue_go = kind                      # needs the normal volume first (bridge thread)
            else: smc_chirp.play(kind)
        live = a["follow_up"] != "trial"
        def send(given):
            self.follow_go = (NAME_TO_NOTE[name], {**a, "app": "current"}, given)         # picked up on the bridge thread
            started = []
            def active():
                if self.ask.hands_free(): started.append(1)
                return self.ask.hands_free() or (not started and time.time() - t0 < 3)
            t0 = time.time()
            return active, self.ask.finish
        def verdict(mic, secs, det):
            margins = ", ".join(f"{n} {v:+.0f} dB" if v > -99 else f"{n} quiet" for n, v in det.best.items())
            log.info("follow-up%s: %s (loudest against the speakers: %s)", "" if live else " trial, nothing sent", f"a voice after {secs:.1f} s through {mic}" if mic else f"no voice in {secs:.0f} s", margins)
        run = self.speaker.run                                # only this answer: one it cuts off ends a moment earlier
        self.follow = smc_follow.FollowUp(lambda: run is not None and self.speaker.talking is run, verdict, secs, send if live else None,
                                           cue if live and a.get("chirp", True) is not False else lambda kind: None, use, late, self.words_in)
        if isinstance(w.get("silence"), (int, float)): self.follow.SILENCE = max(1.0, min(15.0, float(w["silence"])))

    notice = False                                           # what is being said is the mixer's own message

    def say_answer(self, text, notice=False):
        self.notice = notice
        a = next((x for x in self.cfg.get("buttons", {}).values() if x.get("action") == "ask_claude" and x.get("speak")), {})
        try:                                                 # the Claude window's own strip counts too
            e = self.app_ent("claude.exe")
            if self.ent_mute_get(e): self.ent_mute_set(e, False); log.info("unmuted the Claude app for the answer"); self.sync_leds()
        except Exception as ex: log.warning("unmuting Claude: %s", ex)
        if self.hp_call(): self.hp_ok, self.hp_used, self.speak_after = False, time.time(), time.time() + 3
        n = self.speaker.say(text, a.get("voice"), a.get("rate", 1), own_volume=not self.voice_on_strip())
        log.info("speaking %d characters on %s", n, self.current_output(ask=False))
        return n

    def start_wake(self):
        """[wake] mode = "on": "hey Claude" starts a question; "trial": only log it. button = the ask_claude button whose
        settings and light it uses (default the first one), app = where it goes (default "same": always one chat)."""
        w = self.cfg.get("wake") or {}
        # the switch (Launcher, wake_toggle button) decides; editing mode in the config sets the switch
        if w.get("mode") != self.wake_mode: self.wake_mode, self.wake_enabled, self.state_dirty = w.get("mode"), w.get("mode") in ("on", "trial"), True
        num = lambda k, d, lo, hi: max(lo, min(hi, float(w[k]))) if isinstance(w.get(k), (int, float)) else d
        if self.wake:                                        # these need no new recognizer
            self.wake.SILENCE, self.wake.FIRST = num("silence", 4.0, 1, 15), num("first_secs", 7.0, 2, 30)
            self.wake.command = WakeCommand(self) if w.get("commands", True) else None
        key = (w.get("mode"), w.get("threshold", 0), self.wake_words(), w.get("model", "tiny.en"), self.wake_enabled)
        if key == self.wake_cfg or self.learn: return
        self.wake_cfg = key
        if self.wake: self.wake.stop(); self.wake = None
        if self.wake_enabled:
            self.wake = smc_wake.Wake(self.wake_word, self.wake_busy, float(w.get("threshold", 0)), on_other=self.wake_other,
                                       command=WakeCommand(self) if w.get("commands", True) else None, words=self.wake_words(), model=w.get("model", "tiny.en"), headphones=lambda: self.hp_ok)

    def wake_words(self):
        got = (self.cfg.get("wake") or {}).get("words") or []
        return tuple(x for x in (" ".join(re.findall(r"[a-z']+", str(w).lower())) for w in ([got] if isinstance(got, str) else got)) if x) or smc_wake.WORDS

    def end_preview(self):
        if self.preview_until: self.preview_until = 0.0; self.unduck(list(self.ducked))

    def wake_live(self): return self.wake_enabled and (self.cfg.get("wake") or {}).get("mode") != "trial"

    def set_wake(self, on):
        """The "hey Claude" switch. Says so out loud; its button lights up once for on and three times for off."""
        self.wake_enabled = bool(on); self.state_dirty = self.status_due = True
        self.start_wake()
        if not on and self.follow and self.follow.open: self.follow.stop()
        log.info("hey Claude: switched %s", "on" if on else "off")
        for n, a in self.cfg.get("buttons", {}).items():
            if a.get("action") == "wake_toggle": self.flash(NAME_TO_NOTE.get(n), WAKE_ON if on else WAKE_OFF)
        # it must not start with "hey Claude": on speakers the microphones hear this too
        try: self.say_answer(f"Listening for {self.wake_words()[0].title()} is " + ("on." if on else "off."), notice=True)
        except Exception as e: log.warning("hey Claude, saying it's %s: %s", "on" if on else "off", e)
        return {"enabled": self.wake_enabled}

    def wake_busy(self): return bool(self.ask.busy() or (self.taps_q and self.taps_q.alive()) or self.asking() or self.follow_go)

    def wake_other(self, mic, conf, text):
        """Only near misses go in the log, never what else is said in the room."""
        if smc_wake.near(text, self.wake_words()): log.info("hey Claude: not it, sounded like %r (%.2f, %s)", text, conf, mic)

    def wake_button(self):
        """(name, settings) of the ask_claude button "hey Claude" borrows its settings and light from, or (None, None)."""
        w, have = self.cfg.get("wake") or {}, {n: a for n, a in self.cfg.get("buttons", {}).items() if a.get("action") == "ask_claude" and n in NAME_TO_NOTE}
        name = w.get("button") if w.get("button") in have else next(iter(have), None)
        return name, have.get(name)

    def wake_word(self, scores, text):
        """Runs on the wake word's thread. Returns what starts the question, or None to ignore it."""
        why = "Claude is talking" if self.speaker.talking else "a question is being asked" if self.wake_busy() or (self.follow and self.follow.open) else \
              "restarting" if self.restart_pending else "trial, nothing started" if not self.wake_live() else ""
        name, button = self.wake_button()
        if not name: why = why or "no ask_claude button to take the settings from"
        log.info("hey Claude: heard it (%s)%s, sound was playing: %s", ", ".join(f"{n} {s:.2f}" for n, s in scores.items()),
                 f", ignored: {why}" if why else "", ", ".join(self.wake_playing()) or "none")
        if why: return None
        a = {**button, "app": (self.cfg.get("wake") or {}).get("app", "same"), "how": f"hands-free, by saying {self.wake_words()[0].title()}"}
        self.quick.quiet()
        if a.get("chirp", True) is not False:
            if self.hp_call(): a["late_chirp"] = True         # needs the normal volume first (bridge thread)
            else: smc_chirp.play("start")
        self.early_go = a                                     # the sound goes down now (bridge thread)
        return self.free_take(name, a)

    def free_take(self, name, a, what="hey Claude"):
        """What smc_wake and smc_taps call with their open microphones to start a question with button name's light."""
        def take(given):
            t0, started = time.time(), []
            if self.early_until: self.early_until = t0 + 4    # if the question doesn't start, the sound comes back
            self.follow_go = (NAME_TO_NOTE[name], a, given)   # picked up on the bridge thread
            def active():
                if self.ask.hands_free(): started.append(1)
                return self.ask.hands_free() or (not started and time.time() - t0 < 3)
            def drop():
                log.info("%s: nothing was said after it", what)
                self.ask.dropped = True; self.ask.up.set()
                if self.ask_chirp: self.ask_drop_at = time.time() + 0.45       # after the stop cue
            return active, lambda: self.ask.state == "listening", self.ask.finish, drop
        return take

    def tap_hands(self, app):
        """When a play/pause reached app's pages from outside (the headphones), or None if app isn't a linked browser."""
        stem = next((e.removesuffix(".exe") for e in self.link.live_exes if e.removesuffix(".exe") in app.lower()), None)
        return None if stem is None else [t for t, s in list(self.link.hands) if s == stem]

    def taps_go(self, app):
        """Two double taps on the headphones ([wake] taps = true, tap_button = the ask button it copies, default rec7)."""
        w = self.cfg.get("wake") or {}
        if w.get("taps") is not True: return
        hp = [n for n in self.audio.devices if smc_ask.HEADPHONES.search(n)]
        why = "no headphones connected" if not hp else "a question is being asked" if self.wake_busy() or (self.taps_q and self.taps_q.alive()) else "restarting" if self.restart_pending else \
              "no mixer" if not self.inp else "the mixer paused it itself" if self.ask_paused or time.time() - self.ask_end_t < 4 else ""
        name, button = self.wake_button()
        have = self.cfg.get("buttons", {}).get(w.get("tap_button", "rec7")) or {}
        if have.get("action") == "ask_claude": name, button = w.get("tap_button", "rec7"), have
        if not name: why = why or "no ask_claude button to take the settings from"
        log.info("headphone taps: %s toggled twice%s", app, f", ignored: {why}" if why else "")
        if why: return
        a = {**button, "how": "hands-free, by tapping my headphones"}
        self.speaker.stop(); self.quick.quiet()
        if self.follow: self.follow.stop()
        self.hp_last = time.time()                            # from here on they're in call mode
        def cue():
            self.hp_last = time.time()
            if a.get("chirp", True) is not False:
                if self.hp_call(): a["late_chirp"] = True     # needs the normal volume first (bridge thread)
                else: smc_chirp.play("start")
            self.early_go = a
        ask = self.free_take(name, a, "headphone taps")
        def take(given): self.hp_last = time.time(); return ask(given)                 # still in call mode after the wait for a voice
        def nothing():
            self.hp_last = time.time()
            try: self.api.call(self.end_early)                # the sound comes back (bridge thread)
            except Exception as e: log.warning("headphone taps, putting the sound back: %s", e)
        self.taps_q = q = smc_taps.Question(cue, take, nothing, self.words_in)
        if isinstance(w.get("silence"), (int, float)): q.SILENCE = max(1.0, min(15.0, float(w["silence"])))

    def wake_playing(self):
        """Apps making sound right now, to tell a false alarm from a stream apart from a real one."""
        return sorted({s["exe"] for s in (self.last_status or {}).get("sessions", []) if s.get("active")})

    def api_ask_new(self):
        """The next question starts a new chat, and later ones stay in it."""
        self.ask.new_chat(); self.status_due = True
        return {"ask_chat": None}

    def api_ask_follow(self):
        """The next same-chat question goes to whatever the Claude app is showing (e.g. a Code session you opened)."""
        self.ask.follow_code = True; self.state_dirty = self.status_due = True
        return {"follow_open": True}

    def api_wake(self, on): return self.set_wake(on)

    def api_ask_level(self, v):
        self.turn_keep(max(0, min(100, float(v))) - (self.KEEP if self.ask_keep is None else self.ask_keep)); return {"ask_keep": self.ask_keep}

    def api_voice_test(self): self.say_answer("This is how I sound. Your timer for the pasta is done, and it's 18 degrees outside.", notice=True); return {}
    def api_play(self, name):
        if not str(name).strip(): raise ValueError("play what?")
        return {"playing": self.quick.run(("song", str(name).strip()))}
    def api_scene(self, key):
        if key not in self.quick.scenes(): raise ValueError("no such scene")
        return {"done": self.quick.run(("scene", key))}

    def api_light_enabled(self, on):
        return self.set_light_enabled(on)

    def api_output(self):
        return {"output": self.cycle_output()}

    def api_restart(self):
        self.restart_pending = time.time() + 0.5          # let the HTTP reply go out before the bridge exits
        return {"restarting": True}

    def do_restart(self):
        log.info("restarting on request")
        if self.quieted: self.quiet_speakers(False)
        if self.ducked: self.duck_headphones(False)
        self.ask.desk.mic_back()
        self.save_state()
        self.close_ports()
        if os.environ.get("SMC_SUPERVISED"):
            os._exit(EXIT_RESTART)
        script = os.path.abspath(__file__)
        subprocess.Popen([sys.executable, script, "--after", str(os.getpid())], cwd=HERE,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        os._exit(0)

    # ----- once a second -----
    def tick(self):
        if self.ask.sent_new and not self.ask.busy() and time.time() - self.ask_learn_t > 5:
            self.ask_learn_t = time.time()
            threading.Thread(target=self.ask.learn_chat, daemon=True).start()
        if self.reset_armed and time.time() - self.reset_armed > 1.5:     # not pressed twice in time: disarm
            self.reset_armed = 0; self.led(self.reset_note, False)
        if self.soloed or self.solo_muted:
            try: self.apply_solo()
            except Exception as ex: log.warning("solo: %s", ex)
        if self.link.connected:                          # keep picked tabs pointing at live tabs
            for st in self.strips.values():
                p = st.picked
                if not p: continue
                t = self.link.tabs.get(p.get("id"))
                if t:
                    p["url"], p["title"], st.missing_t = t.get("url"), t.get("title"), 0.0
                    continue
                m = next((x for x in self.link.tabs.values() if p.get("url") and x.get("url") == p.get("url")), None)
                if m:                                    # same page under a new id (browser restarted, tab moved)
                    st.picked, st.missing_t = {"id": m["id"], "url": m.get("url"), "title": m.get("title")}, 0.0
                    self.state_dirty = True
                    continue
                # Not there right now. Its browser may be closed, restarting or still restoring its tabs, so the
                # pick is only dropped once that browser has been linked for 30 s without the tab coming back.
                stem = re.sub(r"\d+$", "", str(p.get("id", "")).split(":")[0])
                up = any(c["got_state"] and re.sub(r"\d+$", "", cid) == stem for cid, c in list(self.link.conns.items()))
                if not up:
                    st.missing_t = 0.0
                    continue
                st.missing_t = st.missing_t or time.time()
                if time.time() - st.missing_t > 30:
                    log.info("strip %s: picked tab is gone", st.n)
                    st.picked, st.missing_t = None, 0.0
                    self.state_dirty = True
        try: self.normalize_linked()
        except Exception as ex: log.warning("normalize: %s", ex)
        for n in range(1, 9):
            st = self.strip(n)
            if not st: continue
            try:
                ents = self.strip_ents(st)
                for e in ents:
                    if not self.adopt(e, st): continue
                    if self.ent_sig(e) != e.sig:         # app relaunched, Chrome reconnected, ...
                        self.ent_apply(e)
                    elif e.kind != "tab":
                        cur = self.ent_get(e)
                        if cur is not None: e.vol = cur  # someone changed it outside the mixer
                st.keys = tuple(e.key for e in ents)
            except Exception as ex:
                log.warning("strip %s: %s", n, ex)
        if self.state_dirty and time.time() - self.state_t > 2:
            self.save_state()
        self.write_status()

    def save_state(self):
        self.state_t, self.state_dirty = time.time(), False
        picked = {str(n): st.picked for n, st in self.strips.items() if st.picked}
        try: _atomic_json(STATE_PATH, {"picked": picked, "apps": sorted(self.controlled_apps),
                                       "light_enabled": self.light_enabled, "wake_enabled": self.wake_enabled, "wake_mode": self.wake_mode, "quieted": sorted(self.quieted), "ask_chat": self.ask.chat,
                                       "ask_follow_code": self.ask.follow_code, "ask_sent_new": self.ask.sent_new,
                                       "mic_back": self.ask.desk.swapped, "ask_keep": self.ask_keep, "timers": self.quick.timers, "ducked": self.ducked,
                                       "voice_code": self.voice_code, "voice_done": self.voice_done, "think": self.think, "last_answer": self.last_answer})
        except Exception as ex: log.warning("state save: %s", ex)

    def ent_playing(self, e):
        """Is sound actually coming out of this target right now?"""
        try:
            if e.kind == "tab":
                return bool((self.link.tabs.get(e.ref) or {}).get("audible"))
            if e.kind == "app":
                return any(s.State == 1 for s in self._sessions(e.ref))
            if e.key == "ep:mic":
                return False
            return any(s.on_default and s.State == 1 for _, _, s in self.audio.sessions)   # the default output
        except Exception:
            return False

    def update_knob_leds(self):
        """Strips playing sound above 0% (and not muted). Shown as the knob LED in the Launcher only:
        the mixer's LEDs under the knobs are fader soft-takeover indicators that can only blink, and
        They are left off (see CLAUDE.md)."""
        lit = []
        for n in range(1, 9):
            st = self.strips.get(n)
            on = False
            if st and not st.waiting:
                for k in st.keys:
                    e = self.ents.get(k)
                    if e and (e.vol or 0) > 0.005 and not self.ent_mute_get(e) and self.ent_playing(e):
                        on = True; break
            if on: lit.append(n)
        return lit

    def write_status(self):
        r = lambda v: None if v is None else round(v, 3)
        screens.refresh_windows()
        apps = {}                                        # one row per app: playing on any output, its level in
        for exe, pid, s in self.audio.sessions:          # Windows on the current output, outputs where it's silenced
            a = apps.setdefault(exe, {"exe": exe, "active": False, "monitor": screens.exe_mon.get(exe),
                                      "volume": None, "muted": False, "silent_on": []})
            if s.State == 1: a["active"] = True
            vol, muted = s.level
            if s.on_default and a["volume"] is None and vol is not None:
                a["volume"], a["muted"] = r(vol), bool(muted)
            if vol is not None and (vol < 0.005 or muted):
                name = self.audio.device_name(s.dev)
                if name not in a["silent_on"]: a["silent_on"].append(name)
        sessions = list(apps.values())
        strips = {}
        for n, st in self.strips.items():
            ents = [self.ents[k] for k in st.keys if k in self.ents]
            e0 = ents[0] if ents else None
            strips[str(n)] = {"target": st.target, "waiting": st.waiting,
                              "picked": (st.picked or {}).get("title") if st.picked else None,
                              "fader": r(st.last_fader), "volume": r(e0.vol) if e0 else None,
                              "step": float((self.strip_cfg(n) or {}).get("step", 0.01)), "curve": self.strip_curve(n),
                              "controls": [e.label for e in ents], "kinds": [e.kind for e in ents]}
        chrome = {"connected": self.link.connected, "browsers": self.link.browser_names, "tabs": [],
                  "versions": {c["name"]: c.get("version") for c in list(self.link.conns.values()) if c["got_state"]}}
        if self.link.connected:
            wm = self.link.window_monitors()
            used = {e.ref for e in self.ents.values() if e.kind == "tab"}
            for t in self.link.tabs.values():
                if t.get("audible") or t.get("active") or t["id"] in used:
                    chrome["tabs"].append({"id": t["id"], "browser": t.get("browser"), "title": t.get("title"), "audible": t.get("audible"),
                                           "active": t.get("active"), "vol": t.get("vol"), "mode": t.get("mode"),
                                           "found": t.get("found"), "monitor": (wm.get(t["window"]) or (None,))[0],
                                           "window": t.get("window")})
        bi = self.ble.info or {}
        data = {"connected": self.inp.name if self.inp else None,
                "via": self.via if self.inp else None,
                "conn_mode": self.conn_mode(),
                "bluetooth": {"paired": bool(self.ble.info), "connected": bool(bi.get("connected")),
                              "available": smc_ble.HAVE_MIDI, "note": smc_ble.MISSING},
                "battery": {"level": bi.get("battery"), "time": bi.get("battery_time"),
                            "live": bool(bi.get("connected")), "estimate": self.batt.estimate()}
                           if bi.get("battery") is not None else None,
                "monitors": [{k: v for k, v in m.items() if k != "_h"} for m in screens.monitors],
                "brightness": {str(n): v for n, v in sorted(brightness.pct.items())},
                "devices": sorted(self.audio.devices), "sessions": sessions, "strips": strips, "chrome": chrome,
                "leds": sorted(NOTES.get(n, f"note{n}") for n, on in self.leds.items() if on),
                "knob_leds": self.update_knob_leds(),
                "soloed": sorted(self.soloed), "paused": sorted(self.paused), "light": self.light,
                "light_enabled": self.light_enabled, "wake_enabled": self.wake_enabled, "ask_keep": self.KEEP if self.ask_keep is None else self.ask_keep, "timers": self.voice.timers(), "quick_last": self.quick.last, "wake_words": list(self.wake_words()), "ask_chat": self.ask.chat,
                "output": next((nm for nm, i in self.audio.device_ids.items() if i == self.audio.default_id), None)}
        if data != self.last_status:
            self.last_status = data
            self.status_snapshot = {**data, "updated": time.strftime("%Y-%m-%dT%H:%M:%S"), "config_path": CFG_PATH}
            try: _atomic_json(STATUS_PATH, {**data, "updated": time.strftime("%Y-%m-%dT%H:%M:%S")})
            except Exception as ex: log.warning("status write: %s", ex)

    def run(self):
        log.info("bridge started%s", " (learn mode)" if self.learn else "")
        while True:
            try:
                self._run()
            except Exception:
                log.exception("main loop error, carrying on")
                self.close_ports()
                time.sleep(0.5)

    def _run(self):
        last_slow = 0
        last_msg = 0      # last time the mixer sent anything; poll fast only while it is being used
        while True:
            now = time.time()
            if now - last_slow > 1.0:
                last_slow = now
                self.load_cfg()
                self.start_wake()
                try:
                    if not self.ensure_ports():
                        if not self.learn:
                            self.lost_t = self.lost_t or time.time()
                            # USB only: reset volumes after 2 s. Bluetooth possible: give it 15 s to take over.
                            grace = 15 if (self.conn_mode() != "usb" and self.ble.possible()) else 2
                            if not self.released:
                                if time.time() - self.lost_t >= grace: self.release("isn't connected")
                            else: self.release_tick()
                        for _ in range(20): self.service(); time.sleep(0.05)
                        continue
                    self.lost_t = None
                    try: self.batt.add(self.ble.info, self.via, sum(1 for on in self.leds.values() if on))
                    except Exception as e: log.warning("battery log: %s", e)
                    if self.released:
                        self.released = False
                        log.info("mixer back: volumes follow the faders again once they move")
                    self.audio.refresh()
                    if not self.learn:
                        self.tick()
                        self.sync_leds()
                except Exception as e:
                    log.warning("slow tick: %s", e)
            if not self.inp:
                for _ in range(10): self.service(); time.sleep(0.05)
                continue
            self._faders = {}
            try:
                for msg in self.inp.iter_pending():
                    last_msg = time.time()
                    try: self.handle(msg)
                    except Exception as e: log.exception("handler: %s", e)
                for idx, p in self._faders.items():
                    try: self.on_fader(idx, p)
                    except Exception as e: log.exception("fader: %s", e)
                if not self.learn: self.drain_clicks()
            except Exception as e:
                log.warning("port error, reconnecting: %s", e)
                try: gone = not self._pick(mido.get_input_names())
                except Exception: gone = True
                self.close_ports(gone=gone)
            self.service()
            # 200 Hz while faders/knobs are moving (and for 2 s after), 40 Hz when idle. Polling at 200 Hz
            # all the time kept about a quarter of a CPU core busy for nothing.
            time.sleep(0.005 if time.time() - last_msg < 2.0 else 0.025)

    def service(self):
        """Work that must happen on this thread even when the mixer is unplugged."""
        self.api.drain()
        if not self.learn:
            try: self.quick.drive(bool(self.speaker.busy() or self.ask.busy() or self.asking() or (self.follow and self.follow.open)))
            except Exception as ex: log.warning("timers: %s", ex)
        if self.status_due and time.time() - self.status_t > 0.1 and not self.learn:
            self.status_due, self.status_t = False, time.time()
            try: self.write_status()
            except Exception as e: log.warning("status: %s", e)
        if self.out and not self.learn:
            try: self.drive_light()
            except Exception as ex: log.warning("status light: %s", ex)
        if not self.learn:
            if not self.inp: self.ask.cancel()               # the release can't arrive any more
            try: self.drive_hp(time.time()); self.drive_cue(time.time()); self.drive_follow(); self.drive_ask(); self.drive_think(); self.drive_speak_light()
            except Exception as ex: log.warning("ask claude: %s", ex)
        if self.restart_due(): self.do_restart()

    def restart_due(self):
        """A requested restart waits until a question being asked has been sent: on Dec 12 2026 one cut a question off
        mid-sentence and left Claude's dictation running."""
        return bool(self.restart_pending and time.time() >= self.restart_pending and not self.asking() and not self.ask.busy()
                    and not self.follow_go and not (self.follow and self.follow.open))

# Flash patterns for the Claude light on/off button: (lit, seconds) steps, then dark.
LIGHT_ON_PATTERN = [(True, 0.12), (False, 0.12)] * 3     # three quick blinks: feature switched on
LIGHT_OFF_PATTERN = [(True, 0.9)]                         # one long flash: feature switched off
BLINK = [(True, 0.25), (False, 0.25)]                     # one countable blink (0.5 s), for feedback flashes

# "hey Claude" switch. Dark first, until the finger is off the button, and slow enough to count
WAKE_ON = [(False, 0.5), (True, 1.5)]
WAKE_OFF = [(False, 0.5)] + [(True, 0.4), (False, 0.4)] * 3

EXIT_RESTART, EXIT_ALREADY_RUNNING = 75, 3
_mutexes = []
def single_instance(name="smc_bridge_mutex"):
    h = ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\" + name)
    _mutexes.append(h)                                    # keep the handle for the life of the process
    return ctypes.windll.kernel32.GetLastError() != 183

def supervise():
    """Watcher: runs the bridge as a child process and starts it again if it ever stops. Uncaught errors and
    native crashes from the child land in smc_crash.log (the bridge has no console to print them to)."""
    if not single_instance("smc_supervisor_mutex"):
        log.info("watcher already running"); return
    crash = open(os.path.join(HERE, "smc_crash.log"), "a", buffering=1, encoding="utf-8", errors="replace")
    delay = 1
    log.info("watcher started")
    while True:
        t0 = time.time()
        crash.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} bridge starting\n")
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--child"], cwd=HERE,
                             stdout=crash, stderr=crash, env={**os.environ, "SMC_SUPERVISED": "1"},
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        code = p.wait()
        ran = time.time() - t0
        if code == EXIT_RESTART:
            delay = 1; continue
        if code == EXIT_ALREADY_RUNNING:
            time.sleep(10); continue                     # an older bridge still holds the lock
        delay = 2 if ran > 60 else min(delay * 2, 60)
        log.error("bridge stopped unexpectedly (exit code %s after %.0f s); restarting in %s s, details in smc_crash.log",
                  code, ran, delay)
        crash.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} bridge exited with code {code}\n")
        time.sleep(delay)

def detach():
    """Relaunch the watcher through Windows Management (WMI), which creates it outside whatever started us.
    Processes started from the Claude app's tools (or a terminal) belong to a job that Windows kills when that
    app closes or updates; that is what took the bridge down on Oct 29 at 13:34. A process WMI creates is
    owned by the WMI service instead, so it outlives the app that asked for it."""
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(w): exe = w                            # never open a console window
    cmd = f'"{exe}" "{os.path.abspath(__file__)}" --detached'
    ps = ("$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=$env:SMC_CMD; "
          "CurrentDirectory=$env:SMC_DIR}; [Console]::Out.Write($r.ReturnValue)")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                             text=True, timeout=30, env={**os.environ, "SMC_CMD": cmd, "SMC_DIR": HERE},
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        if out == "0":
            return True
        log.warning("couldn't detach the watcher (WMI returned %r); running it in place", out)
    except Exception as e:
        log.warning("couldn't detach the watcher (%s); running it in place", e)
    return False

if __name__ == "__main__":
    learn = "--learn" in sys.argv
    if "--after" in sys.argv:
        try: psutil.Process(int(sys.argv[sys.argv.index("--after") + 1])).wait(15)
        except Exception: pass
    if not learn and "--child" not in sys.argv:
        if "--detached" not in sys.argv and "--no-detach" not in sys.argv and detach():
            sys.exit(0)
        supervise(); sys.exit(0)
    if not learn and not single_instance():
        log.info("already running, exiting"); sys.exit(EXIT_ALREADY_RUNNING)
    if os.environ.get("SMC_SUPERVISED"):
        import faulthandler
        faulthandler.enable(sys.stderr)                   # native crashes -> smc_crash.log
        threading.excepthook = lambda a: log.error("thread %s crashed", a.thread.name if a.thread else "?",
                                                   exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    Bridge(learn).run()
