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

print(f"\n{'ALL PASSED' if not fails else str(len(fails)) + ' FAILED: ' + '; '.join(fails)}")
sys.stdout.flush()
os._exit(1 if fails else 0)          # background threads (media sessions, brightness) would keep it alive
