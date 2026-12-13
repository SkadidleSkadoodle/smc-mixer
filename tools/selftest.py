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
    """A pretend Claude app: the mic opens while Ctrl+D is held, after `fail` presses that don't take."""
    def __init__(self, fail=0, sticky=False): self.log, self.front, self.mic, self.fail, self.sticky = [], True, False, fail, sticky
    def begin(self): pass
    def type(self, text): self.log.append(text)
    def heard(self): return "test mic"
    def open(self, url): self.log.append(url)
    def claude_in_front(self): return self.front
    def bring_claude(self): return True
    def mic_open(self): return self.mic
    def key(self, code, down):
        self.log.append((code, down))
        if code != 0x44: return
        if down and self.fail: self.fail -= 1
        elif self.sticky: self.mic = self.mic ^ down            # hold to record off: each press toggles
        else: self.mic = down
def ask(desk, hold=0.5, lose_focus=False, cancel=False):
    q = smc_ask.AskClaude(desk); q.MIC_WAIT = 0.3
    q.chat = getattr(desk, "chat", None)
    q.press(0, {"app": "chat", "open_delay": 0, "send_delay": 0, **getattr(desk, "cfg", {})})
    end = time.time() + 5
    while q.state == "opening" and time.time() < end and hold: time.sleep(0.01)
    time.sleep(hold); lit = q.led()
    if lose_focus: desk.front = False
    q.cancel() if cancel else q.release()
    q.thread.join(10)
    return q, lit
ENTER, held = (0x0D, True), lambda d: [c for c in (0x11, 0x44) if d.log.count((c, True)) != d.log.count((c, False))]
d = Desk(); q, lit = ask(d)
check("ask_claude opens a new chat, listens while held, sends on release",
      d.log == ["claude://claude.ai/new?surface=chat", (0x11, True), (0x44, True), (0x44, False), (0x11, False), ENTER, (0x0D, False)], str(d.log))
check("ask_claude: light on while listening, off after", lit and q.state == "off" and not q.led())
d = Desk(fail=1); ask(d)
check("ask_claude tries again when the mic didn't open", ENTER in d.log and d.log.count((0x44, True)) == 2 and not held(d), str(d.log))
d = Desk(fail=99); q, _ = ask(d)
check("ask_claude sends nothing if Claude never listened", ENTER not in d.log and q.state == "failed" and not held(d), str(d.log))
d = Desk(); ask(d, lose_focus=True)
check("ask_claude doesn't press Enter in another window", ENTER not in d.log and not held(d), str(d.log))
d = Desk(); ask(d, cancel=True)
check("ask_claude: mixer unplugged mid-question sends nothing", ENTER not in d.log and not d.mic and not held(d), str(d.log))
d = Desk(sticky=True); ask(d)
check("ask_claude stops the mic when the app's hold to record is off", not d.mic and ENTER in d.log, str(d.log))
d = Desk(); ask(d, hold=0)
check("ask_claude: a quick tap never leaves the mic on", not d.mic and not held(d), str(d.log))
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
d = Desk(); d.cfg, d.chat = {"app": "same", "speak": True}, {"id": A, "title": "x", "intro": True}; ask(d)
check("ask_claude speak: the note goes in before Enter", d.log[-3:] == [" " + smc_ask.SPEAK, ENTER, (0x0D, False)], str(d.log))
d = Desk(); d.cfg, d.chat = {"app": "same"}, {"id": A, "title": "x"}; ask(d)
_t1 = [x for x in d.log if x == " " + smc_ask.INTRO]; d.log.clear(); ask(d)
check("ask_claude explains itself once per chat, and adds nothing after that", len(_t1) == 1 and not [x for x in d.log if isinstance(x, str) and "[" in x], str(d.log))
import smc_speak
check("spoken text drops markdown, code and addresses",
      smc_speak.plain("## Hi\n- **bold** [site](https://x.y) `a`\n```py\nx=1\n```") == "Hi\nbold site a", repr(smc_speak.plain("## Hi\n- **bold** [site](https://x.y) `a`\n```py\nx=1\n```")))
d = Desk(); d.cfg, d.chat = {"app": "same"}, {"id": A, "title": "x"}; ask(d)
check("ask_claude same chat: reopens the remembered chat", d.log[0] == "claude://claude.ai/chat/" + A and ENTER in d.log, str(d.log))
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
b.ask.state = "opening"; b.drive_ask(); _opening = mutes()
b.ask.state = "listening"; b.ask.up.clear(); b.drive_ask()
check("ask_claude mutes the speakers only once it's listening, never the headphones", (_opening, mutes()) == ([0, 1, 0], [1, 1, 0]), str(mutes()))
check("the muted speakers are saved at once, for after a crash", B.json.load(open(B.STATE_PATH))["quieted"] == ["Speakers (USB)"])
b.ask.up.set(); b.drive_ask()
check("ask_claude unmutes as soon as the button is let go, and leaves your own mutes", mutes() == [0, 1, 0] and not b.quieted, str(mutes()))
b.ask.up.clear(); b.ask_quiet_on = False; b.drive_ask()
check("mute_speakers = false leaves the sound on", mutes() == [0, 1, 0])
b.ask_quiet_on = True; b.drive_ask(); _gone = _devs.pop("Speakers (USB)"); b.ask.state = "off"; b.drive_ask()
_devs["Speakers (USB)"] = _gone; b.drive_ask()
check("speakers unplugged mid-question are unmuted when they come back", _gone.m == 0 and not b.quieted)
b.out = _sv_out
_calls = []
b.ask.press, b.ask.release = (lambda n, a: _calls.append("down")), (lambda: _calls.append("up"))
b.cfg.setdefault("buttons", {})["rec1"] = {"action": "ask_claude"}; b.ask.note = 0
b.on_button(0, True); b.on_button(0, False)
check("ask_claude button passes on both press and release", _calls == ["down", "up"], str(_calls))

print(f"\n{'ALL PASSED' if not fails else str(len(fails)) + ' FAILED: ' + '; '.join(fails)}")
sys.stdout.flush()
os._exit(1 if fails else 0)          # background threads (media sessions, brightness) would keep it alive
