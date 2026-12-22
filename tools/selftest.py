r"""Offline checks for the bridge logic. No mixer or browser needed, and the real bridge can keep running:
the MIDI port, the web server and the Chrome link are never opened, and state/config go to a temp folder.

    python tools\selftest.py        (run from the repo root; prints PASS/FAIL per check, exit code 1 on failure)
"""
import logging, os, sys, tempfile, time, tomllib
logging.basicConfig(level=logging.INFO, format="      log: %(message)s", stream=sys.stdout)   # keeps smc_bridge.log clean
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import smc_web
smc_web.Api.start = lambda self: None
import smc_bridge as B

TMP = tempfile.mkdtemp(prefix="smc-selftest-")
B.STATE_PATH, B.STATUS_PATH, B.CFG_PATH = (os.path.join(TMP, n) for n in ("state.test", "status.test", "config.test"))
CFG = '''[device]
connection = "auto"
port_match = "SMC-Mixer"
[strips]
strip1 = { target = "Spotify.exe", step = 0.01, curve = 2 }
strip2 = { target = "monitor:1", step = 0.01, curve = 1.5 }
strip5 = { target = "tab", step = 0.01, curve = 1.5 }
[buttons]
mute1 = { action = "mute", target = "strip:1" }
select5 = { action = "pick_tab", strip = 5 }
play = { action = "media", hold = { action = "hibernate", secs = 3 }, key = "play_pause" }
[monitors]
order = ["2133x1333", "3440x1440"]
'''
def write_cfg(text):
    with open(B.CFG_PATH, "w", encoding="utf-8") as f: f.write(text)
    os.utime(B.CFG_PATH, (time.time(), time.time() + write_cfg.n)); write_cfg.n += 5    # always a new mtime
write_cfg.n = 0
write_cfg(CFG)

class FakeLink:
    def __init__(self, loop=None):
        self.conns, self.windows, self.tabs, self.sent, self.gone, self.generation = {}, [], {}, [], {}, 0
        self.clicks = B.collections.deque(maxlen=64)
    connected = property(lambda s: any(c["got_state"] for c in s.conns.values()))
    live_exes = property(lambda s: {c["exe"] for c in s.conns.values() if c["got_state"] and c["exe"]})
    linked_exes = property(lambda s: s.live_exes | {e for e, t in s.gone.items() if time.time() - t < 20})
    browser_names = property(lambda s: sorted(c["name"] for c in s.conns.values()))
    def send(self, m): self.sent.append(m)
    def window_monitors(self): return {}
    def link(self, cid, exe, tabs):
        self.conns[cid] = {"exe": exe, "name": cid.title(), "got_state": True, "windows": []}
        self.tabs = {f"{cid}:{i}": {"id": f"{cid}:{i}", "raw": i, "url": u, "title": u, "conn": cid, "window": f"{cid}:w"} for i, u in tabs}
RealLink = B.ChromeLink
B.ChromeLink = FakeLink

class Vol:
    def __init__(s, v, m=0): s.v, s.m = v, m
    def GetMasterVolume(s): return s.v
    def SetMasterVolume(s, v, ctx): s.v = v
    def GetMute(s): return s.m
    def SetMute(s, m, ctx): s.m = m
class Ses:
    def __init__(s, dev, v, m=0, state=0):
        s.SimpleAudioVolume, s.dev, s.on_default, s.State, s.level = Vol(v, m), dev, dev == "A", state, (v, bool(m))
def ses(exe, pid, dev, v, m=0, state=0): return (exe, pid, Ses(dev, v, m, state))
vols = lambda b, exe: [round(s.SimpleAudioVolume.v, 3) for x, _, s in b.audio.sessions if x == exe]

fails = []
def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail and not ok else ""))
    if not ok: fails.append(name)

# ---- 1. real audio scan: sessions from every active output, default first, each with a cached level ----
b = B.Bridge()
real = b.audio.sessions
devs = list(dict.fromkeys(s.dev for _, _, s in real))
check("audio scan reads every active output device", len(devs) == len(b.audio._outputs) or len(devs) >= 1, f"{len(devs)} of {len(b.audio._outputs)}")
check("default output's sessions come first", not real or real[0][2].on_default, "")
check("every session has a cached level", all(isinstance(s.level, tuple) and len(s.level) == 2 for _, _, s in real))
print(f"      ({len(real)} sessions on {len(devs)} of {len(b.audio._outputs)} active outputs)")

_slow = {d.FriendlyName: d.id for d in B.AudioUtilities.GetAllDevices(data_flow=0, device_state=1) if not B.CABLE.search(d.FriendlyName)}
check("the quick device lookup finds what pycaw's full one finds", b.audio.device_ids == _slow and b.audio.default_id == B.AudioUtilities.GetSpeakers().id, str((b.audio.device_ids, _slow)))
_t = time.thread_time(); [b.audio._scan(i == 0) for i in range(10)]; _t = (time.thread_time() - _t) * 100
check("an audio scan stays cheap", _t < 30, f"{_t:.1f} ms each"); print(f"      (audio scan: {_t:.1f} ms of processor time)")
check("numpy doesn't reserve memory for every core", B.psutil.Process().memory_info().private < 300e6, str(B.psutil.Process().memory_info().private))

# from here on the audio is fake, so nothing below can touch real volumes
b.audio._scan = lambda full=False: None
time.sleep(0.1)
b.audio.device_ids = {"Headphones": "A", "Monitor": "B", "Speakers": "C"}
B.screens.refresh_windows = lambda force=False: None
B.screens.exe_mon, B.screens.top_on, B.screens.windows = {}, {}, []

# ---- 2. a linked browser's own Windows level goes back to 100% on every output ----
b.audio.sessions = [ses("chrome.exe", 10, "A", 1.0), ses("chrome.exe", 10, "B", 0.0), ses("chrome.exe", 10, "C", 0.4, m=1),
                    ses("spotify.exe", 20, "A", 0.09), ses("spotify.exe", 20, "B", 0.5)]
b.normalize_linked()
check("browser that isn't linked is left alone", vols(b, "chrome.exe") == [1.0, 0.0, 0.4])
b.link.link("chrome", "chrome.exe", [(1, "https://a/"), (2, "https://b/")])
b.normalize_linked()
check("linked browser back to 100% and unmuted on all outputs",
      vols(b, "chrome.exe") == [1.0, 1.0, 1.0] and not any(s.SimpleAudioVolume.m for x, _, s in b.audio.sessions if x == "chrome.exe"))
check("other apps untouched by that", vols(b, "spotify.exe") == [0.09, 0.5])
write_cfg(CFG.replace('target = "monitor:1"', 'target = "chrome.exe"')); b.load_cfg()
b.audio.sessions[1][2].SimpleAudioVolume.v, b.audio.sessions[1][2].level = 0.3, (0.3, False)
b.normalize_linked()
check("browser aimed at by name in the config is left to that strip", vols(b, "chrome.exe")[1] == 0.3)
write_cfg(CFG); b.load_cfg()

# ---- 3. an app strip sets, and later re-syncs, every output ----
st = b.strip(1); st.last_fader = 0.5
for e in b.strip_ents(st):
    e.vol, e.touched = 0.25, True; b.ent_apply(e)
check("fader sets the app on every output", vols(b, "spotify.exe") == [0.25, 0.25])
b.audio.sessions.append(ses("spotify.exe", 20, "C", 0.9))        # Spotify opens a stream on a third output
b.tick()
check("app appearing on another output gets the same level", vols(b, "spotify.exe") == [0.25, 0.25, 0.25])

# ---- 4. mixer unplugged: controlled apps reset on every output, once per app launch and device ----
b.controlled_apps = {"spotify.exe"}
b.release("selftest")
check("release resets the app on every output", vols(b, "spotify.exe") == [1.0, 1.0, 1.0])
b.audio.sessions[3][2].SimpleAudioVolume.v = 0.6
b.release_tick()
check("a later change in Windows sticks", vols(b, "spotify.exe")[0] == 0.6)
b.released = False

# ---- 5. monitor fader never grabs a browser whose extension just dropped ----
B.screens.exe_mon, B.screens.top_on = {"chrome.exe": 1}, {("chrome.exe", 1): 0}
b.link.conns.clear(); b.link.tabs = {}; b.link.gone = {"chrome.exe": time.time()}
check("browser inside the reconnect grace isn't taken as an app", b.monitor_ents(1) == [])
b.link.gone = {"chrome.exe": time.time() - 60}
got = b.monitor_ents(1)
check("after the grace it falls back to the whole browser", [e.key for e in got] == ["app:chrome.exe"])

# ---- 6. picked tabs survive a browser restart ----
b.link.gone = {}
st5 = b.strip(5)
st5.picked = {"id": "chrome:7", "url": "https://kept/", "title": "kept"}
b.link.link("brave", "brave.exe", [(1, "https://other/")])
b.tick()
check("pick kept while its browser isn't connected", st5.picked and st5.picked["id"] == "chrome:7")
b.link.link("chrome2", "chrome.exe", [(1, "https://a/")])
b.tick()
check("pick kept while the browser is still restoring tabs", bool(st5.picked) and st5.missing_t > 0)
b.link.tabs["chrome2:9"] = {"id": "chrome2:9", "raw": 9, "url": "https://kept/", "title": "kept", "conn": "chrome2", "window": "w"}
b.tick()
check("pick follows the same page to its new tab id", st5.picked and st5.picked["id"] == "chrome2:9" and st5.missing_t == 0)
del b.link.tabs["chrome2:9"]; b.tick(); st5.missing_t = time.time() - 31; b.tick()
check("pick dropped after 30 s without the tab", st5.picked is None)

# ---- 7. Select never picks a browser page or the Launcher ----
st5.waiting, st5.wait_since = True, time.time() - 1
b.link.tabs["chrome2:3"] = {"id": "chrome2:3", "raw": 3, "url": "http://127.0.0.1:47910/", "title": "SMC Launcher", "conn": "chrome2", "window": "w"}
b.link.clicks.append((time.time(), "chrome2:3")); b.drain_clicks()
check("clicking the Launcher tab doesn't pick it", st5.waiting and st5.picked is None)
b.link.clicks.append((time.time(), "chrome2:1")); b.drain_clicks()
check("clicking a normal tab picks it", not st5.waiting and st5.picked and st5.picked["id"] == "chrome2:1")

# ---- 8. config: everything survives a load/save through the bridge's writer; removed buttons go dark ----
with open(os.path.join(REPO, "smc_config.toml"), "rb") as f: live_cfg = tomllib.load(f)
check("dump_config round-trips the live smc_config.toml", tomllib.loads(B.dump_config(live_cfg)) == live_cfg)
class Out:
    sent = []
    def send(self, m): self.sent.append((m.note, m.velocity))
b.out = Out(); b.leds = {B.NAME_TO_NOTE["mute1"]: True, B.NAME_TO_NOTE["select5"]: True}
write_cfg(CFG.replace('mute1 = { action = "mute", target = "strip:1" }\n', '')); b.load_cfg()
check("LED of a button removed from the config is switched off", (B.NAME_TO_NOTE["mute1"], 0) in Out.sent and (B.NAME_TO_NOTE["select5"], 0) not in Out.sent)
b.out = None

# ---- 9. status ----
b.audio.sessions = [ses("chrome.exe", 10, "A", 1.0, state=1), ses("chrome.exe", 10, "B", 0.0)]
b.last_status = None; b.write_status()
row = next(s for s in b.status_snapshot["sessions"] if s["exe"] == "chrome.exe")
check("status shows an app's Windows level and the outputs where it's silent",
      row["volume"] == 1.0 and row["active"] and row["silent_on"] == ["Monitor"], str(row))

# ---- 10. two browser windows whose active tabs have the same title land on the right monitors ----
B.screens.windows = [("Sportsnet - Game - Google Chrome", "chrome.exe", 2), ("Sportsnet - Game - Google Chrome", "chrome.exe", 3)]
B.screens.rects = [(0, 0, 3440, 1392), (388, -1440, 2867, 1152)]
rl = object.__new__(RealLink)
tab = lambda i: [{"id": i, "active": True, "title": "Sportsnet - Game"}]
rl.windows = [{"id": "chrome:A", "exe": "chrome.exe", "left": 390, "top": -1438, "width": 2865, "height": 1150, "tabs": tab(1)},
              {"id": "chrome:B", "exe": "chrome.exe", "left": 0, "top": 0, "width": 3440, "height": 1392, "tabs": tab(2)}]
wm = rl.window_monitors()
check("same-title windows are told apart by position", wm.get("chrome:A", (0,))[0] == 3 and wm.get("chrome:B", (0,))[0] == 2, str(wm))
# real numbers from Nov 23 2026: Chrome's bounds are the bridge's x 0.8, plus a third window with another title
B.screens.windows = [("X - Google Chrome", "chrome.exe", 1), ("Sportsnet - Game - Google Chrome", "chrome.exe", 2),
                     ("Sportsnet - Game - Google Chrome", "chrome.exe", 3)]
B.screens.rects = [(-2569, -9, 2152, 1352), (0, 0, 3440, 1439), (388, -1440, 2867, 1200)]
rl.windows = [{"id": "chrome:X", "exe": "chrome.exe", "left": -1714, "top": -7, "width": 1722, "height": 1082,
               "tabs": [{"id": 9, "active": True, "title": "X"}]},
              {"id": "chrome:A", "exe": "chrome.exe", "left": 310, "top": -960, "width": 2294, "height": 960, "tabs": tab(1)},
              {"id": "chrome:B", "exe": "chrome.exe", "left": 0, "top": 0, "width": 2752, "height": 1152, "tabs": tab(2)}]
wm = rl.window_monitors()
check("same-title windows placed right when Chrome's coordinates are scaled",
      wm.get("chrome:A", (0,))[0] == 3 and wm.get("chrome:B", (0,))[0] == 2 and wm.get("chrome:X", (0,))[0] == 1, str(wm))
rl.windows = [rl.windows[2], rl.windows[1]]          # order the extension lists them in must not matter
wm = rl.window_monitors()
check("same-title placement doesn't depend on window order", wm.get("chrome:A", (0,))[0] == 3 and wm.get("chrome:B", (0,))[0] == 2, str(wm))
rl.windows = [{"id": "chrome:C", "exe": "chrome.exe", "tabs": tab(3)}]
check("window without bounds still matches by title", rl.window_monitors().get("chrome:C", (0,))[0] == 2)
B.screens.windows, B.screens.rects = [], []

# ---- Bluetooth MIDI open: one at a time, timed-out opens cancelled (Nov 28 2026) ----
import asyncio, threading, smc_ble
bl_loop = asyncio.new_event_loop()
threading.Thread(target=bl_loop.run_forever, daemon=True).start()
bl = smc_ble.BleLink(bl_loop)
bl.TIMEOUT, bl.want, bl.info = 0.3, True, {"connected": True}
async def hang_forever(): await asyncio.sleep(3600)
bl._open_async = hang_forever
bl._open()
time.sleep(0.1)
check("timed-out Bluetooth open is cancelled, not left running", bl._pending.is_set() and bl._clear(time.time()), "")
async def wont_cancel():
    while True:
        try: await asyncio.sleep(3600)
        except asyncio.CancelledError: pass
bl._open_async = wont_cancel
bl._open()
check("no new Bluetooth open while the last one is still running", not bl._clear(time.time()))
check("a stuck open is given up on after STUCK s", bl._clear(time.time() + bl.STUCK + 1))
check("failed opens are counted", bl.fails == 2, str(bl.fails))
class ClosedOut:
    def send_buffer(self, b): raise OSError(None, "The object has been closed.", None, smc_ble.RO_E_CLOSED)
    def close(self): pass
class FakeIn:
    def add_message_received(self, f): return 1
    def remove_message_received(self, t): pass
    def close(self): pass
if smc_ble.HAVE_MIDI:
    bp = smc_ble.BlePort("t", FakeIn(), ClosedOut())
    try: bp.send(B.mido.Message("note_on", note=1, velocity=0))
    except OSError: pass
    check("port closed by Windows is marked dead so it gets reopened", bp.closed)

# ---- output_cycle only rotates through the chosen devices ----
class _Spk: pass
_cur, _set = _Spk(), []
_cur.id = "C"
AU = B.AudioUtilities
_saved = (AU.GetSpeakers, AU.SetDefaultDevice, b.audio.rescan)
AU.GetSpeakers = staticmethod(lambda: _cur)
AU.SetDefaultDevice = staticmethod(lambda i, roles=None: (_set.append(i), setattr(_cur, "id", i)))
b.audio.rescan = lambda: None
b.audio.device_ids = {"DELL S3422DWG (Display Audio)": "D", "Headphones (WH-1000XM4)": "A",
                      "Speakers (Realtek(R) Audio)": "B", "Speakers (USB HIFI AUDIO)": "C"}
pick = ["Headphones (WH-1000XM4)", "Speakers (USB HIFI AUDIO)"]
seq = [b.cycle_output(pick) for _ in range(3)]
check("output_cycle with devices skips the unticked ones", _set == ["A", "C", "A"], str(_set))
_cur.id = "B"; _set.clear()
b.cycle_output(pick)
check("output_cycle from an unticked device goes to the first ticked one", _set == ["A"], str(_set))
_set.clear(); b.cycle_output(["Speakers (Realtek(R) Audio)", "not plugged in"])
check("ticked device that isn't connected is skipped", _set == ["B"], str(_set))
# headphones_or_mute (Rec 8): headphones when connected (and stays there), else mute strip 8
hm = {"action": "headphones_or_mute"}
_cur.id = "C"; _set.clear()
b.headphones_or_mute("rec8", 0, hm)
check("headphones button switches to the headphones", _set == ["A"], str(_set))
b.headphones_or_mute("rec8", 0, hm)
check("pressed again on the headphones it stays there", _set == ["A"] and _cur.id == "A", str(_set))
check("on the headphones its light is on for 2 s", b.anims.get(0, (0, None))[1] == [(True, 2.0)])
check("Select 8 blinks: headphones 1, USB speakers 3", b.output_blinks("Headphones (WH-1000XM4)", pick) == 1
      and b.output_blinks("Speakers (USB HIFI AUDIO)", pick) == 3)
check("Select 8 blinks: 2 more per extra output (DELL sorts first but comes after headphones)",
      [b.output_blinks(n) for n in sorted(b.audio.device_ids)] == [3, 1, 5, 7])
_muted, _asked = [False], []
_sv = (b.resolve_target, b.ent_mute_get, b.ent_mute_set)
b.resolve_target = lambda t: (_asked.append(t), ["E"])[1]
b.ent_mute_get = lambda e: _muted[0]
b.ent_mute_set = lambda e, m: _muted.__setitem__(0, m)
del b.audio.device_ids["Headphones (WH-1000XM4)"]; _set.clear()
b.headphones_or_mute("rec8", 0, hm)
check("headphones off: it mutes strip 8 instead", _muted[0] and _asked[0] == "strip:8" and not _set, f"{_muted} {_asked} {_set}")
check("headphones off: its light blinks for 4 s", sum(d for _, d in b.anims[0][1]) == 4.0)
b.headphones_or_mute("rec8", 0, hm)
check("and unmutes on the next press", not _muted[0])
b.resolve_target, b.ent_mute_get, b.ent_mute_set = _sv
AU.GetSpeakers, AU.SetDefaultDevice, b.audio.rescan = _saved

# ---- ask_claude: hold to talk, let go to send ----
import smc_ask
class Desk:
    """A pretend Claude app: a tap of Ctrl+D starts the mic, the next one stops it, after `fail` taps that don't take."""
    def __init__(self, fail=0, sticky=False): self.log, self.front, self.mic, self.fail, self.sticky = [], True, False, fail, sticky
    def begin(self): pass
    def use_all_mics(self): return False
    def end_sound(self): pass
    def stop_mics(self): pass
    def use_headset_mic(self): self.log.append("headset mic")
    def mic_back(self): self.log.append("mic back")
    def mic_live(self): return True
    def type(self, text): self.log.append(text)
    def clear(self): self.log.append("clear")
    def add_on(self): self.log.append("add on")
    given = None
    def go_live(self): pass
    def heard(self): return "test mic"
    def heard_by(self): return getattr(self, "by", {})
    def open(self, url): self.log.append(url)
    def claude_in_front(self): return self.front
    def bring_claude(self): return True
    def mic_open(self): return self.mic
    def key(self, code, down):
        self.log.append((code, down))
        if code != 0x44: return
        if down and self.fail: self.fail -= 1
        elif down: self.mic = not self.mic
def ask(desk, hold=0.5, lose_focus=False, cancel=False):
    q = smc_ask.AskClaude(desk); q.MIC_WAIT, q.BACK_WAIT = 0.3, 0.5
    q.chat = getattr(desk, "chat", None)
    q.press(0, {"app": "chat", "open_delay": 0, "send_delay": 0, "release_delay": 0, **getattr(desk, "cfg", {})})
    end = time.time() + 5
    while q.state == "opening" and time.time() < end and hold: time.sleep(0.01)
    time.sleep(hold); lit = q.led()
    if lose_focus: desk.front = False
    q.cancel() if cancel else q.release()
    q.thread.join(10)
    return q, lit
_ask = ask
def ask(desk, **k):                          # the microphone switch has its own checks below
    r = _ask(desk, **k); desk.mics = [x for x in desk.log if x in ("headset mic", "mic back")]
    desk.log[:] = [x for x in desk.log if x not in ("headset mic", "mic back")]; return r
ENTER, held = (0x0D, True), lambda d: [c for c in (0x11, 0x44) if d.log.count((c, True)) != d.log.count((c, False))]
d = Desk(); q, lit = ask(d)
check("ask_claude opens a new chat, listens while held, sends on release, and no key stays down meanwhile",
      d.log == ["claude://claude.ai/new?surface=chat"] + [(0x11, True), (0x44, True), (0x44, False), (0x11, False)] * 2 + [ENTER, (0x0D, False)], str(d.log))
check("ask_claude: light on while listening, off after", lit and q.state == "off" and not q.led())
d = Desk(fail=1); ask(d)
check("ask_claude tries again when the mic didn't open", ENTER in d.log and d.log.count((0x44, True)) == 3 and not held(d) and not d.mic, str(d.log))
d = Desk(fail=99); q, _ = ask(d)
check("ask_claude sends nothing if Claude never listened", ENTER not in d.log and q.state == "failed" and not held(d), str(d.log))
d = Desk(); ask(d, lose_focus=True)
check("ask_claude doesn't press Enter in another window", ENTER not in d.log and not held(d), str(d.log))
class SlowDesk(Desk):                         # like Windows: after asking for the focus it takes a few checks to arrive
    asked = 0
    def claude_in_front(self):
        if not self.front and self.asked >= 3: self.front = True
        return self.front
    def bring_claude(self): self.asked += 1; return True
d = SlowDesk(); ask(d, lose_focus=True)
check("ask_claude: focus lost while sending comes back a moment later, and the question is sent", ENTER in d.log and d.asked == 3, str((d.asked, d.log)))
d = Desk(); ask(d, cancel=True)
check("ask_claude: mixer unplugged mid-question sends nothing", ENTER not in d.log and not d.mic and not held(d), str(d.log))
d = Desk(sticky=True); ask(d)
check("ask_claude stops the mic when the app's hold to record is off", not d.mic and ENTER in d.log, str(d.log))
d = Desk(); q = smc_ask.AskClaude(d); q.press(0, {"app": "current", "send_delay": 0})
while q.state == "opening": time.sleep(0.01)
time.sleep(0.8); q.release(); time.sleep(0.35); _still = (d.mic, q.up.is_set(), q.led()); q.thread.join(5)
check("ask_claude keeps listening 0.6 s after the button is let go, then sends", _still == (True, False, True) and not d.mic and ENTER in d.log, str((_still, d.log)))
def tapped(wait, **cfg):                      # hold, let go, tap again after `wait` s
    d = Desk(); q = smc_ask.AskClaude(d); q.press(0, {"app": "current", "speak": True, "send_delay": 0.5, "release_delay": 0.3, **cfg})
    while q.state == "opening": time.sleep(0.01)
    early = q.again(); time.sleep(0.7); q.release(); time.sleep(wait); ok = q.again() and q.release(); q.thread.join(5); return d, q, early, ok
for _w8, _what in ((0.1, "while it still listens"), (0.5, "while it's about to send")):
    d, q, _early, _ok = tapped(_w8)
    check("ask_claude: a second tap cancels the question " + _what, (_early, _ok, d.mic, d.log.count("clear")) == (False, True, False, 1) and ENTER not in d.log and not held(d) and not q.sent_t, str(d.log))
d, q, _, _ok = tapped(1.5); check("ask_claude: a tap after it was sent cancels nothing", not _ok and ENTER in d.log and "clear" not in d.log, str(d.log))
def held_again(wait, hold):                  # hold, let go, hold again after `wait` s
    d = Desk(); q = smc_ask.AskClaude(d); q.SETTLE = 0.2; q.press(0, {"app": "current", "speak": True, "send_delay": 0.6, "release_delay": 0.3})
    while q.state == "opening": time.sleep(0.01)
    time.sleep(0.7); q.release(); time.sleep(wait); q.again(); time.sleep(hold); mid = (d.mic, q.state, ENTER in d.log); drop = q.release(); q.thread.join(6)
    return d, mid, drop
d, _mid, _drop = held_again(0.6, 1.2)
check("ask_claude: holding the button again records on, then sends everything once",
      _mid == (True, "listening", False) and not _drop and d.log.count("add on") == 1 and "clear" not in d.log and d.log.count(ENTER) == 1
      and len([x for x in d.log if isinstance(x, str) and "speak button" in x]) == 1 and not held(d) and not d.mic, str((_mid, d.log)))
d, _mid, _drop = held_again(0.1, 1.0)
check("ask_claude: pressed again while it still listens, it just keeps going", _mid == (True, "listening", False) and not _drop and "add on" not in d.log and d.log.count(ENTER) == 1, str((_mid, d.log)))
d = Desk(); q = smc_ask.AskClaude(d); q.SETTLE = 9; q.press(0, {"app": "current", "send_delay": 9.5, "release_delay": 0})
while q.state == "opening": time.sleep(0.01)
time.sleep(0.7); q.release(); time.sleep(0.4); q.again(); time.sleep(0.6); _drop = q.release(); time.sleep(0.1); _more = q.more; q.again(); q.release()
check("ask_claude: let go before it records again loses nothing, and a tap can still cancel", (_drop, _more, q.dropped) == (False, False, True), str((_drop, _more, q.dropped)))
q.cancel(); q.thread.join(5)
d = Desk(); q = smc_ask.AskClaude(d); q.press(0, {"app": "current", "send_delay": 0, "release_delay": 3})
while q.state == "opening": time.sleep(0.01)
q.release(); _t0 = time.time(); q.cancel(); q.thread.join(5)
check("ask_claude: losing the mixer ends it at once, without the extra listening", time.time() - _t0 < 1.5 and ENTER not in d.log, str(d.log))
d = Desk(); ask(d, hold=0)
check("ask_claude: a quick tap never leaves the mic on", not d.mic and not held(d), str(d.log))
d = Desk(); ask(d); _m1 = d.mics; d = Desk(fail=99); ask(d); _m2 = d.mics; d = Desk(); d.cfg = {"headset_mic": False}; ask(d)
check("ask_claude puts the microphone back after every question, also when nothing was sent",
      _m1 == _m2 == ["headset mic", "mic back"] and d.mics == ["mic back"], str((_m1, _m2, d.mics)))
_mics = {"a": "Microphone Array (Intel Smart Sound)", "b": "Headset (WH-1000XM4)", "c": "Microphone (USB HIFI AUDIO)"}
check("the headphones' own microphone is used only when the sound is on them",
      [smc_ask.headset_mic(o, _mics) for o in ("Headphones (WH-1000XM4)", "Headphones (2- WH-1000XM4)", "Speakers (USB HIFI AUDIO)", "Headphones (JBL)", "")] == ["b", "b", None, None, None])
class Mic(smc_ask.Windows):
    def __init__(self, now): self.now, self.sets = dict(now), []
    def _default_mics(self): return dict(self.now)
    def _set_mic(self, mic, roles): self.sets.append((mic, roles)); self.now.update({r: mic for r in roles})
_w = Mic({0: "b", 1: "b", 2: "b"}); _w.swapped = {"to": "b", "was": {"0": "a", "1": "a", "2": "c"}}; _w.mic_back()
check("the normal microphones come back, also from a saved file", _w.now == {0: "a", 1: "a", 2: "c"} and _w.swapped is None, str(_w.now))
_w = Mic({0: "x", 1: "b", 2: "b"}); _w.swapped = {"to": "b", "was": {0: "a", 1: "a", 2: "a"}}; _w.mic_back()
check("a microphone picked in Windows meanwhile is kept", _w.now == {0: "x", 1: "a", 2: "a"}, str(_w.now))
def free(act):                               # a hands-free question, 0.8 s in: act(q)
    d = Desk(); q = smc_ask.AskClaude(d); q.press(0, {"app": "current", "speak": True, "send_delay": 0, "release_delay": 0.2}, given=("mics",))
    while q.state == "opening": time.sleep(0.01)
    time.sleep(0.8); r = act(q); q.thread.join(5); return d, r
d, _ = free(lambda q: q.finish()); check("hands-free: it sends after the pause, and the note says so", ENTER in d.log and any("hands-free" in x for x in d.log if isinstance(x, str)) and d.given == ("mics",) and not held(d), str(d.log))
d, _ok = free(lambda q: q.again() and q.release()); check("hands-free: tapping the button cancels it", _ok and ENTER not in d.log and "clear" in d.log, str(d.log))
def _takeover(q): q.again(); time.sleep(0.6); q.finish(); still = not q.up.is_set(); q.release(); return still
_w = smc_ask.Windows(lambda pid: ""); _naps, _sl = [], time.sleep
_w.mix = type("Mix", (), {"TAIL": 0.5, "cut": lambda s: None})(); _w.mix.TAIL = 4.0
smc_ask.time.sleep = _naps.append
for _w.quiet in (0.0, 2.5, 9.0): _w.end_sound()
smc_ask.time.sleep = _sl
check("hands-free: the silence that ended it isn't waited for twice", _naps == [4.0, 2.0, 0.5], str(_naps))
d, _ok = free(_takeover); check("hands-free: holding the button takes over, a pause doesn't end it any more", _ok and d.log.count(ENTER) == 1 and "clear" not in d.log, str(d.log))
import smc_commands as _sc
_ran = []
_b = type("B", (), {})(); _b.cfg = {"buttons": {"stop": {"action": "desktop_reset", "desktop": 1, "force_after": 2}}}; _b.desk_reset = type("R", (), {"run": lambda s, *a: _ran.append(a)})()
_q = object.__new__(_sc.Quick); _q.b = _b
check("order 66 is a command only as a whole sentence",
      [_sc.parse(t) for t in ("Order 66.", "Run order sixty six", "Execute Order 66!")] == [("order66", None)] * 3
      and not any((_sc.parse(t) or ("",))[0] == "order66" for t in ("What was order 66?", "order 66 was the worst", "order 44", "tell me about order 66")))
check("order 66 does what the desktop_reset button does, and nothing without one", (_q._order66(None)[0], _ran) == ("order 66: closing desktop 1", [(1, 2.0, False)]), str(_ran))
_b.cfg = {"buttons": {}}; _ran.clear(); check("order 66 without such a button closes nothing", _q._order66(None)[1] and not _ran)
import smc_follow
smc_follow.Loop = lambda: None               # the fake speakers below play nothing it could record
_f = object.__new__(smc_follow.FollowUp); _np = __import__("numpy")
def mine(mic, level, said, plays, name="Microphone (K66)"):       # said / plays: what the recognizer makes of the microphone and of the PC's sound
    x, pc = _np.full(32000, level, _np.int16), _np.full(40000, 110 if plays else 0, _np.int16)
    _f.text = None if said is None else lambda s: plays if s is pc else said
    return _f.user(name, x, pc)
check("a video's faint voice isn't a reply, yours is, also soft or with a video on",
      [mine(0, 200, "here is another", "and here is another big rock"), mine(0, 900, "we got a little mount here", "thankfully we got a little mount here though"), mine(0, 120, "hmm", "some other words"),
       mine(0, 400, "play some music please", "and here is another big rock"), mine(0, 400, "yes", "yes that is right"), mine(0, 170, "yes please", ""), mine(0, 200, "yes please", "and here is another", "Headset (WH-1000XM4)")]
      == [False, False, False, True, True, True, True])
check("rustling without words isn't a reply, and without a recognizer the level decides", [mine(0, 617, "", "rock"), mine(0, 500, None, "rock"), mine(0, 200, None, "rock")] == [False, True, False])
def follow(voice, music=0.3, learn=True):     # 4 s of answer at 0.3, then 3 s of music on the speakers, with or without a voice
    d, r = smc_follow.Detector(["m"]), __import__("random").Random(1)
    for k in range(200 if learn else 10): o = 0.3 * r.uniform(0.3, 1); d.learn("m", 40 + 3000 * o * r.uniform(0.5, 1), o)
    d.ready()
    for k in range(150):
        o = music * r.uniform(0.3, 1)
        if d.hear("m", 40 + 3000 * o * r.uniform(0.5, 1) + (voice if k > 50 and k % 15 < 10 else 0), o): return k
    return None
check("follow-up: music on the speakers isn't a voice, also when it gets louder", (follow(0), follow(0, 0.9), follow(0, 0.02)) == (None,) * 3)
check("follow-up: a voice over the music is noticed within a second", 50 < (follow(4000) or 0) < 100 and 50 < (follow(800, 0.02) or 0) < 100, str((follow(4000), follow(800, 0.02))))
def lasts(need):                              # a quiet, broken-up voice during a question: share of the time it counts
    d, r = smc_follow.Detector(["m"]), __import__("random").Random(2)
    for _ in range(200): d.learn("m", r.uniform(1, 3), 0.3)
    d.ready(); d.freeze(); d.NEED = need
    return sum(d.hear("m", 150 if k % 10 < 3 else 10, 0.0) for k in range(500)) / 500
check("a quiet, hesitant voice keeps a hands-free question going", lasts(5) > 0.9 and lasts(12) < 0.1, str((lasts(5), lasts(12))))
check("follow-up: it never guesses when it couldn't learn the speakers", follow(9000, learn=False) is None)
import smc_mics
def window(voice, stop=False):                # the real thread on fake microphones: 1.4 s of answer, then a 1 s window
    class Mk:
        def __init__(s, *a): s.t0, s.n = time.perf_counter(), 0
        def read(s):
            k = int((time.perf_counter() - s.t0) / 0.02); o = []
            for i in range(s.n, k): o.append(smc_mics.np.full(320, 1500 if i < 70 else 6000 if voice and i > 100 else 30, smc_mics.np.int16))
            s.n = k; return o
        def close(s): pass
    class Mt:
        def __getattr__(s, n): return (lambda *a: 0.5 if time.time() - t0 < 1.4 else 0.0) if n == "GetPeakValue" else lambda *a: s
    sv = smc_mics.Stream, smc_mics.wave_devices, AU.GetSpeakers; t0, cues, ends = time.time(), [], []
    smc_mics.Stream, smc_mics.wave_devices = Mk, lambda out=False: {"m": 0}; AU.GetSpeakers = staticmethod(lambda: type("D", (), {"_dev": Mt()})())
    f = smc_follow.FollowUp(lambda: time.time() - t0 < 1.4, lambda m, s, d: ends.append(m), 1.0, None, lambda k: cues.append((k, f.open)))
    if stop: time.sleep(0.8); f.stop()
    f.thread.join(6); smc_mics.Stream, smc_mics.wave_devices, AU.GetSpeakers = sv; return cues, ends, f.open
check("hands-free: one chirp when you can answer, a different one when the time is up", window(False) == ([("open", True), ("closed", False)], [None], False), str(window(False)))
check("hands-free: no closing chirp when you did answer, none at all when the answer was stopped", (window(True), window(True, True)) == (([("open", True)], ["m"], False), ([], [], False)), str((window(True), window(True, True))))
def typed(away, returns=True):               # another window comes to the front after that many letters
    d = object.__new__(smc_ask.Windows); d.got, d.lost, d.front = "", "", True
    d.claude_in_front = lambda: d.front
    def bring(): d.front = returns
    def letters(t):
        if d.front: d.got += t
        else: d.lost += t
        if away and len(d.got) >= away and d.front and not d.__dict__.get("went"): d.front, d.went = False, True
    d.bring_claude, d._letters = bring, letters; hold = smc_ask.Windows._hold_front; d._hold_front = lambda: hold(d, 0.3); d.type("a note typed after the question"); return d.got, d.lost
check("the note is never typed into another window, and goes on once Claude is back", (typed(0), typed(8), typed(8, False)) == (("a note typed after the question", ""),) * 2 + (("a note t", ""),), str((typed(8), typed(8, False))))
def late_window(talk, alive=True):            # sound on headphones: their microphone opens after the answer and needs 0.5 s to deliver
    opened = {}
    class Mk:
        def __init__(s, i, *a): s.i, s.t0, s.n = i, time.perf_counter(), 0; opened[i] = time.time() - t0
        def read(s):
            k = int((time.perf_counter() - s.t0) / 0.02); o = []
            for i in range(s.n, k): o.append(smc_mics.np.full(320, 30 if s.i == 0 else 0 if i < 25 or not alive else 9000 if i < 35 else 3000 if talk and i > 50 else 30, smc_mics.np.int16))
            s.n = k; return o
        def close(s): pass
    class Mt:
        def __getattr__(s, n): return (lambda *a: 0.5 if time.time() - t0 < 1.4 else 0.0) if n == "GetPeakValue" else lambda *a: s
    sv = smc_mics.Stream, smc_mics.wave_devices, AU.GetSpeakers; t0, cues, ends = time.time(), [], []
    smc_mics.Stream, smc_mics.wave_devices = Mk, lambda out=False: {"laptop": 0, "Headset": 1}; AU.GetSpeakers = staticmethod(lambda: type("D", (), {"_dev": Mt()})())
    f = smc_follow.FollowUp(lambda: time.time() - t0 < 1.4, lambda m, s, d: ends.append(m), 1.0, None, lambda k: cues.append((k, round(time.time() - t0, 1))), lambda n: n == "laptop", lambda n: n == "Headset"); f.LATE = 1.0
    f.thread.join(8); smc_mics.Stream, smc_mics.wave_devices, AU.GetSpeakers = sv; return [k for k, _ in cues], ends, opened[0] < 0.5, opened[1] >= 1.4, cues[0][1], f.hp
_a1, _a2, _a3 = late_window(True), late_window(False), late_window(False, False)
check("replying on headphones: their microphone opens after the answer, the cue waits until it's live, and talking at once is heard",
      _a1[:4] == (["open"], ["Headset"], True, True) and 2.1 <= _a1[4] <= 2.6 and not _a1[5], str(_a1))
check("replying on headphones: the click when they switch isn't a voice, and it goes on without them if they stay silent", _a2[:2] == _a3[:2] == (["open", "closed"], [None]), str((_a2, _a3)))
def hear(pk, secs, **lv):                    # speech comes in bursts: 0.2 s on, 0.1 s of background between
    for k in range(int(secs * 50)): pk.feed({n: (v if k % 15 < 10 else q) for n, (v, q) in lv.items()})
    return pk.best
_p = smc_mics.Picker(["laptop", "usb", "head"]); hear(_p, 1, laptop=(80, 80), usb=(1, 1), head=(150, 150))
check("the microphone that hears the voice best is used, not the loudest background",
      (hear(_p, 1, laptop=(2500, 80), usb=(1, 1), head=(300, 150)), hear(_p, 2, laptop=(90, 80), usb=(1, 1), head=(8000, 150))) == ("laptop", "head"))
_p = smc_mics.Picker(["laptop", "head"], "head"); hear(_p, 1, laptop=(80, 80), head=(150, 150))
check("with headphones on, a TV near the laptop doesn't take over while you talk", hear(_p, 4, laptop=(900, 80), head=(6000, 150)) == "head")
_p = smc_mics.Picker(["laptop", "head"], "head"); hear(_p, 1, laptop=(80, 80), head=(0, 0))
class Mike:                                  # a fake microphone in real time: each chunk holds its own number
    def __init__(self): self.t0, self.n = time.perf_counter(), 100
    def read(self):
        k = int((time.perf_counter() - self.t0) / 0.02) + 100; out = [smc_mics.np.full(320, i, smc_mics.np.int16) for i in range(self.n, k)]; self.n = k; return out
    def close(self): pass
_tr = smc_mics.Track(); _tr.KEEP = smc_mics.RATE * 15
for i in range(100): _tr.add(smc_mics.np.full(320, i, smc_mics.np.int16))
_tr.mark, _got, _ears = 320 * 40, [], []
_mx = smc_mics.AllMics(sink=lambda x: _got.append(int(x[0])), given=({"m": Mike()}, {"m": _tr}, "m", lambda n, v: _ears.append(v), {"m": [10.0]}))
time.sleep(0.5); _early = list(_got); _mx.go(); time.sleep(1.5); _mx.stop()
_zeros = len([x for x in _got if x < 40]); _got = _got[_zeros:]; _kept = dict(_mx.pick.hist)
check("hands-free: Claude gets the first words, from before it was recording, without a gap",
      _early == [] and 35 <= _zeros <= 45 and _kept["m"][0] == 10.0 and 40 <= _got[0] <= 42 and _got == list(range(_got[0], _got[0] + len(_got))) and len(_got) > 20 and _mx.TAIL > 1.5 and len(_ears) > 40, str((_early, _got[:5], _mx.TAIL, len(_ears))))
def pause_then(hold, secs):                   # talk from across the room for 3 s, then think while a show plays near the laptop
    p = smc_mics.Picker(["laptop", "head"], "head", hold); hear(p, 1, laptop=(80, 80), head=(150, 150))
    hear(p, 3, laptop=(900, 80), head=(6000, 150)); return hear(p, secs, laptop=(900, 80), head=(150, 150))
check("sound on speakers: a show doesn't get in while you stop to think for 3 s, but a silent headset still gives way",
      (pause_then(False, 3), pause_then(True, 3), pause_then(True, 15)) == ("laptop", "head", "laptop"))
_p = smc_mics.Picker(["laptop", "head"], "head", True); hear(_p, 1, laptop=(80, 80), head=(150, 150))
check("sound on speakers, headphones left in another room: the laptop takes over", hear(_p, 1, laptop=(2500, 300), head=(160, 150)) == "laptop")
_made = []
class FakeMics:
    mics = ["x"]
    def __init__(self, **k): _made.append(k)
_sv_all = smc_mics.AllMics, smc_mics.installed, AU.GetSpeakers, AU.GetAllDevices
smc_mics.AllMics, smc_mics.installed = FakeMics, lambda: True
AU.GetAllDevices = staticmethod(lambda **k: [type("D", (), {"id": "cab", "FriendlyName": "CABLE Output (VB-Audio Virtual Cable)"})()])
for _o in ("Headphones (WH-1000XM4)", "Speakers (USB HIFI AUDIO)"):
    AU.GetSpeakers = staticmethod(lambda: type("D", (), {"FriendlyName": _o})()); Mic({0: "a", 1: "a", 2: "a"}).use_all_mics()
smc_mics.AllMics, smc_mics.installed, AU.GetSpeakers, AU.GetAllDevices = _sv_all
check("the headphones' microphone is favoured on speakers too",
      len(_made) == 2 and all(smc_ask.re.search(k["prefer"], "Headset (WH-1000XM4)", smc_ask.re.I) for k in _made)
      and not smc_ask.re.search(_made[1]["prefer"], "Microphone (USB HIFI AUDIO)", smc_ask.re.I) and [k["hold"] for k in _made] == [False, True], str(_made))
check("headphones that hear nothing give way to the laptop", hear(_p, 2, laptop=(2500, 80), head=(0, 0)) == "laptop")
_t = smc_mics.Track(); _sig = smc_mics.np.arange(1, 16001, dtype=smc_mics.np.int16)
_t.add(_sig); _t.seek(); _g = _t.take(320)
check("a switch starts 0.3 s back, so the word's start isn't lost", _g[0] == 16000 - 4800 + 1 and _t.take(320)[0] == _g[-1] + 1)
check("the virtual cable is never muted or mixed as an output", B.CABLE.search("CABLE Input (VB-Audio Virtual Cable)") and not B.CABLE.search("Speakers (USB HIFI AUDIO)"))
A, Z = "91366e3c-0000-4000-8000-0c820055e481", "f7543b25-0000-4000-8000-6226d16de2b0"
import smc_speak
class Out(object):
    def __init__(self, m, v): self.m, self.v = m, v
    def GetMute(self): return self.m
    def SetMute(self, m, _): self.m = m
    def GetMasterVolumeLevelScalar(self): return self.v
    def SetMasterVolumeLevelScalar(self, v, _): self.v = v
o = Out(1, 0.0); back = smc_speak.open_output(o); _during = (o.m, o.v); back()
check("spoken answers open a muted, zeroed output and put it back after", _during == (0, 0.30) and (o.m, o.v) == (1, 0.0), f"{_during} {o.m, o.v}")
o = Out(0, 0.05); back = smc_speak.open_output(o); o.v = 0.6; back()
check("spoken answers keep a fader move made meanwhile", o.v == 0.6)
o = Out(0, 0.8); smc_speak.open_output(o)(); check("spoken answers leave a normal output alone", (o.m, o.v) == (0, 0.8))
_sp, _ev, _turn = smc_speak.Speaker(), threading.Event(), []
_sp.hold = lambda: True
_th = threading.Thread(target=lambda: _turn.append(_sp._my_turn(_ev)), daemon=True); _th.start(); time.sleep(0.2); _w8 = list(_turn)
_sp.hold = lambda: False; _th.join(2)
_sp.hold = lambda: True; _ev.set()
check("an answer waits while a question is being asked, then talks, unless it was stopped", (_w8, _turn, _sp._my_turn(_ev)) == ([], [True], False), str((_w8, _turn)))
_st0, _et0, _as = b.ask.state, b.ask_end_t, []
for _s, _e in (("listening", 0), ("sending", time.time()), ("sending", 0), ("off", 0)): b.ask.state, b.ask_end_t = _s, _e; _as.append((b.asking(), b.speaker.hold()))
b.ask.state, b.ask_end_t = _st0, _et0
check("a question counts as being asked until the volumes are back", _as == [(True, True)] * 2 + [(False, False)] * 2, str(_as))
d = Desk(); d.cfg, d.chat = {"app": "same", "speak": True}, {"id": A, "title": "x", "intro": True}; ask(d)
check("ask_claude speak: the note goes in before Enter", d.log[-3:] == [" " + smc_ask.SPEAK % ("with the speak button", ""), ENTER, (0x0D, False)], str(d.log))
_lap, _usb, _hs = "Microphone Array (Intel\xae Smart ", "Microphone (USB HIFI AUDIO)", "Headset (WH-1000XM4)"
d = Desk(); d.by, d.cfg = {_lap: 0.95, _hs: 0.05, _usb: 0.0}, {"app": "current", "speak": True}; ask(d)
check("ask_claude speak: the note says which microphone heard it",
      d.log[-3] == " [Asked with the speak button, heard through my laptop's built-in microphone: also say your answer out loud with the SMC Mixer connector's speak tool.]", str(d.log))
check("the microphone is named in plain words, two when both were really used, none when unknown",
      [smc_ask.heard_through(x) for x in ({_hs: 1.0, _lap: 0.0}, {_lap: 0.61, _hs: 0.39}, {_usb: 1.0}, {"Mic (2- A_b*c": 1.0}, {})] ==
      [", heard through my headphones' microphone", ", heard mostly through my laptop's built-in microphone and partly through my headphones' microphone",
       ", heard through the USB HIFI AUDIO microphone", ", heard through the A b c microphone", ""])
_w = smc_ask.Windows(lambda pid: ""); _w.used = {_usb: 0.1, _hs: 0.6}; _one = _w.heard_by()
_w.mix = type("Mix", (), {"stop": lambda s: None, "shares": lambda s: {_lap: 1.0}, "summary": lambda s: "", "loudness": lambda s: ""})(); _w.stop_mics()
check("the microphone for the note comes from the picker, else from Claude's own recording", (_one, _w.heard_by()) == ({_hs: 1.0}, {_lap: 1.0}))
_am = object.__new__(smc_mics.AllMics); _am.time = {_hs: 5, _lap: 95}
check("microphone shares add up, most used first", list(_am.shares().items()) == [(_lap, 0.95), (_hs, 0.05)] and _am.summary() == f"{_lap} 95%, {_hs} 5%")
d = Desk(); d.cfg, d.chat = {"app": "same"}, {"id": A, "title": "x"}; ask(d)
_t1 = [x for x in d.log if x == " " + smc_ask.INTRO]; d.log.clear(); ask(d)
check("ask_claude explains itself once per chat, and adds nothing after that", len(_t1) == 1 and not [x for x in d.log if isinstance(x, str) and "[" in x], str(d.log))
import smc_speak
check("spoken text drops markdown, code and addresses",
      smc_speak.plain("## Hi\n- **bold** [site](https://x.y) `a`\n```py\nx=1\n```") == "Hi\nbold site a", repr(smc_speak.plain("## Hi\n- **bold** [site](https://x.y) `a`\n```py\nx=1\n```")))
d = Desk(); d.cfg, d.chat = {"app": "same"}, {"id": A, "title": "x"}; ask(d)
check("ask_claude same chat: reopens the remembered chat", d.log[0] == "claude://claude.ai/chat/" + A and ENTER in d.log, str(d.log))
def ask_seq(desk, apps):
    """Several questions on one AskClaude, like R7 / S7 / Select 7 one after another. URLs opened per question."""
    q = smc_ask.AskClaude(desk); q.MIC_WAIT = 0.3; q.chat = getattr(desk, "chat", None); out = []
    for app in apps:
        desk.log.clear()
        q.press(0, {"app": app, "open_delay": 0, "send_delay": 0, "release_delay": 0})
        end = time.time() + 5
        while q.state == "opening" and time.time() < end: time.sleep(0.01)
        time.sleep(0.5); q.release(); q.thread.join(10)
        out.append(([x for x in desk.log if isinstance(x, str) and "://" in x], ENTER in desk.log))
    return q, out
d = Desk(); d.chat = {"id": A, "title": "x"}; q, _o = ask_seq(d, ["code", "same"])
check("after a Claude Code question, the same-chat button carries on in that session, not the old chat",
      _o == [([smc_ask.URLS["code"]], True), ([], True)] and q.follow_code, str(_o))
d = Desk(); d.chat = {"id": A, "title": "x"}; d.recent_chats = lambda: []; q, _o = ask_seq(d, ["chat", "same"])
check("after a new-chat question, the same-chat button carries on in that new chat",
      _o == [([smc_ask.URLS["chat"]], True), ([], True)] and q.chat is None and not q.follow_code, str(_o))
q.new_chat()
check("a fresh chat (M7) stops following the Code session", not q.follow_code)
d = Desk(); d.cfg, d.chat = {"app": "current", "speak": True}, {"id": A, "title": "x"}; ask(d)
check("ask_claude current: stays in the open chat or Code session, never jumps to the remembered one",
      not [x for x in d.log if isinstance(x, str) and "://" in x] and d.log[-3:] == [" " + smc_ask.SPEAK % ("with the speak button", ""), ENTER, (0x0D, False)], str(d.log))
d = Desk(); d.cfg = {"app": "same"}; q, _ = ask(d)
check("ask_claude same chat: the first question starts one", d.log[0] == smc_ask.URLS["chat"] and q.sent_new and not q.chat)
d.recent_chats = lambda: [(Z, "older", q.sent_new - 60)]
q.learn_chat(); _none = q.chat
d.log.clear(); d.recent_chats = lambda: [(Z, "older", q_sent - 60), (A, "mine", q_sent + 0.1)]; q_sent = q.sent_new
q.learn_chat()
check("ask_claude learns the chat it started, not an older one", _none is None and q.chat == {"id": A, "title": "mine", "intro": True}, str(q.chat))
os.environ["LOCALAPPDATA"], _lad = TMP, os.environ["LOCALAPPDATA"]
_p = os.path.join(TMP, "Claude-Data", "claude_x", "Session Storage"); os.makedirs(_p)
with open(os.path.join(_p, "1.log"), "wb") as f:
    f.write(b"junk" + ('[{"key":"chat:%s","kind":"chat","href":"/chat/%s","title":"T","at":5000},{"key":"chat:nope","at":1}]' % (A, A)).encode("utf-16-le"))
check("the app's recent chats list is read", smc_ask.recent_chats() == [(A, "T", 5.0)], str(smc_ask.recent_chats()))
os.environ["LOCALAPPDATA"] = _lad
class MicDesk(smc_ask.Windows):
    """The microphone check itself, on fake recording sessions."""
    def __init__(self, sessions):
        super().__init__(lambda pid: {1: "claude.exe", 2: "chrome.exe"}.get(pid, ""))
        class S:
            def __init__(s, pid, st): s.pid, s.st = pid, st
            def QueryInterface(s, _): return s
            def GetState(s): return s.st
            def GetProcessId(s): return s.pid
        class M:
            def GetSessionEnumerator(m): return m
            def GetCount(m): return len(sessions)
            def GetSession(m, i): return S(*sessions[i])
            def GetPeakValue(m): return 0.5
        self.mics = [("Mic", M(), M())]
check("ask_claude sees Claude recording, not other apps or a finished recording",
      [MicDesk(x).mic_open() for x in ([(1, 1)], [(1, 0)], [(2, 1)], [])] == [True, False, False, False])
class Ep:
    def __init__(self, m=0): self.m = m
    def GetMute(self): return self.m
    def SetMute(self, m, _): self.m = m
_devs, _sv_out = {"Speakers (USB)": Ep(), "DELL (Display)": Ep(1), "Headphones (WH)": Ep()}, b.out
b.audio.devices, b.out = _devs, None
mutes = lambda: [e.m for e in _devs.values()]
_chirps, _sv_chirp = [], B.smc_chirp.play
B.smc_chirp.play = _chirps.append
_media, _sent = [], []                # never touch real media sessions or browsers from the checks
B.smtc.pause_playing = lambda skip=(): (_media.append(("pause", tuple(skip))), ["Spotify.exe"])[1]
B.smtc.command = lambda app, key: _media.append((key, app)) or True
_sv_tabs, _sv_send = b.link.tabs, b.link.send
b.link.tabs = {"chrome:1": {"audible": True}, "chrome:2": {"audible": False}}
b.link.send = _sent.append
b.ask.state = "opening"; b.drive_ask(); _opening = mutes()
b.ask.state = "listening"; b.ask.up.clear(); b.drive_ask(); _cue_first = mutes()
check("the start cue plays as soon as Claude listens, before the speakers mute", _chirps == ["start"] and _cue_first == [0, 1, 0], str((_chirps, _cue_first)))
B.time.sleep(0.2); b.drive_ask()
check("ask_claude mutes the speakers only once it's listening, never the headphones", (_opening, mutes()) == ([0, 1, 0], [1, 1, 0]), str(mutes()))
_hf, b.ask.hands_free, b.ask.state, b.ask_heard, b.ask_quiet_done = b.ask.hands_free, lambda: True, "opening", False, False; b.quiet_speakers(False); _n0 = len(_chirps); b.drive_ask()
check("hands-free: the speakers go down at once, without a cue over your words", mutes() == [1, 1, 0] and len(_chirps) == _n0, str((mutes(), _chirps)))
del b.ask.hands_free; b.ask.state = "listening"; b.drive_ask()
check("the muted speakers are saved at once, for after a crash", B.json.load(open(B.STATE_PATH))["quieted"] == ["Speakers (USB)"])
b.ask.up.set(); b.drive_ask()
check("ask_claude unmutes as soon as the button is let go, and leaves your own mutes", mutes() == [0, 1, 0] and not b.quieted, str(mutes()))
_before_stop = list(_chirps); B.time.sleep(0.15); b.drive_ask()
check("the stop cue plays after the speakers are back on", _before_stop == ["start"] and _chirps == ["start", "stop"], str(_chirps))
B.time.sleep(0.2)
check("asking pauses playing tabs (non-live only, in the page) and media apps, skipping browsers",
      {"type": "media", "tab": "chrome:1", "cmd": "pause_vod"} in _sent and not any(m["tab"] == "chrome:2" for m in _sent)
      and _media and _media[0][0] == "pause" and "chrome" in _media[0][1], str((_sent, _media)))
check("letting go resumes exactly what was paused", {"type": "media", "tab": "chrome:1", "cmd": "play"} in _sent
      and ("play", "Spotify.exe") in _media and b.ask_paused is None, str((_sent, _media)))
_sent.clear(); _media.clear(); b.ask_pause = b.ask_chirp = False
b.ask.up.clear(); b.drive_ask(); b.ask.up.set(); b.drive_ask(); B.time.sleep(0.2)
check("pause_media = false pauses nothing", not _sent and not _media, str((_sent, _media)))
b.ask_pause = b.ask_chirp = True
b.ask_chirp = False; b.ask.up.clear(); b.drive_ask(); b.ask.up.set(); B.time.sleep(0.15); b.drive_ask()
check("chirp = false plays no cues", _chirps == ["start", "stop"], str(_chirps))
b.ask_chirp = True                    # play stays stubbed: the checks below must not make real sounds
check("the cue sounds are valid WAV data", all(s[:4] == b"RIFF" and len(s) > 5000 for s in B.smc_chirp.SOUNDS.values()))
b.ask.up.clear(); b.ask_quiet_on = False; b.drive_ask()
check("mute_speakers = false leaves the sound on", mutes() == [0, 1, 0])
class Vol(Ep):
    v = 0.8
    def GetMasterVolumeLevelScalar(self): return self.v
    def SetMasterVolumeLevelScalar(self, v, _): self.v = round(v * 16) / 16      # Bluetooth headphones have steps
b.ask_hp = True; _hp, _plain = Vol(), _devs["Headphones (WH)"]; _devs["Headphones (WH)"] = _hp; b.ask_duck = 0.7
_svo, b.current_output = b.current_output, lambda ask=True: "Headphones (WH)"
b.duck_headphones(True); _low = _hp.v; b.duck_headphones(True); _same = _hp.v; _saved = B.json.load(open(B.STATE_PATH))["ducked"]; b.duck_headphones(False)
check("headphones get 70% quieter while Claude listens, once, and come back", (_low, _same, _hp.v, b.ducked) == (0.25, 0.25, 0.8125, {}) and "Headphones (WH)" in _saved, str((_low, _same, _hp.v, _saved)))
b.ask_level, _hp.v = 0.8, 0.0625
b.cue_volume(True); _c1 = _hp.v; b.duck_headphones(True); _low = _hp.v; b.cue_volume(True); _c2 = _hp.v; b.cue_volume(False)
check("headphones in call mode: cues at the normal volume, 70% quieter between them, the call volume back after",
      (_c1, _low, _c2, _hp.v, b.ducked, b.cue_was) == (0.8125, 0.25, 0.8125, 0.0625, {}, None), str((_c1, _low, _c2, _hp.v, b.ducked)))
_seen, _chirps[:] = [], []; B.smc_chirp.play = lambda k: _seen.append((k, _hp.v))
b.ask_chirp = b.ask_quiet_on = True; b.ask_pause = False; b.ask_heard = False
b.ask.state = "listening"; b.ask.up.clear()
for _ in range(50): b.drive_ask(); B.time.sleep(0.02)
_mid = _hp.v; b.ask.up.set()
for _ in range(50): b.drive_ask(); B.time.sleep(0.02)
check("headphones get both chirps, like speakers", (_seen, _mid, _hp.v) == ([("start", 0.8125), ("stop", 0.8125)], 0.25, 0.0625), str((_seen, _mid, _hp.v)))
b.ask.state = "off"; B.smc_chirp.play = _chirps.append
b.duck_headphones(True); _hp.v = 0.8125; b.duck_headphones(False)
check("back in music mode the normal volume is left alone", _hp.v == 0.8125 and not b.ducked)
b.ask_level = None
b.duck_headphones(True); _hp.v = 0.5; b.duck_headphones(False)
check("a headphone volume changed while asking is kept", _hp.v == 0.5 and not b.ducked)
_pr, b.ask.press = b.ask.press, lambda n, a: True
b.light, b.light_enabled = "done", True; b.ask_press(5, {}); _onhp = (b.ask_pause, b.ask_duck, b.light)
b.current_output = lambda ask=True: "Speakers (USB)"; b.ask_press(5, {}); _onsp = (b.ask_pause, b.ask_duck)
check("on headphones the sound plays on quietly, on speakers it's paused, and asking clears the status light",
      (_onhp, _onsp) == ((False, 0.7, "off"), (True, 0)), str((_onhp, _onsp)))
b.ask_press(5, {"speaker_volume": 20}); _sp20 = (b.ask_pause, b.ask_speaker_vol)
class Fine(Ep):
    v = 0.5
    def GetMasterVolumeLevelScalar(self): return self.v
    def SetMasterVolumeLevelScalar(self, v, _): self.v = v
_svd = dict(_devs); _usb2, _dell2 = Fine(), Fine(1); _devs.update({"Speakers (USB)": _usb2, "DELL (Display)": _dell2})
_hpv, _at = _hp.v, []; B.smc_chirp.play = lambda k: _at.append((k, round(_usb2.v, 2)))
b.ask_heard, b.ask.state = False, "listening"; b.ask.up.clear()
for _ in range(20): b.drive_ask(); B.time.sleep(0.02)
_mid2, _sv2 = (round(_usb2.v, 2), _usb2.m, _dell2.v, _hp.v), B.json.load(open(B.STATE_PATH))["ducked"]
b.ask.up.set(); b.drive_ask(); _now2 = _usb2.v
for _ in range(60): b.drive_ask(); B.time.sleep(0.02)
check("speaker_volume = 20: speakers drop to 20% of their volume and media keeps playing, muted ones and headphones are left alone",
      _sp20 == (False, 0.2) and _mid2 == (0.1, 0, 0.5, _hpv) and list(_sv2) == ["Speakers (USB)"], str((_sp20, _mid2, _sv2)))
check("speaker_volume: back up the moment the button is let go, both cues at the normal volume",
      _now2 == 0.5 and not b.ducked and _at == [("start", 0.5), ("stop", 0.5)], str((_now2, b.ducked, _at)))
b.ask.up.clear(); b.ask_chirp = False; b.drive_ask(); _usb2.v = 0.7; b.ask.up.set(); b.drive_ask()
check("speaker_volume: a volume changed while asking is kept", _usb2.v == 0.7 and not b.ducked)
B.smc_chirp.play = _chirps.append; b.ask.state = "off"; b.ask.up.clear(); _devs.update(_svd)
b.ask_press(5, {}); check("without speaker_volume the speakers are still muted and media paused", (b.ask_pause, b.ask_speaker_vol) == (True, 0))
b.ask_chirp, b.ask.state = False, "listening"
b.ask.press, b.current_output, _devs["Headphones (WH)"] = _pr, _svo, _plain; b.ask_hp, b.ask_level = False, None
b.ask_quiet_on = True; b.drive_ask(); _gone = _devs.pop("Speakers (USB)"); b.ask.state = "off"; b.drive_ask()
_devs["Speakers (USB)"] = _gone; b.drive_ask()
check("speakers unplugged mid-question are unmuted when they come back", _gone.m == 0 and not b.quieted)
_kd, _kc, _kout, _kw, _kst = dict(_devs), b.cfg, b.current_output, b.wake_busy, b.strip
_ks, _kh = Fine(), Fine(); _devs.clear(); _devs.update({"Speakers (USB)": _ks, "Headphones (WH)": _kh}); b.ducked.clear()
b.cfg, b.strip = {"strips": {"strip7": {"target": "pythonw.exe", "knob": {"action": "ask_level", "step": 5}}}}, lambda n: object()
b.wake_busy, b.current_output, b.ask_keep, b.ask_quiet_done, b.duck_until, b.cue_was = lambda: False, lambda ask=True: "Speakers (USB)", 40, False, 0.0, None
b.speaker.talking = None; b.ask.state = "off"; b.ask.up.set(); b.drive_ask(); b.duck_until = 0.0
b.on_knob(7, 2); b.drive_ask(); _k1 = (b.ask_keep, round(_ks.v, 3), _kh.v, "Speakers (USB)" in B.json.load(open(B.STATE_PATH))["ducked"])
b.on_knob(7, 65); b.drive_ask(); _k2 = round(_ks.v, 3); b.preview_until = B.time.time() - 1; b.drive_ask(); _k3 = (_ks.v, dict(b.ducked))
check("the ask_level knob previews the level on the output in use, then puts it back", (_k1, _k2, _k3) == ((50, 0.25, 0.5, True), 0.225, (0.5, {})), str((_k1, _k2, _k3)))
_pr2, b.ask.press = b.ask.press, lambda n, a: True
b.on_knob(7, 1); b.ask_press(5, {"speaker_volume": 20}); _k4 = (_ks.v, b.ask_speaker_vol, b.ask_pause, b.preview_until)
check("a question right after turning it starts from the normal volume and uses the knob's level", _k4 == (0.5, 0.5, False, 0.0), str(_k4))
b.ask_chirp, b.ask_heard, b.ask.state = False, False, "listening"; b.ask.up.clear(); b.drive_ask(); _k5 = round(_ks.v, 3)
b.on_knob(7, 64 + 10); _k6 = (_ks.v, _ks.m); b.on_knob(7, 4); _k7 = (round(_ks.v, 3), _ks.m); b.ask.up.set(); b.drive_ask()
check("turned while talking it works at once, down to silence and back up, and the normal volume returns", (_k5, _k6, _k7, _ks.v, _ks.m, b.ducked, b.quieted) == (0.25, (0, 1), (0.1, 0), 0.5, 0, {}, set()), str((_k5, _k6, _k7, _ks.v, _ks.m, b.ducked, b.quieted)))
b.ask_end_t = 0.0; b.current_output = lambda ask=True: "Headphones (WH)"; b.ask_keep = 60; b.ask_press(5, {"duck": 70}); b.ask_chirp = False; b.ask.up.clear(); b.drive_ask(); _k8 = round(_kh.v, 3)
b.on_knob(7, 8); _k9 = round(_kh.v, 3); b.ask.up.set(); b.drive_ask()
check("on headphones too, up to the full volume", (_k8, _k9, _kh.v, b.ducked) == (0.3, 0.5, 0.5, {}), str((_k8, _k9, _kh.v, b.ducked)))
b.ask.up.set(); b.ask_keep, b.ask_heard, b.duck_until, b.ask_end_t, b.ask_quiet_done, _hf = 40, False, 0.0, 0.0, False, b.ask.hands_free
for _out, _ep in (("Speakers (USB)", _ks), ("Headphones (WH)", _kh)):
    b.current_output = lambda ask=True, o=_out: o; b.ask.up.set(); b.ask_heard, b.duck_until, b.ask_end_t = False, 0.0, 0.0
    b.early_go = {"speaker_volume": 20}; b.drive_ask(); _w1 = _ep.v; b.early_at = B.time.time() - 0.01; b.drive_ask(); _w2 = round(_ep.v, 3); b.drive_ask(); _w3 = round(_ep.v, 3)
    b.end_early(); _w4 = _ep.v; b.drive_ask()
    check(f"hey Claude turns {_out} down with the chirp, seconds before Claude records; a quick command finds the normal volume", (_w1, _w2, _w3, _w4, _ep.v, b.ducked) == (0.5, 0.2, 0.2, 0.5, 0.5, {}), str((_w1, _w2, _w3, _w4, b.ducked)))
    b.early_go = {"speaker_volume": 20}; b.drive_ask(); b.early_at = B.time.time() - 0.01; b.drive_ask(); b.ask_press(5, {"speaker_volume": 20}); b.drive_ask(); _w1 = round(_ep.v, 3)
    b.ask.hands_free, b.woke = lambda: True, True; b.ask.up.clear(); b.drive_ask(); _w2 = round(_ep.v, 3); b.ask.up.set(); b.ask.hands_free = _hf; b.drive_ask(); b.duck_until = 0.0; b.drive_ask()
    check(f"and {_out} stays down into the question, then comes back", (_w1, _w2, _ep.v, b.ducked) == (0.2, 0.2, 0.5, {}), str((_w1, _w2, _ep.v, b.ducked)))
b.current_output = lambda ask=True: "Speakers (USB)"; b.ask_heard = False; b.early_go = {"speaker_volume": 20}; b.drive_ask(); b.early_at = B.time.time() - 0.01; b.drive_ask(); _w1 = round(_ks.v, 3); b.early_until = B.time.time() - 1; b.drive_ask()
check("hey Claude: the sound comes back by itself if no question starts", (_w1, _ks.v, b.ducked) == (0.2, 0.5, {}), str((_w1, _ks.v, b.ducked)))
b.ask_stop_chirp_at = b.ask_cue_at = 0.0; b.woke = False
b.ask.press, b.ask.state, b.ask_keep, b.ask_hp, b.ask_level, b.duck_until = _pr2, "off", None, False, None, 0.0
_devs.clear(); _devs.update(_kd); b.cfg, b.current_output, b.wake_busy, b.strip = _kc, _kout, _kw, _kst
_spk, b.cfg = b.cfg, {"buttons": {"select7": {"action": "ask_claude", "speak_light": True}, "select1": {"action": "status_light"}},
                      "strips": {"strip7": {"target": B.pid_exe(os.getpid())}}}
_s7, _s1 = B.NAME_TO_NOTE["select7"], B.NAME_TO_NOTE["select1"]
def lamps(): b.drive_light(); b.drive_speak_light(); return bool(b.leds.get(_s7)), bool(b.leds.get(_s1))
b.out, b.leds, _said = type("Midi", (), {"send": lambda self, m: None})(), {}, []
_say, b.speaker.say = b.speaker.say, lambda *a, **k: _said.append(k) or 1
b.ask.note, b.light_enabled = None, True
b.ask.sent_t = B.time.time(); b.api_light("off"); b.api_speak("hi"); b.speaker.talking = object(); _l1 = lamps()
b.speaker.talking = None; _l2 = lamps(); b.api_light("done"); _l3 = lamps()
check("spoken answer: speak_light is on only while talking, the status light stays dark", (_l1, _l2, _l3) == ((True, False), (False, False), (False, False)), str((_l1, _l2, _l3)))
check("speaking leaves the voice's level to its strip", _said[-1] == {"own_volume": False}, str(_said))
b.api_light("waiting"); _rem = b.light
check("no reminder blinking a minute after a spoken answer", _rem == "off", _rem)
b.voice_code = True; b.save_state(); _st = B.json.load(open(B.STATE_PATH))
check("a restart remembers that the question was spoken", _st["voice_code"] is True and _st["voice_done"] is False, str(_st))
b.ask.sent_t = 0.0; b.api_light("off"); b.api_light("done"); _l4 = lamps()
check("typed questions still light the status light when done", _l4 == (False, True), str(_l4))
b.api_light("off"); b.voice_code = b.voice_done = False; b.ask.sent_t = 0.0; b.api_speak("hi"); b.api_light("done"); _l5 = lamps()
check("an answer spoken in a normal chat doesn't swallow a Claude Code done", _l5 == (False, True), str(_l5))
b.api_light("off"); b.ask.note, b.ask.state = _s7, "sending"
_busy, b.ask.busy = b.ask.busy, lambda: False
_led = b.ask.led
def _ends_meanwhile(): b.ask.state = "off"; return True
b.ask.led = _ends_meanwhile; b.drive_ask(); b.ask.led = _led; b.drive_ask(); del b.ask.busy
check("an ask button never stays lit after its question is sent", not b.leds.get(_s7) and b.ask.note is None)
# ---- the ask button pulses while Claude thinks ----
b.api_light("off"); _r7 = B.NAME_TO_NOTE["rec7"]; b.cfg["buttons"]["rec7"] = {"action": "ask_claude", "app": "current"}
_pr2, b.ask.press = b.ask.press, lambda n, a: True
def sent(note, app):                         # a question goes out; no waiting for the real thing
    b.ask_press(note, {"app": app}); b.ask.note, b.ask.state = note, "off"; b.ask.sent_t = time.time(); b.drive_ask()
def pulse(note):                             # lit right away, dark after 1.5 s, lit again after 3 s
    if not b.think: return None
    out, t = [], b.think["t"]
    for k in (0.1, 1.6, 3.1): b.think["t"] = time.time() - k; b.drive_think(); b.drive_speak_light(); out.append(bool(b.leds.get(note)))
    b.think["t"] = t; return out
UP = [True, False, True]
sent(_r7, "current"); _a1 = pulse(_r7); b.api_light("off"); _a2 = (b.think["code"], pulse(_r7)); b.api_speak("hi"); _a3 = pulse(_r7); b.api_light("done")
check("the ask button pulses from sending until Claude Code is done, also while the answer is read out",
      (_a1, _a2, _a3, b.think, bool(b.leds.get(_r7))) == (UP, (True, UP), UP, None, False), str((_a1, _a2, _a3, b.think)))
sent(_r7, "chat"); _a1 = pulse(_r7); b.api_light("done"); _a2 = pulse(_r7); b.api_speak("hi")
check("in a normal chat it pulses until the answer is spoken; Claude Code finishing elsewhere changes nothing", (_a1, _a2, b.think) == (UP, UP, None), str((_a1, _a2, b.think)))
sent(_r7, "current"); b.api_light("done"); _a1 = pulse(_r7); b.ask.sent_t -= 60; b.api_light("off"); _a2 = bool(b.think and b.think["code"]); b.api_light("done")
check("a question queued behind a running answer keeps pulsing until its own answer", (_a1, _a2, b.think) == (UP, True, None), str((_a1, _a2, b.think)))
sent(_r7, "current"); b.api_light("off"); b.voice_end = 0; b.api_light("waiting"); _a1 = pulse(_r7); b.api_light("off"); _a2 = pulse(_r7)
check("no pulse while Claude waits for you, and it goes on after", (_a1, _a2) == ([False] * 3, UP), str((_a1, _a2)))
b.save_state(); check("a restart keeps the pulse", B.json.load(open(B.STATE_PATH))["think"]["note"] == _r7)
b.ask_press(_r7, {"app": "current"}); check("pressing the button again ends the pulse", b.think is None and not b.leds.get(_r7))
b.ask.note, b.ask.state = _r7, "off"; b.drive_ask(); check("a question that wasn't sent doesn't pulse", b.think is None)
sent(_s7, "code"); b.think["t"] -= 31; b.drive_think(); check("a new Claude Code session that never starts stops pulsing after 30 s", b.think is None and not b.leds.get(_s7))
sent(_s7, "code"); b.speaker.talking = object(); _a1 = pulse(_s7); b.speaker.talking = None; _a2 = pulse(_s7); b.think_stop()
check("speak_light stays solid while talking, pulses otherwise", (_a1, _a2) == ([True] * 3, UP), str((_a1, _a2)))
b.restart_pending, b.ask_end_t = time.time() - 1, 0
b.ask.state = "listening"; _a1 = b.restart_due(); b.ask.state, b.ask.busy = "sending", lambda: True; _a2 = b.restart_due(); del b.ask.busy; b.ask.state = "off"
check("a restart waits until the question has been sent", (_a1, _a2, b.restart_due()) == (False, False, True))
b.restart_pending, b.ask.press, b.ask_t0, b.ask_last = False, _pr2, float("inf"), None
b.speaker.say, b.cfg = _say, _spk
b.out = _sv_out
_calls = []
b.ask.press, b.ask.release = (lambda n, a: _calls.append("down")), (lambda: _calls.append("up"))
b.cfg.setdefault("buttons", {})["rec1"] = {"action": "ask_claude"}; b.ask.note = 0
b.on_button(0, True); b.on_button(0, False)
check("ask_claude button passes on both press and release", _calls == ["down", "up"], str(_calls))
_said, _say3 = [], b.speaker.say; b.speaker.say = lambda t, *a, **k: _said.append(t) or len(t)
b.cfg["buttons"]["mute7"], b.last_answer = {"action": "repeat_answer"}, ""
b.do_button("mute7", 7, b.cfg["buttons"]["mute7"]); b.api_speak("the answer"); b.do_button("mute7", 7, b.cfg["buttons"]["mute7"]); b.save_state()
check("repeat_answer says the last spoken answer again, also after a restart", _said == ["the answer"] * 2 and B.json.load(open(B.STATE_PATH))["last_answer"] == "the answer", str(_said))
_bz, _stops = [True], []; b.speaker.busy, b.speaker.stop = lambda: _bz[0], lambda: _stops.append(1)
b.do_button("mute7", 7, b.cfg["buttons"]["mute7"]); _a1 = (len(_said), len(_stops)); _bz[0] = False; b.do_button("mute7", 7, b.cfg["buttons"]["mute7"])
check("repeat_answer stops an answer that's playing, and repeats it on the next press", (_a1, len(_said)) == ((2, 1), 3), str((_a1, _said)))
del b.speaker.busy, b.speaker.stop
b.speaker.say = _say3
b.ask.chat, b.ask.sent_new = {"id": A, "title": "old"}, 123.0
b.cfg["buttons"]["mute7"] = {"action": "ask_new_chat"}
b.do_button("mute7", 7, b.cfg["buttons"]["mute7"])
check("ask_new_chat makes the next question start a new chat", b.ask.chat is None and b.ask.sent_new is None)
_cues, _sv_play = [], B.smc_chirp.play
B.smc_chirp.play = _cues.append
b.light_enabled = True
b.think = {"note": 7, "app": "code", "t": time.time(), "code": True, "wait": False, "queued": False}
b.set_light("waiting"); b.api_light("failed")
check("a turn that dies on an API error stops the pulse, turns the light off and plays the error cue",
      b.think is None and b.light == "off" and _cues == ["error"], str((b.think, b.light, _cues)))
b.api_light("waiting")
check("the 'waiting' reminder right after an error is ignored", b.light == "off", b.light)
b.fail_t = 0.0
b.think = {"note": 7, "app": "same", "t": time.time(), "code": False, "wait": False, "queued": False}
b.do_button("select1", 1, {"action": "status_light"})
check("Select 1 (status light) clears a pulse that won't end", b.think is None)
b.think = {"note": 7, "app": "same", "t": time.time() - b.CHAT_MAX - 1, "code": False, "wait": False, "queued": False}
b.drive_think()
check("a normal-chat pulse with no answer stops after CHAT_MAX", b.think is None)
B.smc_chirp.play = _sv_play
check("the error cue is valid WAV data", B.smc_chirp.SOUNDS["error"][:4] == b"RIFF")

# ----- "hey Claude" (smc_wake) -----
import smc_wake
_np = smc_mics.np
def bursts(*parts, room=2):                   # parts: (seconds, rms); returns the length in s of everything that gets judged
    c, out = smc_wake.Bursts(), []
    for secs, v in ((1, room), *parts, (1, room)):
        for _ in range(int(secs * 50)):
            g = c.feed(_np.full(320, v, _np.int16))
            if g is not None: out.append(round(len(g) / 16000, 1))
    return out
check("hey Claude: soft speech is cut out, a click or steady noise isn't", (bursts((0.8, 120)), bursts((0.1, 3000)), bursts(room=900)) == ([1.3], [], []), str((bursts((0.8, 120)), bursts((0.1, 3000)), bursts(room=900))))
check("hey Claude: only the start of a long sentence is judged, the next one again", len(bursts((6, 2000))) == 1 and len(bursts((6, 2000), (0.5, 2), (0.6, 2000))) == 2)
check("hey Claude: headphones' microphones and the virtual cable are left alone",
      [n for n in ("Headset (WH-1000XM4)", "CABLE Output (VB-Audio Virtual ", "Microphone (K66)", "Microphone Array (Intel® Smart ") if smc_wake.usable(n)] == ["Microphone (K66)", "Microphone Array (Intel® Smart "])
import smc_whisper
check("hey Claude: the words have to start with it", [bool(smc_whisper.WORD.match(t)) for t in ("Hey, Claude.", "hi Claude, what time is it", "Claude.", "Take a look.", "I said hey Claude", "Hey Claudia")] == [True, True, False, False, False, False])
_lines, _sv_log = [], B.log.info; B.log.info = lambda f, *a: _lines.append(f % a)
for _t in ("And you should be hearing my voice", "Claude said it was fine", "Okay good.", "Hey, Cloud.", "Claude."): b.wake_other("m", 0.9, _t)
B.log.info = _sv_log; check("hey Claude: near misses are logged, what else is said in the room isn't", len(_lines) == 2, str(_lines))
class Says:                                   # a recognizer that hears "hey Claude" in anything loud enough
    def __init__(s, yes=True): s.yes, s.n = yes, 0
    def hear(s, x): s.n += 1; return s.yes, 0.9, "hey claude"
    def close(s): pass
def wake_run(script, busy=lambda: False, names=None, yes=True, secs=1.0, listening=lambda: True):
    """The real thread on a fake microphone; script(t) = its level at t s. Returns what happened to the question."""
    class Mk:
        opened = []
        def __init__(s, i, *a): Mk.opened.append(i); s.n = 0
        def read(s):
            k = int((time.perf_counter() - t0) / 0.02); o = [_np.full(320, script(j * 0.02), _np.int16) for j in range(s.n or k, k)]; s.n = k; return o
        def close(s): pass
    ends, live, t0 = [], [True], time.perf_counter()
    def end(what): ends.append(what); live[0] = False
    def feed(given):                          # AllMics' part: reads the microphones and passes the levels on
        while live[0] and time.perf_counter() - t0 < secs:
            for n, m in given[0].items():
                for x in m.read(): given[3](n, smc_wake.rms(x))
            time.sleep(0.01)
    def take(given):
        ends.append(sorted(given[0])); B.threading.Thread(target=feed, args=(given,), daemon=True).start(); return lambda: live[0], listening, (lambda q: end("send")), (lambda: end("drop"))
    sv = smc_mics.Stream, smc_mics.wave_devices
    smc_mics.Stream, smc_mics.wave_devices = Mk, lambda out=False: (names or (lambda: {"K66": 0}))()
    w = smc_wake.Wake(lambda s, t: take, busy, ears=Says(yes)); w.SILENCE, w.FIRST, w.RESCAN = 0.4, 1.2, 0.1
    time.sleep(secs); w.stop(); w.thread.join(3); smc_mics.Stream, smc_mics.wave_devices = sv; return ends, Mk.opened
_said = lambda t: 2000 if 0.4 < t < 1.0 else 1500 if 1.5 < t < 2.2 else 2
_a1 = wake_run(_said, secs=3.2)[0]
check("hey Claude: a question after it is sent once you pause", _a1 == [["K66"], "send"], str(_a1))
_a1 = wake_run(lambda t: 2000 if 0.4 < t < 1.0 else 2, secs=3.2)[0]
check("hey Claude: nothing said after it cancels the question", _a1 == [["K66"], "drop"], str(_a1))
_a1 = wake_run(_said, secs=3.2, listening=lambda: False)[0]
check("hey Claude: it never sends before Claude is listening", _a1 == [["K66"]], str(_a1))
_a1 = wake_run(_said, yes=False, secs=2.5)[0]; check("hey Claude: other words start nothing", _a1 == [], str(_a1))
_t1 = time.perf_counter(); _a1 = wake_run(lambda t: 2, secs=1.4, names=lambda: {"K66": 0, "laptop": 1} if time.perf_counter() - _t1 < 0.5 else {"CABLE Output (VB-": 0, "K66": 1, "laptop": 2} if time.perf_counter() - _t1 < 0.9 else {"K66": 1, "laptop": 2, "usb": 3})[1]
check("hey Claude: renumbered microphones stay open, a new one is picked up", len(_a1) == 5, str(_a1))
_wk, _made = smc_wake.Wake, []
class FakeWake:
    def __init__(s, word, busy, threshold, on_other=None, **k): s.threshold, s.on = threshold, True; _made.append(s)
    def stop(s): s.on = False
smc_wake.Wake = FakeWake; b.wake, b.wake_cfg, b.wake_mode, b.wake_enabled, _sv = None, None, None, False, b.cfg
b.cfg = {}; b.start_wake(); _a1 = len(_made)
b.cfg = {"wake": {"mode": "trial", "threshold": 0.7}}; b.start_wake(); b.start_wake(); _a2 = (len(_made), _made[-1].threshold)
b.cfg = {"wake": {"mode": "off"}}; b.start_wake()
check("hey Claude: off unless [wake] asks for it, started once, stopped again", (_a1, _a2, _made[-1].on, b.wake) == (0, (1, 0.7), False, None), str((_a1, _a2)))
b.cfg = {"wake": {"mode": "on"}, "buttons": {"up": {"action": "wake_toggle"}}}; b.start_wake(); _a0, _up = b.wake, B.NAME_TO_NOTE["up"]
_said, _say4, b.say_answer = [], b.say_answer, lambda t, notice=False: _said.append(t)
b.do_button("up", _up, b.cfg["buttons"]["up"]); _a1 = (b.wake_enabled, b.wake, _a0.on, sum(o for o, _ in b.anims[_up][1])); b.start_wake(); _a2 = b.wake; b.save_state()
_a3 = B.json.load(open(B.STATE_PATH)).get("wake_enabled"); b.api_wake(True); _a4 = (b.wake_enabled, bool(b.wake), sum(o for o, _ in b.anims[_up][1]))
check("the hey Claude switch: off closes the microphones, lights up 3 times and survives a restart; on lights up once", (_a1, _a2, _a3, _a4) == ((False, None, False, 3), None, False, (True, True, 1)), str((_a1, _a2, _a3, _a4)))
check("it says so out loud, without the wake words in front", _said == ["Listening for Hey Claude is off.", "Listening for Hey Claude is on."] and not any(smc_whisper.WORD.match(t) for t in _said), str(_said))
b.say_answer, b.cfg = _say4, {"wake": {"mode": "off"}}; b.start_wake(); b.anims.clear(); check("editing mode in the config moves the switch too", not b.wake_enabled and b.wake is None)
smc_wake.Wake = _wk
b.cfg = {"buttons": {"select7": {"action": "ask_claude", "speak_light": True}}}; _s7n = B.NAME_TO_NOTE["select7"]; b.ask.note, b.think = None, None
_sv_out2, b.out = b.out, type("O", (), {"send": lambda s, m: None})(); b.speaker.talking = object(); b.notice = True; b.drive_speak_light(); _a1 = bool(b.leds.get(_s7n)); b.notice = False; b.drive_speak_light(); _a2 = bool(b.leds.get(_s7n))
b.speaker.talking = None; b.drive_speak_light(); b.out = _sv_out2
check("Select 7 lights up for an answer, not for the switch's own message", (_a1, _a2) == (False, True), str((_a1, _a2)))
_sp = B.Smtc.song_pos
check("moving through a song counts from where it is now and stays inside it", (_sp(100, 300, 7, True, 5), _sp(100, 300, 7, False, -5), _sp(3, 300, 0, True, -10), _sp(290, 300, 5, True, 20)) == (112, 95, 0, 299))
_seeks, _sk = [], B.smtc.seek; B.smtc.seek = lambda app, secs: _seeks.append((app, secs)); _sv_c, _sv_s = b.cfg, b.strip
b.cfg, b.strip = {"strips": {"strip1": {"target": "Spotify.exe", "knob": {"action": "seek", "step": 5}}}}, lambda n: object()
b.on_knob(1, 2); b.on_knob(1, 65); B.smtc.seek, b.cfg, b.strip = _sk, _sv_c, _sv_s
check("a seek knob moves the song forward and back", _seeks == [("Spotify.exe", 10.0), ("Spotify.exe", -5.0)], str(_seeks))
b.cfg, b.restart_pending, b.ask_end_t, b.follow_go, b.follow = {"buttons": {"rec7": {"action": "ask_claude", "speak": True}}}, False, 0, None, None
b.ask.state, b.ask.held_t, b.speaker.talking = "off", None, None
b.wake_enabled, b.cfg["wake"] = True, {"mode": "trial"}; _a1 = b.wake_word({"m": 0.9}, "x"); b.cfg["wake"] = {"mode": "on"}
b.speaker.talking = object(); _a2 = b.wake_word({"m": 0.9}, "x"); b.speaker.talking = None
b.ask.state = "listening"; _a3 = b.wake_word({"m": 0.9}, "x"); b.ask.state = "off"
check("hey Claude: ignored in a trial, while an answer is read out and during a question", (_a1, _a2, _a3) == (None,) * 3)
_cues = []; B.smc_chirp.play = _cues.append; _tk = b.wake_word({"m": 0.9}, "x"); _tk("mics"); B.smc_chirp.play = _sv_play; _go, b.follow_go = b.follow_go, None
check("hey Claude: it chirps and starts a question in the one ongoing chat, with the button's settings",
      _cues == ["start"] and _go[0] == B.NAME_TO_NOTE["rec7"] and _go[1]["app"] == "same" and _go[1]["speak"] and _go[2] == "mics", str((_cues, _go)))
class FakeFollow:
    made = []
    def __init__(s, *a): FakeFollow.made.append(a)
    def stop(s): pass
_sv_f, smc_follow.FollowUp, _sv_o = smc_follow.FollowUp, FakeFollow, b.current_output
def after_answer(wake, out): FakeFollow.made.clear(); b.cfg = {**b.cfg, "wake": wake}; b.wake_enabled = wake.get("mode") == "on"; b.current_output = lambda ask=True: out; b.start_follow(); return [(m[2], bool(m[3]), m[5]("Headset (WH-1000XM4)"), m[5]("Microphone (K66)")) for m in FakeFollow.made]
_a1 = (after_answer({"mode": "on"}, "Headphones (WH-1000XM4)"), after_answer({"mode": "on"}, "Speakers (USB)"), after_answer({"mode": "on", "follow_secs": 0}, "Speakers (USB)"), after_answer({}, "Speakers (USB)"))
check("with hey Claude on, it listens 5 s after an answer; on headphones their microphone stays closed", _a1 == ([(5.0, True, False, True)], [(5.0, True, True, True)], [], []), str(_a1))
_c1 = {"voice": {"speak": True, "follow_up": True, "send_delay": 2.5}, "buttons": {"solo7": {"action": "ask_claude", "app": "chat"}, "rec7": {"action": "ask_claude", "send_delay": 1}, "mute7": {"action": "repeat_answer"}}}
B.share_ask(_c1); _bt = _c1["buttons"]
check("[voice] reaches every ask button, a button's own setting wins, other buttons are left alone",
      (_bt["solo7"], _bt["rec7"], _bt["mute7"]) == ({"action": "ask_claude", "app": "chat", "speak": True, "follow_up": True, "send_delay": 2.5}, {"action": "ask_claude", "send_delay": 1, "speak": True, "follow_up": True}, {"action": "repeat_answer"}), str(_bt))
_sv_c2, b.cfg = b.cfg, {"buttons": _bt}
_a1 = [len(after_answer(w, "Speakers (USB)")) for w in ({"mode": "off"}, {"mode": "on"}, {"mode": "off", "follow_secs": 0})] + [after_answer({"mode": "off", "follow_secs": 8}, "Speakers (USB)")[0][0]]
check("follow_up listens for a reply with hey Claude off too, and the Voice tab's seconds count", _a1 == [1, 1, 0, 8.0], str(_a1)); b.cfg = _sv_c2
_sv_sp, _t = (b.speaker.run, b.speaker.talking), object(); b.speaker.run, b.speaker.talking = _t, object()
after_answer({"mode": "on"}, "Speakers (USB)"); _is = FakeFollow.made[0][0]; _a1 = _is(); b.speaker.talking = _t; _a2 = _is(); b.speaker.run = object(); _a3 = _is(); b.speaker.talking = None
check("an answer that cuts off another one is still followed by the listening", (_a1, _a2, _a3, _is()) == (False, True, True, False), str((_a1, _a2, _a3))); b.speaker.run, b.speaker.talking = _sv_sp
class HpSes: on_default, State = True, 1
_sv_h, _hs = (b.audio.sessions, b.think, b.follow, b.ask_end_t, b.cfg), []; b.follow, b.think, b.ask_end_t = None, None, 0
def hp(out, t, playing, wake={}):
    b.cfg = {**b.cfg, "wake": wake}; b.current_output = lambda ask=True: out; b.audio.sessions = [("spotify.exe", 1, HpSes)] if playing else []; b.hp_look = 0; b.drive_hp(t); return b.hp_ok
_t0 = time.time(); b.hp_used = 0
_a1 = (hp("Speakers (USB)", _t0, True), hp("Headphones (WH-1000XM4)", _t0, True), hp("Headphones (WH-1000XM4)", _t0 + 10, False), hp("Headphones (WH-1000XM4)", _t0 + 16, False), hp("Headphones (WH-1000XM4)", _t0 + 17, True), hp("Speakers (USB)", _t0, False, {"headphones": False}))
check("hey Claude: the headphones' microphone only while nothing plays on them, or the sound is elsewhere", _a1 == (True, False, False, True, False, False), str(_a1))
b.audio.sessions, b.think, b.follow, b.ask_end_t, b.cfg = _sv_h
check("hey Claude: headphones' microphone can be let in, the virtual cable never", smc_wake.usable("Headset (WH-1000XM4)", True) and not smc_wake.usable("CABLE Output (VB-Audio Virtual ", True))
import smc_taps
def taps(*steps):
    p = smc_taps.Pairs(); p.state = {"spotify": 4, "chrome": 5}
    return [p.toggle(app, st, title, t, h) for app, st, title, t, h in steps]
S_, C_ = "spotify", "chrome"
check("headphone taps: pause and play again within 5 s counts, once", taps((S_, 5, "a", 10, 9), (S_, 4, "a", 14.8, 9)) == [None, "go"] and taps((S_, 5, "a", 10, 9), (S_, 4, "a", 15.2, 9)) == [None, None] and taps((S_, 5, "a", 10, 9), (S_, 4, "a", 12, 9), (S_, 5, "a", 13, 9), (S_, 4, "a", 20, 9)) == [None, "go", None, None])
check("headphone taps: also when the music was paused", taps((C_, 4, "v", 10, 9), (C_, 5, "v", 11, 9)) == [None, "go"])
check("headphone taps: a flicker, the next song, or the keyboard doesn't count",
      [taps((S_, 5, "a", 10, 9), x)[1] for x in ((S_, 4, "a", 10.1, 9), (S_, 4, "b", 11, 9), (S_, 4, "a", 11, 0.1))] == ["too fast for two double taps", "another song", "the keyboard, mouse or mixer was used"])
check("headphone taps: each tap may land in another app; one that changes both at once is one tap", (taps((C_, 4, "v", 10, 9), (S_, 5, "a", 11, 9)), taps((S_, 5, "a", 10, 9), (C_, 4, "v", 10.1, 9)), taps((S_, 5, "a", 10, 9), (C_, 4, "v", 10.1, 9), (S_, 4, "a", 12, 9))) == ([None, "go"], [None, None], [None, None, "go"]))
check("headphone taps: the same state twice is nothing", taps((S_, 4, "a", 10, 9), (S_, 5, "a", 11, 9), (S_, 5, "a", 11.2, 9), (S_, 4, "a", 12, 9)) == [None, None, None, "go"])
def watched(pages, real=True):
    """Two toggles of Chrome 1.5 s apart, the last one now, through the real Watch."""
    import asyncio, types as _ty
    got, w = [], smc_taps.Watch.__new__(smc_taps.Watch); now = time.monotonic()
    w.pairs, w.on_go, w.pages, w.AROUND = smc_taps.Pairs(), got.append, (lambda app: pages and pages(now)), 0.3; w.pairs.state = {"Chrome": 4}
    async def title(): return _ty.SimpleNamespace(title="xQc")
    async def both():
        s = _ty.SimpleNamespace(try_get_media_properties_async=title)
        await w._toggle(s, "Chrome", 5, now - 1.5, 9); await w._toggle(s, "Chrome", 4, now, 9)
    asyncio.run(both()); return got
_a1 = (watched(lambda n: []), watched(lambda n: [n]), watched(lambda n: [n - 1.45, n + 0.1]), watched(None))
check("headphone taps: a page that pauses and plays by itself doesn't count, the headphones do", _a1 == ([], [], ["Chrome"], ["Chrome"]), str(_a1))
_sv_c = b.link; b.link = __import__("types").SimpleNamespace(live_exes={"chrome.exe"}, hands=[(5.0, "chrome"), (6.0, "brave")])
_a1 = (b.tap_hands("Chrome"), b.tap_hands("Spotify.exe"), b.tap_hands("Brave")); b.link = _sv_c
check("headphone taps: only a linked browser is asked", _a1 == ([5.0], None, None), str(_a1))
class FakeQ:
    made = []
    def __init__(s, cue, take, nothing=None, text=None): FakeQ.made.append(cue)
    def alive(s): return False
def tap_run(script, secs, text=None):
    """The real question on a fake headphones' microphone; script(t) = its level at t s."""
    class Mk:
        def __init__(s, i, *a): s.n = 0
        def read(s): k = int((time.perf_counter() - t0) / 0.02); o = [_np.full(320, script(j * 0.02), _np.int16) for j in range(s.n, k)]; s.n = k; return o
        def close(s): got.append("closed")
    got, t0 = [], time.perf_counter()
    def take(given):
        tr = given[1][given[2]]; got.append("open"); got.append(bool(tr.buf[tr.mark - tr.start:][:1600].max() < 100 and tr.buf[tr.mark - tr.start:].max() > 1000))
        return (lambda: False), (lambda: True), (lambda q: None), (lambda: None)
    sv = smc_mics.Stream, smc_mics.wave_devices
    smc_mics.Stream, smc_mics.wave_devices = Mk, lambda out=False: {"Headset (WH-1000XM4)": 0}
    class Q(smc_taps.Question): FIRST = 1.5
    q = Q(lambda: got.append("cue"), take, lambda: got.append("nothing"), text); q.thread.join(secs)
    smc_mics.Stream, smc_mics.wave_devices = sv; return got
_a1 = tap_run(lambda t: 2, 4)
check("headphone taps: Claude isn't opened when nobody speaks", _a1 == ["cue", "nothing", "closed"], str(_a1))
_a1 = (tap_run(lambda t: 90 if 1.0 < t < 1.5 else 2, 6, lambda x: "you"), tap_run(lambda t: 2000 if 1.0 < t < 1.5 else 2, 6, lambda x: ""))
check("headphone taps: a faint sound, or a bump without words, doesn't open Claude", _a1 == (["cue", "nothing", "closed"],) * 2, str(_a1))
_a1 = tap_run(lambda t: 2000 if t > 1.0 else 2, 6, lambda x: "what time is it")
check("headphone taps: a voice opens Claude, with its first word kept", _a1 == ["cue", "open", True], str(_a1))
_sv_t = (smc_taps.Question, b.cfg, b.audio.devices, b.inp, b.ask_paused, b.taps_q, b.ask_end_t, b.restart_pending); smc_taps.Question, b.inp, b.ask_paused, b.ask_end_t, b.restart_pending = FakeQ, object(), None, 0, False
def tapped2(wake, devs): FakeQ.made.clear(); b.cfg = {"wake": wake, "buttons": {"rec7": {"action": "ask_claude"}}}; b.audio.devices = dict.fromkeys(devs); b.taps_go("Spotify.exe"); return len(FakeQ.made)
_a1 = (tapped2({"taps": True}, ["Headphones (WH-1000XM4)"]), tapped2({}, ["Headphones (WH-1000XM4)"]), tapped2({"taps": True}, ["Speakers (USB)"]))
check("headphone taps: start a question only when switched on and headphones are connected", _a1 == (1, 0, 0), str(_a1))
smc_taps.Question, b.cfg, b.audio.devices, b.inp, b.ask_paused, b.taps_q, b.ask_end_t, b.restart_pending = _sv_t
smc_follow.FollowUp, b.current_output, b.follow = _sv_f, _sv_o, None
b.cfg = _sv
# ----- quick commands (smc_commands) -----
import smc_commands as QC, datetime as _dt
_sc, _wl = {"movie_mode": {}, "good_night": {}}, {"koi pond": "koi-pond", "aurora": "aurora"}
_yes = {"Pause.": "music", "Next one": "music", "Can you please skip this song?": "music", "Volume thirty five percent.": "volume", "Turn the music down": "volume", "Mute.": "mute", "Set screen 2 to 30": "brightness",
        "Switch to speakers": "output", "Set a ten minute timer": "timer", "Remind me at 6 p.m. to call mom": "timer", "Cancel the timer": "timers", "How much time is left?": "timers", "What time is it?": "tell",
        "Next wallpaper.": "wallpaper", "Put on the coy pond wallpaper": "wallpaper", "Turn on movie mode": "scene", "Good night.": "scene", "Play One More Time by Daft Punk": "song", "Never mind": "nothing"}
_no = ("What song should I play next?", "Play something chill", "Next week I have an exam, help me plan", "How long does it take to boil an egg?", "Set up a new repo", "Volume 300", "What time is it in Tokyo?",
       "Put on a wallpaper of mountains", "Skip the introduction and tell me the result", "Mute the alerts from my server", "Cancel my meeting tomorrow", "Pause the docker containers")
_bad = [t for t, k in _yes.items() if (QC.parse(t, _sc, _wl) or [None])[0] != k] + [t for t in _no if QC.parse(t, _sc, _wl)]
check("quick commands: what the mixer does itself, and what stays a question for Claude", not _bad, str(_bad))
check("quick commands: a song keeps its own words, numbers are numbers", (QC.parse("Play One More Time")[1], QC.parse("volume twenty five")[1]["to"]) == ("one more time", 25))
_n = _dt.datetime(2026, 12, 13, 14, 0); _cl = lambda t: _dt.datetime.fromtimestamp(QC.clock(t, _n)).strftime("%d %H:%M")
check("reminders: the next time it's that late", [_cl(t) for t in ("6", "6 pm", "7 am", "noon", "tomorrow at 7", "half past 3")] == ["13 18:00", "13 18:00", "14 07:00", "14 12:00", "14 07:00", "13 15:30"], str([_cl(t) for t in ("6", "6 pm", "7 am", "noon", "tomorrow at 7", "half past 3")]))
check("timers: lengths", [QC.duration(t) for t in ("an hour and a half", "1 hour and 20 minutes", "half an hour", "90 seconds")] == [5400, 4800, 1800, 90] and QC.spoken(5400) == "1 hour and 30 minutes")
class FB:                                     # the parts of the bridge the commands use
    def __init__(s): s.said, s.cfg, s.state_dirty, s.status_due, s.vol, s.muted, s.out = [], {"scenes": {"movie_mode": {"volume": 40, "brightness": [20, 30], "output": "Speakers (USB)", "say": "Enjoy."}}}, False, False, 0.5, True, "Headphones (WH)"
    def say_answer(s, t, notice=False): s.said.append(t)
    def end_preview(s): pass
    def sync_leds(s): pass
    def resolve_target(s, t): return [type("E", (), {"vol": None, "touched": False})()]
    def ent_get(s, e): return s.vol
    def ent_apply(s, e): s.vol = e.vol
    def ent_mute_get(s, e): return s.muted
    def ent_mute_set(s, e, m): s.muted = m
    def output_names(s, parts=None): return ["Headphones (WH)", "Speakers (USB)"]
    def current_output(s, ask=True): return s.out
    def set_output(s, n): s.out = n
class FBr:
    pct = {1: 100, 2: 88}; steps = []
    def step(s, d, m): s.steps.append((d, m))
_ref, QC.Quick.refresh = QC.Quick.refresh, lambda s: None; _cues = []; QC.smc_chirp.play = _cues.append
_fb = FB(); _q = QC.Quick(_fb, FBr(), None); _q.run(_q.parse("volume up by 20")); _a1 = (round(_fb.vol, 2), _fb.muted)
_q.run(_q.parse("movie mode")); _a2 = (_fb.vol, _fb.out, FBr.steps, _fb.said)
check("quick commands: volume up also unmutes; a scene sets output, volume and each screen", (_a1, _a2) == ((0.7, False), (0.4, "Speakers (USB)", [(-80, [1]), (-58, [2])], ["Enjoy."])), str((_a1, _a2)))
_fb.said.clear(); _cues.clear(); _q.run(_q.parse("remind me in 5 minutes to check my oven")); _t = _q.timers[0]; _t["at"] = time.time() - 1
_q.drive(True); _a1 = list(_cues); _q.drive(False); _q.drive(False); _a2 = list(_cues); _q.ring["t"] = 0; _q.drive(False); _a3 = _fb.said[-1]; _q.ring["t"] = 0; _q.drive(False); _q.ring["t"] = 0; _q.drive(False); _q.drive(False)
check("timers: wait while Claude talks, then chime and say it, twice at most", (_a1, _a2, _a3, _fb.said[1:], _q.ring, _q.timers) == ([], ["timer"], "Reminder: check your oven.", ["Reminder: check your oven."] * 2, None, []), str((_a1, _a2, _fb.said, _q.ring)))
_q2 = QC.Quick(_fb, FBr(), None, [{"id": 1, "at": time.time() + 60, "secs": 60, "what": "", "remind": False}]); _fb.said.clear(); _q2.run(_q2.parse("how much time is left")); check("timers survive a restart", "left" in _fb.said[0], str(_fb.said))
QC.Quick.refresh, QC.smc_chirp.play = _ref, _sv_play
class Sentence(Says):                         # a recognizer that hears a whole sentence when asked for one
    can = True
    def __init__(s, text): s.text = text
    def hear(s, x, expect=""): return True, 0.9, "Hey Claude." if not expect else "Hey Claude, " + s.text
def cmd_run(text, script, secs=3.4):
    got = []
    class Cmd:
        def hint(s): return "x"
        def __call__(s, t, over):
            c = QC.parse(t)
            if c and over: got.append(c); return "done"
            return "more" if c or QC.could(t) else "ask"
    _I = smc_wake.Wake.__init__
    def init(s, w, bz, ears=None, **k): _I(s, w, bz, ears=Sentence(text), command=Cmd(), **k)
    smc_wake.Wake.__init__ = init
    try: return got, wake_run(script, secs=secs)[0]
    finally: smc_wake.Wake.__init__ = _I
_talk = lambda t: 2000 if 0.4 < t < 1.0 else 1500 if 1.5 < t < 2.2 else 2
_a1 = cmd_run("pause.", _talk); check("hey Claude: a quick command is done without asking Claude", _a1 == ([("music", "pause")], []), str(_a1))
_a1 = cmd_run("what's the weather today?", _talk, 4.0); check("hey Claude: anything else goes to Claude and is sent after the pause", _a1 == ([], [["K66"], "send"]), str(_a1))
check("hey Claude: the command counts even when the wake words are spelled differently", [smc_wake.after(t) for t in ("Take one. Pause.", "Hey, Claude, next song.", "Hey Claude.")] == ["Pause", "next song", ""])
check("hey Claude: other wake words", [bool(smc_whisper.wake_re(("hey jarvis", "computer")).match(t)) for t in ("Hey, Jarvis.", "Computer, pause", "Hey Claude")] == [True, True, False] and smc_wake.near("Hey Jervis", ("hey jarvis",)) and not smc_wake.near("he had a good day", ("hey jarvis",)))
# ----- Spotify's web API (smc_spotify_api), against a stand-in -----
import json, smc_spotify_api as SP, urllib.error as _ue, io as _io
_dir = __import__("tempfile").mkdtemp(); _sf = os.path.join(_dir, "login.bin")
_art = [{"name": "Fontaines D.C."}]
def _tr(n, name): return {"uri": "spotify:track:" + str(n) * 22, "name": name, "type": "track", "artists": _art, "album": {"uri": "spotify:album:" + str(n) * 22, "name": "Romance"}}
_holiday, _boys = _tr(1, "Roman Holiday"), _tr(2, "Boys in the Better Land")
class Web:                                    # answers like accounts.spotify.com and api.spotify.com
    def __init__(s): s.calls, s.active, s.old, s.n = [], True, False, 0
    def __call__(s, r, timeout=0):
        u = urllib.parse.urlparse(r.full_url); q = dict(urllib.parse.parse_qsl(u.query)); d = (r.data or b"").decode()
        if u.path == "/api/token":
            f = dict(urllib.parse.parse_qsl(d)); s.calls.append(("token", f["grant_type"], f.get("refresh_token")))
            if f.get("refresh_token") == "dead": raise _ue.HTTPError(r.full_url, 400, "", {}, _io.BytesIO(b'{"error":"invalid_grant"}'))
            s.n += 1; return _io.BytesIO(json.dumps({"access_token": f"a{s.n}", "expires_in": 3600, "refresh_token": f"r{s.n}"}).encode())
        p, b = u.path[3:], json.loads(d) if d else None; s.calls.append((r.get_method(), p, q, b))
        if s.old: s.old = False; raise _ue.HTTPError(r.full_url, 401, "", {}, _io.BytesIO(b'{"error":{"status":401,"message":"expired"}}'))
        out = {"/me/player/devices": {"devices": [{"id": "pc", "name": "LAPTOP", "type": "Computer", "is_active": s.active}, {"id": "ph", "name": "Pixel", "type": "Smartphone", "is_active": False}]},
               "/me/playlists": {"items": [{"id": "g" * 22, "name": "Gym 2026", "uri": "spotify:playlist:" + "g" * 22, "type": "playlist"}, {"id": "c" * 22, "name": "Chill", "uri": "spotify:playlist:" + "c" * 22, "type": "playlist"}], "next": None} if r.get_method() == "GET" else {"id": "n" * 22, "name": (b or {}).get("name"), "uri": "spotify:playlist:new"},
               "/search": {"tracks": {"items": [_holiday]}, "artists": {"items": [{"name": "Fontaines D.C.", "uri": "spotify:artist:" + "f" * 22, "type": "artist"}]}, "best_match": {"items": [_holiday]}} if "better land" not in q.get("q", "").lower() else {"tracks": {"items": [_boys]}},
               "/me/player": {"is_playing": True, "item": _holiday, "device": {"name": "LAPTOP", "volume_percent": 50}}, "/playlists/" + "g" * 22 + "/items": {"items": [{"item": _holiday}], "next": None}}.get(p, {})
        return _io.BytesIO(json.dumps(out).encode())
import urllib.parse
_web, _uo = Web(), SP.urllib.request.urlopen; SP.urllib.request.urlopen = _web
def _err(f):
    try: f(); return None
    except SP.SpotifyError as e: return str(e)
_sp = SP.Spotify(_sf); _bad = _err(lambda: _sp.begin("nope")); _q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(_sp.begin("ab" * 16)).query)); _id = SP.Spotify(_sf).info()["client_id"]
_w = _err(lambda: _sp.finish({"state": "x", "code": "c"})); _w2 = _err(lambda: _sp.finish({"state": _q["state"], "code": "c"}))
_q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(_sp.begin("ab" * 16)).query)); _sp.finish({"state": _q["state"], "code": "c"}); _raw = open(_sf, "rb").read()
check("spotify: a login only counts when it was started here, and is kept encrypted", bool(_bad and _w and _w2) and _id == "ab" * 16 and _sp.connected and b"refresh" not in _raw and SP.Spotify(_sf).d["refresh"] == "r1", str((_bad, _w, _w2)))
_sp2 = SP.Spotify(_sf); _web.calls.clear(); _r = _sp2.play("roman holiday"); _c = _web.calls[-1]
check("spotify: a song starts inside its album on the device in use", _r["playing"] == "Roman Holiday by Fontaines D.C." and _c[:3] == ("PUT", "/me/player/play", {"device_id": "pc"}) and _c[3] == {"context_uri": _holiday["album"]["uri"], "offset": {"uri": _holiday["uri"]}}, str(_c))
check("spotify: a renewed login is kept", _web.calls[0] == ("token", "refresh_token", "r1") and SP.Spotify(_sf).d["refresh"] == "r2", str(_web.calls[0]))
check("spotify: an artist by name, and your own playlist", (_sp2.play("fontaines dc")["type"], _sp2.play("my gym playlist")["playing"]) == ("artist", "Gym 2026"))
_host, SP.socket.gethostname = SP.socket.gethostname, lambda: "LAPTOP"
_sp2.local = lambda: {"title": "Boys in the Better Land", "artist": "Fontaines D.C.", "album": "", "playing": True}; _web.calls.clear(); _sp2.like(); _l = _web.calls[-1]
check("spotify: 'this song' is what Windows says, not the server's stuck song", _l[1] == "/me/library" and _l[2] == {"uris": _boys["uri"]}, str(_l))
_sp2.local = lambda: {"title": "A File Of Mine", "artist": "Me", "album": "", "playing": True}; _web.calls.clear()
check("spotify: a song that can't be pinned down is never saved", bool(_err(_sp2.like)) and not any(c[1] == "/me/library" for c in _web.calls))
SP.socket.gethostname = lambda: "OTHER"; check("spotify: on another device the server knows the song", _sp2.current()[1]["name"] == "Roman Holiday"); _sp2.local, SP.socket.gethostname = None, _host
_web.old = True; _r = _sp2.do({"action": "now"}); check("spotify: an expired session is renewed on the way", _r["song"]["name"] == "Roman Holiday" and _web.calls[-2][:2] == ("token", "refresh_token"))
_web.calls.clear(); _r1 = _sp2.add("gym", ["this"]); _n1 = [c for c in _web.calls if c[0] == "POST"]; _r2 = _sp2.add("Gym", ["boys in the better land"]); _c = _web.calls[-1]
check("spotify: a song goes into a playlist once", (_r1["added"], len(_r1["already_there"]), _n1) == ([], 1, []) and _c == ("POST", "/playlists/" + "g" * 22 + "/items", {}, {"uris": [_boys["uri"]]}), str((_r1, _c)))
_r = _sp2.remove("gym", ["roman holiday", "something else"]); _c = _web.calls[-1]
check("spotify: only the song that was meant is removed", (_r["removed"], _r["not_found"], _c[0], _c[3]) == (["Roman Holiday by Fontaines D.C."], ["something else"], "DELETE", {"items": [{"uri": _holiday["uri"]}]}), str((_r, _c)))
_web.calls.clear(); _w = _err(lambda: _sp2.add("Road trip", ["this"])); _wr = [c for c in _web.calls if c[0] != "GET"]; _r = _sp2.add("Road trip", ["this"], create=True)
check("spotify: an unknown playlist is only made when asked", _w == "You have no playlist called Road trip." and not _wr and _r["created"] and len(_r["added"]) == 1, str((_w, _wr, _r)))
_sp2.move_to("phone"); check("spotify: music moves to the phone", _web.calls[-1][3] == {"device_ids": ["ph"], "play": True})
_sp2.d["refresh"] = "dead"; _sp2.access = (None, 0); _w = _err(_sp2.like); check("spotify: an ended login says so and asks to connect again", "Click Connect" in (_w or "") and not _sp2.connected and _sp2.d["client_id"] == "ab" * 16, str(_w))
SP.urllib.request.urlopen = _uo
_spy = {"Add this song to my gym playlist.": ("add", "gym"), "add bohemian rhapsody to my road trip playlist": ("add", "road trip"), "Remove this song from the gym playlist": ("remove", "gym"), "Queue One More Time": ("queue", None), "Cube Bohemian Rhapsody.": ("queue", None), "Play Roman Holiday next": ("queue", None),
        "What song is this?": ("now", None), "Like this song": ("like", None), "Shuffle my gym playlist": ("play", None), "Play it on my phone": ("move", None)}
_bad = [t for t, w in _spy.items() if not (g := QC.parse(t, {}, {}, True)) or g[0] != "spotify" or (g[1]["action"], g[1].get("playlist")) != w] + [t for t in _spy if not QC.could(t)]
_bad += [t for t in ("Add a feature to the mixer", "What song should I play next?", "Add this to my notes", "Who is the prime minister of Canada?", "Move the window to the left", "Save this file", "Like I said, fix the bug") if QC.parse(t, {}, {}, True)]
check("spotify by voice: what counts as a command, and what stays a question", not _bad and QC.parse("queue one more time", {}, {}, True)[1]["songs"] == ["one more time"] and not QC.parse("add this song to my gym playlist"), str(_bad))
_mx = object.__new__(smc_mics.AllMics); _mx.time = {"a": 5, "b": 5, "c": 5, "d": 0}
_mx.level = {"a": [[1] * 50 + [2000] * 50, 14000, 0], "b": [[1] * 50 + [9000] * 50, 32767, 400], "c": [[1] * 50 + [90] * 50, 500, 0], "d": [[1], 1, 0]}
check("the log says whether a microphone's sensitivity fits", [x.split(": ")[1] for x in _mx.loudness().split("; ")] == ["fine", "too loud, distorts", "very quiet"], _mx.loudness())

# ---- the Launcher's virtual mixer (POST /api/sim) runs the same handlers as the hardware ----
_calls = []; _sv = (b.on_fader, b.on_knob, b.on_button, b.out)
b.on_fader = lambda i, p: _calls.append(("f", i, round((p + 8192) / (8064 + 8192), 3)))
b.on_knob = lambda i, v: _calls.append(("k", i, v if v < 64 else -(v - 64)))
b.on_button = lambda n, d: _calls.append(("b", n, d))
b.api_sim("fader", 3, 0.5); b.api_sim("fader", 1, 1.4); b.api_sim("knob", 2, -3); b.api_sim("knob", 2, 5); b.api_sim("knob", 2, 0)
b.api_sim("button", name="select7", down=True); b.api_sim("button", name="select7", down=False); b.api_sim("button", name="knob4_push", down=True)
def _raises(f):
    try: f(); return False
    except ValueError: return True
_bad = [n for n in ("fader1_touch", "nope") if not _raises(lambda: b.api_sim("button", name=n, down=True))]
b.on_fader, b.on_knob, b.on_button = _sv[:3]
check("virtual mixer: faders, knobs and buttons reach the same handlers", _calls == [("f", 3, 0.5), ("f", 1, 1.0), ("k", 2, -3), ("k", 2, 5), ("b", 30, True), ("b", 30, False), ("b", 35, True)] and not _bad, str((_calls, _bad)))
b.out = None; b.leds = {}; b.led(5, True); _l = dict(b.leds); b.led(5, False); b.out = _sv[3]
check("virtual mixer: lights are tracked without a mixer connected", _l == {5: True} and b.leds == {5: False}, str(_l))

print(f"\n{'ALL PASSED' if not fails else str(len(fails)) + ' FAILED: ' + '; '.join(fails)}")
sys.stdout.flush()
os._exit(1 if fails else 0)          # background threads (media sessions, brightness) would keep it alive
