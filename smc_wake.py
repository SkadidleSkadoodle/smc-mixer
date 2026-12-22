""""Hey Claude": starts a question without a button, like a home assistant.

Every microphone is listened to separately. Headphones' only while headphones() says so: an open one puts Bluetooth
headphones in call mode, which ruins what they play. The start of everything said after a short silence goes to an offline speech recognizer on this computer;
nothing is stored or sent anywhere until it hears "hey Claude". Then the open microphones, with the last seconds of
sound, go to smc_mics.AllMics like a hands-free reply, and a pause ends the question.

    py -3.12 smc_wake.py        (prints what it makes of everything you say; the bridge can keep running)
"""
import base64, difflib, logging, os, re, subprocess, sys, threading, time
from collections import deque
import numpy as np
import smc_ask, smc_mics, smc_whisper

log = logging.getLogger()
NEAR = re.compile(r"^\W*((hey|hi|a|the|okay|hate)\W+)?(claud\w*|cloud|clyde|clark|clock)\W*$", re.I)      # the whole text, nothing else
WORDS = ("hey claude", "hi claude")
def near(text, words=WORDS):
    """Sounds like the wake words and holds nothing else: only these may go in the log."""
    if tuple(words) == WORDS: return bool(NEAR.match(text))
    flat = lambda s: re.sub(r"[^a-z]", "", s.lower())
    return any(len(text.split()) <= len(w.split()) and difflib.SequenceMatcher(None, flat(text), flat(w)).ratio() >= 0.6 for w in words)
rms = lambda x: float(np.sqrt(np.mean(x.astype(np.float32) ** 2))) if len(x) else 0.0

def after(text, words=WORDS):
    """What was said after the wake words. They are known to be there, so when the recognizer writes them differently
    this time ("Take one. Pause."), as many words are skipped."""
    rest, n = smc_whisper.wake_re(words).subn("", text)
    if not n: rest = " ".join(text.split()[len(words[0].split()):])
    return rest.strip(" .,!?")

class Ears:
    """The recognizer, in its own process so it can't take the bridge down: a small Whisper model (smc_whisper.py), or
    Windows' own (smc_wake.ps1) without it. Whisper also understands soft speech and takes about 0.3 s per try."""
    def __init__(self, words=WORDS, model="tiny.en"):
        self.lock = threading.Lock()                          # replies use it too (smc_follow.py)
        self.can, self.p = True, None                         # can: understands whole sentences too
        here = os.path.dirname(os.path.abspath(__file__))
        for self.name, cmd, self.least in (("Whisper", [sys.executable, os.path.join(here, "smc_whisper.py"), "--model", model, "--words", "|".join(words)], 0.0),
                ("Windows' recognizer", ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(here, "smc_wake.ps1")], 0.6)):
            self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", creationflags=0x08000000)
            if self.p.stdout.readline().strip() == "ready": log.info("hey Claude: using %s", self.name + (f" {model}" if self.name == "Whisper" else "")); return
            self.close(); log.info("hey Claude: %s didn't start", self.name); self.can = False
            if tuple(words) != WORDS: break                   # Windows' one only knows "hey Claude"
        raise RuntimeError("no speech recognizer started")
    def hear(self, x, expect=""):
        """(it's "hey Claude", confidence, words). Soft speech is brought to a normal level first."""
        x = x.astype(np.float32) * (9000 / max(1.0, float(np.abs(x).max())))
        x = np.concatenate([np.zeros(4800), x, np.zeros(8000)])
        x += np.random.default_rng(0).normal(0, 5, len(x))    # Windows' one expects some hiss: dead silence confuses it
        with self.lock:
            self.p.stdin.write(base64.b64encode(x.astype(np.int16).tobytes()).decode() + ("|" + expect.replace("\n", " ") if expect else "") + "\n"); self.p.stdin.flush()
            kind, conf, text = (self.p.stdout.readline().strip() or "none|0|").split("|", 2)
        if self.p.poll() is not None: raise RuntimeError("the speech recognizer stopped")
        return kind == "wake" and float(conf) >= self.least, float(conf), text
    def close(self):
        try: self.p.stdin.close(); self.p.wait(2)
        except Exception: self.p.kill()

class Bursts:
    """Cuts one microphone's sound into what's said after a silence: the first 1.5 s of it, or less if it ends sooner."""
    MIN, OVER, PRE, END, LEAST, MOST = 40.0, 4.0, 15, 15, 12, 90         # rms; times the room; chunks of 20 ms
    def __init__(self): self.hist, self.pre, self.on, self.cur, self.still, self.full = [], deque(maxlen=self.PRE), deque(maxlen=5), None, 0, False
    def room(self): return max(1.0, sorted(self.hist)[len(self.hist) // 10]) if self.hist else 1.0
    def feed(self, x):
        v = rms(x); h = self.hist; h.append(v); del h[:-200]
        loud = v > max(self.MIN, self.OVER * self.room())
        self.pre.append(x); self.on.append(loud); self.still = 0 if loud else self.still + 1
        if self.full:                                         # already judged: wait for the next silence
            if self.still >= self.END: self.full = False; self.on.clear()
        elif self.cur is None:
            if sum(self.on) >= 3: self.cur, self.n = list(self.pre), sum(self.on)
        else:
            self.cur.append(x); self.n += loud
            if self.still >= self.END or len(self.cur) >= self.MOST:
                got, self.cur, self.full = self.cur, None, self.still < self.END
                if not self.full: self.on.clear()
                if self.n >= self.LEAST: return np.concatenate(got)
        return None

def usable(name, headphones=False): return not smc_mics.VIRTUAL.search(name) and (headphones or not smc_ask.HEADPHONES.search(name))

class Wake:
    """Listens until stop(). on_word(scores {mic: confidence}, words): heard it; returns None to ignore it, or takes over:
    a function given(microphones for AllMics) -> (active(), listening(), finish(quiet), drop())."""
    RESCAN, DEAD = 10.0, 5.0                                  # s between looks for new microphones; s without sound data = reopen
    SILENCE, FIRST, LONGEST = 4.0, 7.0, 120.0                 # s: pause that sends it; nothing said after "hey Claude"; cap
    PAUSE, EARLY, MAYBE = 0.7, 1.0, 8.0                       # quick commands: s of silence that ends one; s of talking after which it's checked whether it can be one; cap
    def __init__(self, on_word, busy=lambda: False, threshold=0.0, ears=None, on_other=None, command=None, words=WORDS, model="tiny.en", headphones=lambda: False):
        """headphones(): whether to listen through their microphone right now.
        command(text, over): what was said after the wake words. Returns "done" (it was a command), "more" (could still
        become one) or "ask" (a question for Claude). None = everything is a question. It has .hint() for the recognizer."""
        self.command, self.words, self.model, self.strip = command, tuple(words), model, smc_whisper.wake_re(words)
        self.on_word, self.busy, self.threshold, self.ears, self.on_other = on_word, busy, threshold, ears, on_other
        self.headphones, self.hp = headphones, False          # hp: a headphones' microphone is open here
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="wake-word"); self.thread.start()
    def stop(self): self._stop.set()
    def _open(self, devs):
        mics = {}
        for n, i in devs.items():
            try: mics[n] = smc_mics.Stream(i, False, 150)     # 3 s of buffers: judging takes a moment
            except OSError as e: log.info("hey Claude: can't listen through %s (%s)", n, e)
        self.hp = any(smc_ask.HEADPHONES.search(n) for n in mics)
        log.info("hey Claude: listening through %s", ", ".join(mics) or "nothing, no microphone could be opened")
        return mics
    def _close(self, mics):
        self.hp = False
        for s in mics.values():
            try: s.close()
            except Exception as e: log.debug("hey Claude, closing a microphone: %s", e)
    def _run(self):
        mics, known, look, hp = {}, None, 0.0, False
        try:
            self.ears = self.ears or Ears(self.words, self.model)
            while not self._stop.wait(0.02):
                now = time.monotonic()
                if bool(self.headphones()) != hp: hp, look = not hp, 0.0
                if now >= look:                               # asking a question only renumbers them: open ones keep working
                    look, every = now + self.RESCAN, {n: i for n, i in smc_mics.wave_devices().items() if usable(n, hp)}
                    if set(every) != known or any(now - t > self.DEAD for t in last.values()):
                        self._close(mics); mics, known = {}, set(every)
                        mics = self._open(every)
                        cut, tracks, last = {n: Bursts() for n in mics}, {n: smc_mics.Track() for n in mics}, dict.fromkeys(mics, now)
                        for t in tracks.values(): t.KEEP = smc_mics.RATE * 4
                for n, s in mics.items():
                    got = None
                    for x in s.read():
                        last[n] = now; tracks[n].add(x)
                        b = cut[n].feed(x)
                        if b is not None: got = b, tracks[n].end
                    if got is None or self.busy(): continue   # during a question nothing needs judging
                    yes, conf, text = self.ears.hear(got[0])
                    if not yes or conf < self.threshold:
                        if self.on_other: self.on_other(n, conf, text)
                        continue
                    take = self.on_word({n: conf}, text)
                    if not take: continue
                    loud = float(np.percentile([rms(c) for c in np.array_split(got[0], max(1, len(got[0]) // smc_mics.CHUNK))], 90))
                    tracks[n].mark = got[1] - len(got[0])
                    for m, t in tracks.items(): t.KEEP = smc_mics.RATE * 15; t.mark = max(t.start, t.end - (tracks[n].end - tracks[n].mark))
                    over = max(60.0, 4 * cut[n].room(), 0.05 * loud)
                    spoke = 0.0
                    if self.command and getattr(self.ears, "can", False):
                        what, spoke = self._command(n, mics, tracks, cut, over, text)
                        if what != "ask":
                            for c in cut.values(): c.cur, c.full = None, False; c.on.clear()
                            for t in tracks.values(): t.KEEP = smc_mics.RATE * 4
                            last = dict.fromkeys(mics, time.monotonic()); break
                    given = (mics, tracks, n, self._ear(n, over), {m: c.hist for m, c in cut.items()})
                    mics, known, look, self.hp = {}, None, 0.0, False      # they belong to the question now
                    self.voice_t = spoke                      # it may all have been said already
                    self._question(take, given)
                    break
        except Exception as e: log.warning("hey Claude: stopped (%s)", e, exc_info=True)
        finally:
            self._close(mics)
            if self.ears: self.ears.close()

    def _command(self, n, mics, tracks, cut, over, text):
        """Listens on after the wake words until it's clear whether this is a quick command. ("done", "drop" or "ask",
        when the voice was last heard). The sound is kept, so Claude hears a question from its first word."""
        t0 = time.monotonic(); voice, talked, checked, hits = t0, 0.0, False, deque(maxlen=10)
        rest = self.strip.sub("", text).strip(" .,!?"); said, judged = bool(rest), 0.0
        if len(rest.split()) >= 3 and self.command(rest, False) == "ask": return "ask", voice
        if not cut[n].full: voice -= 0.4                      # the end of it was silence already
        while not self._stop.wait(0.02):
            if self.busy(): return "drop", voice              # a button was pressed meanwhile
            for m, s in mics.items():
                for x in s.read():
                    v = rms(x); tracks[m].add(x); h = cut[m].hist; h.append(v); del h[:-200]
                    if m != n: continue
                    hits.append(v > over)
                    if sum(hits) >= 3:
                        if not said and time.monotonic() - t0 > 1.5:      # he thought about it first: skip the silence
                            for t in tracks.values(): t.mark = max(t.mark, t.end - int(smc_mics.RATE * 0.6))
                        said, voice = True, time.monotonic(); talked += v > over and len(x) / smc_mics.RATE
            now = time.monotonic()
            if not said:
                if now - t0 > self.FIRST: self.command("", True); return "drop", voice
                continue
            over_now = now - voice >= self.PAUSE
            if not (over_now and judged < voice or talked >= self.EARLY and not checked or now - t0 > self.MAYBE):
                if over_now and now - voice > 2.0: return "ask", voice      # it stopped halfway: let Claude make sense of it
                continue
            judged, checked = now, checked or talked >= self.EARLY
            t = tracks[n]; heard = self.ears.hear(t.buf[max(0, t.mark - t.start):], self.command.hint())[2]
            rest = after(heard, self.words)
            if over_now and not rest: said, checked, talked, t0 = False, False, 0.0, now; continue      # only the wake words so far
            got = self.command(rest, over_now)
            if got != "more": return got, voice
            if now - t0 > self.MAYBE: return "ask", voice
        return "drop", voice

    def _ear(self, mic, over):
        """Notes when the voice was last heard, in the microphone that heard "hey Claude"."""
        hits = deque(maxlen=15)
        def ear(n, v):
            if n != mic: return
            hits.append(v > over)
            if sum(hits) >= 5: self.voice_t = time.monotonic()
        return ear

    def _question(self, take, given):
        """Let the question run until a pause, then wait until everything is back to normal."""
        t0 = time.monotonic()
        active, listening, finish, drop = take(given)
        while active():                                       # also when switched off meanwhile: the question still has to end
            time.sleep(0.02); now, said = time.monotonic(), self.voice_t
            if now - t0 > self.LONGEST: finish(0)
            elif not listening(): continue                    # Claude is still opening: the sound is kept
            elif said and now - said > self.SILENCE: finish(self.SILENCE)
            elif not said and now - t0 > self.FIRST: drop()
        while self.busy() and not self._stop.wait(0.1): pass

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    w = Wake(lambda s, t: print("HEY CLAUDE", s, t), on_other=lambda n, c, t: print(f"   no: {t or '(other words)'} {c:.2f}  {n}"))
    print("Say \"hey Claude\". Ctrl+C stops.")
    try:
        while w.thread.is_alive(): w.thread.join(0.5)
    except KeyboardInterrupt: w.stop(); w.thread.join(3)
