"""What the Launcher's Voice tab shows and changes besides the config: installed voices and recognizer models, timers,
trying out a command, and what listening costs this computer."""
import logging, os, re, subprocess, sys, threading, time
import psutil
import smc_commands, smc_whisper

log = logging.getLogger()
SIZES = {"tiny.en": 75, "base.en": 145, "small.en": 484}      # MB to download
voices_found = None

def voices():
    """Names of the offline voices Windows has, the good ones first."""
    global voices_found
    if voices_found is None:
        import comtypes, comtypes.client, smc_speak
        try: comtypes.CoInitializeEx(0)
        except OSError: pass
        v = comtypes.client.CreateObject("SAPI.SpVoice"); cat = comtypes.client.CreateObject("SAPI.SpObjectTokenCategory"); names = []
        try: cat.SetId(smc_speak.ONECORE, False); names = [t.GetDescription() for t in cat.EnumerateTokens()]
        except Exception as e: log.debug("voices: %s", e)
        names += [t.GetDescription() for t in v.GetVoices()]
        voices_found = [{"name": re.sub(r"^Microsoft (.+?) - .*$", r"\1", n), "language": re.sub(r"^.* - ", "", n)} for n in dict.fromkeys(names)]
    return voices_found

class Voice:
    def __init__(self, b):
        self.b, self.procs, self.getting, self.error, self.walls = b, {}, None, None, ([], 0.0)

    def cost(self):
        """Processor (% of one core, since the last time it was asked) and real memory of the bridge and the recognizer."""
        ids = {"bridge": os.getpid()}
        ears = getattr(self.b.wake, "ears", None)
        if getattr(ears, "p", None): ids["recognizer"] = ears.p.pid
        out = {"cores": psutil.cpu_count()}
        for k, pid in ids.items():
            try:
                p = self.procs.get(k)
                if not p or p.pid != pid: p = self.procs[k] = psutil.Process(pid); p.cpu_percent()
                out[k] = {"cpu": round(p.cpu_percent(), 1), "mb": round(p.memory_info().rss / 1048576)}
            except psutil.Error: pass
        return out

    def wallpapers(self):
        """Snapmural's animated scenes and pictures, for the scene editor. Asked at most once a minute."""
        if time.time() - self.walls[1] > 60:
            try: pics = [i["name"] for i in smc_commands.snapmural("/api/wallpapers", timeout=3).get("images") or []]
            except Exception: pics = []
            self.walls = (pics, time.time()); self.b.quick.refresh()
        return {"live": sorted(self.b.quick.walls), "pictures": self.walls[0]}

    def info(self):
        """Runs on the web server's thread: reads only."""
        q, ears = self.b.quick, getattr(self.b.wake, "ears", None)
        return {"voices": voices(), "cost": self.cost(), "wallpapers": self.wallpapers(), "last": q.last, "timers": self.timers(),
                "models": [{"name": m, "installed": smc_whisper.installed(m), "mb": SIZES[m]} for m in smc_whisper.MODELS],
                "getting": self.getting, "error": self.error, "recognizer": getattr(ears, "name", None), "commands_work": bool(getattr(ears, "can", False)),
                "outputs": self.b.output_names(), "spotify": q.spotify.info() if q.spotify else None}

    def timers(self): return [{**t, "left": round(t["at"] - time.time())} for t in self.b.quick.timers]

    def get_model(self, name):
        """Downloads a recognizer from Hugging Face; only ever started from the Launcher's button."""
        if name not in smc_whisper.MODELS: raise ValueError("no such model")
        if self.getting: raise ValueError(f"{self.getting} is still downloading")
        self.getting, self.error = name, None
        def go():
            try:
                r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "smc_whisper.py"), "--get", "--model", name], capture_output=True, text=True, timeout=1800, creationflags=0x08000000)
                if r.returncode: self.error = (r.stderr.strip().splitlines() or ["it failed"])[-1][:200]
            except Exception as e: self.error = str(e)
            log.info("voice model %s: %s", name, self.error or "downloaded"); self.getting = None
        threading.Thread(target=go, daemon=True).start()
        return {"getting": name}

    def attempt(self, text, run):
        """The Voice tab's test box: what would this do?"""
        text = smc_whisper.wake_re(self.b.wake_words()).sub("", str(text)).strip()
        cmd = self.b.quick.parse(text)
        if not cmd: return {"command": None}
        return {"command": self.b.quick.run(cmd) if run else cmd[0], "details": cmd[1]}
