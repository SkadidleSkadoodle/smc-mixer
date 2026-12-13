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
        self._wake = threading.Event()
        self._scan(full=True)       # first scan before the bridge starts handling the mixer
        threading.Thread(target=self._loop, daemon=True, name="audio-scan").start()

    def _scan(self, full=False):
        spk = mic = None
        default_id = self.default_id
        try:
            d = AudioUtilities.GetSpeakers()
            default_id = getattr(d, "id", None) or d.GetId()   # pycaw returns a wrapper with .id
            spk = _endpoint(d)
        except Exception as e: log.warning("speaker endpoint: %s", e)
        try: mic = _endpoint(AudioUtilities.GetMicrophone())
        except Exception as e: log.warning("mic endpoint: %s", e)
        if full or self._rescan or default_id != self.default_id or not self._outputs:
            self._rescan = False
            devs, ids, outs = {}, {}, {}
            try:
                try: lst = AudioUtilities.GetAllDevices(data_flow=0, device_state=1)   # active outputs only
                except TypeError: lst = AudioUtilities.GetAllDevices()
                for d in lst:
                    try:
                        if str(d.state).endswith("Active") and d.id.startswith("{0.0.0."):
                            devs[d.FriendlyName] = d.EndpointVolume
                            ids[d.FriendlyName] = d.id
                            outs[d.id] = d
                    except Exception:
                        pass
                self.devices, self.device_ids, self._outputs = devs, ids, outs
            except Exception as e:
                log.warning("output device list: %s", e)
        ss = []
        for dev_id, d in sorted(self._outputs.items(), key=lambda kv: kv[0] != default_id):
            try:
                # a fresh session manager every time: a kept one doesn't reliably list sessions opened later
                mgr = d._dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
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

    async def _session(self, app):
        if self.mgr is None:
            from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
            self.mgr = await M.request_async()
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

    def command(self, app, key):
        try:
            ok = self._run(self._cmd(app, key))
            if not ok: log.info("media %s -> %s: app not playing media or refused", key, app)
            return ok
        except Exception as e:
            log.warning("media %s -> %s: %s", key, app, e); return False

    def playing(self, app):
        try: return self._run(self._playing(app), 1.0)
        except Exception: return None

smtc = Smtc()
import smc_speak                                     # reads Claude's answers out loud
import smc_ask                                       # hold-to-talk button for the Claude app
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

# ---------- bridge ----------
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
        self.ask.on_chat = lambda: setattr(self, "state_dirty", True)
        self.ask_quiet_on = True                              # this question mutes the speakers while it listens
        self.ask_quiet_done, self.ask_learn_t = False, 0
        self.quieted = set(saved.get("quieted", []))         # outputs muted for a question, to be unmuted again
        self.speaker = smc_speak.Speaker()
        self.ask_unmuted = False                              # the mic was muted before the question: mute it again after
        self._norm_log = {}                                   # exe -> last time its Windows level was put back

    def load_cfg(self):
        try:
            m = os.path.getmtime(CFG_PATH)
            if m == self.cfg_mtime: return
            with open(CFG_PATH, "rb") as f:
                self.cfg = tomllib.load(f)
            self.cfg_mtime = m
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
        if self.out and self.leds.get(note) != on:
            self.out.send(mido.Message("note_on", note=note, velocity=127 if on else 0))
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
        name = NOTES.get(note, f"note{note}")
        if self.learn:
            if down: print(name)
            return
        a = self.cfg.get("buttons", {}).get(name, {})
        if a.get("action") == "ask_claude":                   # needs the release too
            if down: self.ask_press(note, a)
            elif note == self.ask.note: self.ask.release()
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

    def ask_press(self, note, a):
        self.speaker.stop()                                  # pressing it also cuts off the last answer
        if not self.ask.press(note, a): return               # still busy with the last question
        self.ask_quiet_on = a.get("mute_speakers", True) is not False
        try:
            if self.audio.get_mute("mic"):
                self.audio.set_mute("mic", False); self.ask_unmuted = True
        except Exception as e: log.warning("ask claude, unmuting the mic: %s", e)

    def quiet_speakers(self, on):
        """Mute every output except headphones while Claude listens, so the mic only hears you. Outputs you had
        already muted are left alone. What was muted is saved at once, so a crash can't leave it that way."""
        before = set(self.quieted)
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

    def drive_ask(self):
        listening = self.ask.state == "listening" and not self.ask.up.is_set()
        if listening and self.ask_quiet_on:
            if not self.ask_quiet_done: self.ask_quiet_done = True; self.quiet_speakers(True)
        else:
            self.ask_quiet_done = False
            if self.quieted: self.quiet_speakers(False)
        if self.ask.note is None: return
        self.led(self.ask.note, self.ask.led())
        if self.ask.state in ("opening", "listening"): return
        if self.ask_unmuted:
            self.ask_unmuted = False
            self.audio.set_mute("mic", True)
        if self.ask.state == "off" and not self.ask.busy(): self.ask.note = None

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
        elif act == "status_light_toggle":
            self.set_light_enabled(not self.light_enabled)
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
        if section not in ("device", "strips", "faders", "knobs", "buttons"):
            raise ValueError("section must be device, strips, faders, knobs or buttons")
        if not key or not re.fullmatch(r"[A-Za-z0-9_]+", key): raise ValueError("bad key")
        with open(CFG_PATH, "rb") as f:
            cfg = tomllib.load(f)
        sec = cfg.setdefault(section, {})
        if value is None: sec.pop(key, None)
        else: sec[key] = value
        text = dump_config(cfg)
        self._write_cfg_text(text)
        return {"section": section, "key": key, "value": value}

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

    def api_light(self, state):
        return self.set_light(state)

    def api_speak(self, text, stop=False):
        if stop: self.speaker.stop(); return {"speaking": False}
        a = next((x for x in self.cfg.get("buttons", {}).values() if x.get("action") == "ask_claude" and x.get("speak")), {})
        try:                                                 # the Claude window's own strip counts too
            e = self.app_ent("claude.exe")
            if self.ent_mute_get(e): self.ent_mute_set(e, False); log.info("unmuted the Claude app for the answer"); self.sync_leds()
        except Exception as ex: log.warning("unmuting Claude: %s", ex)
        n = self.speaker.say(text, a.get("voice"), a.get("rate", 1))
        log.info("speaking %d characters on %s", n, self.current_output(ask=False))
        return {"speaking": True, "characters": n, "output": self.current_output(ask=False)}

    def api_ask_new(self):
        """The next question starts a new chat, and later ones stay in it."""
        self.ask.new_chat(); self.status_due = True
        return {"ask_chat": None}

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
                                       "light_enabled": self.light_enabled, "quieted": sorted(self.quieted), "ask_chat": self.ask.chat})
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
                "light_enabled": self.light_enabled, "ask_chat": self.ask.chat,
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
        if self.status_due and time.time() - self.status_t > 0.1 and not self.learn:
            self.status_due, self.status_t = False, time.time()
            try: self.write_status()
            except Exception as e: log.warning("status: %s", e)
        if self.out and not self.learn:
            try: self.drive_light()
            except Exception as ex: log.warning("status light: %s", ex)
        if not self.learn:
            if not self.inp: self.ask.cancel()               # the release can't arrive any more
            try: self.drive_ask()
            except Exception as ex: log.warning("ask claude: %s", ex)
        if self.restart_pending and time.time() >= self.restart_pending:
            self.do_restart()

# Flash patterns for the Claude light on/off button: (lit, seconds) steps, then dark.
LIGHT_ON_PATTERN = [(True, 0.12), (False, 0.12)] * 3     # three quick blinks: feature switched on
LIGHT_OFF_PATTERN = [(True, 0.9)]                         # one long flash: feature switched off
BLINK = [(True, 0.25), (False, 0.25)]                     # one countable blink (0.5 s), for feedback flashes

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
