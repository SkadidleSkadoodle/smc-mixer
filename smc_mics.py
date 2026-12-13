"""Listens through every microphone at once for the ask-Claude buttons and passes on the one that hears you best.

The Claude app records from a single microphone. With VB-CABLE installed (a virtual speaker whose sound comes out of a
virtual microphone) that one is "CABLE Output", and this module plays the best real microphone into "CABLE Input".
The microphones are never mixed together: a Bluetooth one runs late, so every word would be heard twice.
Nothing is stored; sound only exists here for the last couple of seconds.
"""
import ctypes, logging, re, threading, time
from collections import deque
from ctypes import wintypes as w
import numpy as np

log = logging.getLogger()
RATE, CHUNK = 16000, 320                                      # 20 ms, 16-bit mono: what speech recognition works with
CABLE_IN, CABLE_OUT = re.compile(r"^CABLE Input\b", re.I), re.compile(r"^CABLE Output\b", re.I)
VIRTUAL = re.compile(r"^CABLE\b|VB-Audio|stereo mix|virtual", re.I)

class Picker:
    """Which microphone hears the voice best. Microphones differ in loudness, so each is judged by how far it rises
    above its own background noise. prefer = the one worn on the head when the sound is on those headphones."""
    FLOOR, SPEECH, BONUS, MARGIN, WAIT = 30.0, 10.0, 10.0, 6.0, 12      # rms, dB, dB, dB, chunks (0.24 s)
    def __init__(self, names, prefer=None, hold=False):
        """hold: sound is playing on speakers, which the other microphones hear too. The preferred one then keeps its
        score for a few seconds of silence, so a show doesn't get in while you stop to think."""
        self.names, self.hold = list(names), hold
        self.prefer = prefer if prefer in self.names else None
        self.best = self.prefer or (self.names[0] if self.names else None)
        self.hist = {n: [] for n in self.names}
        self.snr = {n: 0.0 for n in self.names}
        self.lead, self.lead_n = None, 0
    def feed(self, levels):
        """levels: {name: rms of its latest 20 ms}. Returns the microphone to pass on."""
        for n, v in levels.items():
            h = self.hist[n]; h.append(v); del h[:-200]       # 4 s
            floor = max(self.FLOOR, sorted(h)[len(h) // 10])
            now = 20 * np.log10(max(v, 1.0) / floor)
            fall = 0.005 if self.hold and n == self.prefer else 0.05
            self.snr[n] += (now - self.snr[n]) * (0.3 if now > self.snr[n] else fall)     # up fast, down slowly: words have gaps
        score = {n: s + (self.BONUS if n == self.prefer else 0) for n, s in self.snr.items() if s >= self.SPEECH}
        top = max(score, key=score.get) if score else None
        if top is None or top == self.best or score[top] < score.get(self.best, 0.0) + self.MARGIN: self.lead, self.lead_n = None, 0
        else:
            self.lead_n = self.lead_n + 1 if top == self.lead else 1
            self.lead = top
            if self.lead_n >= self.WAIT: self.best, self.lead, self.lead_n = top, None, 0
        return self.best

class Track:
    """The last two seconds of one microphone, read DELAY behind so a switch still catches the start of the word."""
    DELAY, KEEP, mark = int(RATE * 0.3), RATE * 2, 0
    def __init__(self): self.buf, self.start, self.pos, self.alive = np.zeros(0, np.int16), 0, 0, False
    @property
    def end(self): return self.start + len(self.buf)
    def add(self, x):
        self.alive = self.alive or bool(x.any())
        self.buf = np.concatenate([self.buf, x])
        cut = len(self.buf) - self.KEEP
        if cut > 0: self.buf = self.buf[cut:]; self.start += cut
    def seek(self): self.pos = self.end - self.DELAY
    def take(self, n):
        if abs(self.end - self.DELAY - self.pos) > RATE * 0.2: self.seek()       # this clock and the output's drift apart
        a, self.pos = self.pos, self.pos + n
        out = np.zeros(n, np.int16)
        lo, hi = max(a, self.start), min(a + n, self.end)
        if hi > lo: out[lo - a:hi - a] = self.buf[lo - self.start:hi - self.start]
        return out

# ----- Windows' wave API: opens any number of microphones and converts their formats by itself -----
class FMT(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("tag", w.WORD), ("ch", w.WORD), ("rate", w.DWORD), ("bps", w.DWORD), ("align", w.WORD), ("bits", w.WORD), ("extra", w.WORD)]
class HDR(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("len", w.DWORD), ("rec", w.DWORD), ("user", ctypes.c_size_t), ("flags", w.DWORD),
                ("loops", w.DWORD), ("next", ctypes.c_void_p), ("res", ctypes.c_size_t)]
class CAPS(ctypes.Structure):
    _fields_ = [("mid", w.WORD), ("pid", w.WORD), ("ver", w.DWORD), ("name", w.WCHAR * 32), ("formats", w.DWORD), ("ch", w.WORD), ("res", w.WORD), ("support", w.DWORD)]
DONE = 1

def _mm():
    mm = ctypes.WinDLL("winmm")
    for d in ("In", "Out"):
        getattr(mm, f"wave{d}Open").argtypes = [ctypes.POINTER(w.HANDLE), w.UINT, ctypes.POINTER(FMT), ctypes.c_size_t, ctypes.c_size_t, w.DWORD]
        getattr(mm, f"wave{d}GetDevCapsW").argtypes = [ctypes.c_size_t, ctypes.c_void_p, w.UINT]
        for f in ("PrepareHeader", "UnprepareHeader"): getattr(mm, f"wave{d}{f}").argtypes = [w.HANDLE, ctypes.POINTER(HDR), w.UINT]
        for f in ("Reset", "Close"): getattr(mm, f"wave{d}{f}").argtypes = [w.HANDLE]
    mm.waveInAddBuffer.argtypes = mm.waveOutWrite.argtypes = [w.HANDLE, ctypes.POINTER(HDR), w.UINT]
    mm.waveInStart.argtypes = [w.HANDLE]
    return mm

def wave_devices(out=False):
    """{name (Windows cuts it at 31 characters): number}"""
    mm, d, res = _mm(), "Out" if out else "In", {}
    for i in range(getattr(mm, f"wave{d}GetNumDevs")()):
        c = CAPS()
        if not getattr(mm, f"wave{d}GetDevCapsW")(i, ctypes.byref(c), ctypes.sizeof(c)): res.setdefault(c.name, i)
    return res

class Stream:
    """One open microphone or output with its ring of buffers."""
    def __init__(self, dev, out, count):
        self.mm, self.d, self.h = _mm(), "Out" if out else "In", w.HANDLE()
        f = FMT(1, 1, RATE, RATE * 2, 2, 16, 0)
        r = getattr(self.mm, f"wave{self.d}Open")(ctypes.byref(self.h), dev, ctypes.byref(f), 0, 0, 0)
        if r: raise OSError(f"wave{self.d}Open error {r}")
        self.mem = [ctypes.create_string_buffer(CHUNK * 2) for _ in range(count)]
        self.hdr = [HDR(ctypes.cast(m, ctypes.c_void_p), CHUNK * 2) for m in self.mem]
        for h in self.hdr: getattr(self.mm, f"wave{self.d}PrepareHeader")(self.h, ctypes.byref(h), ctypes.sizeof(HDR))
        self.i = 0
        if out:
            for h in self.hdr: h.flags |= DONE                # free to be filled
        else:
            for h in self.hdr: self.mm.waveInAddBuffer(self.h, ctypes.byref(h), ctypes.sizeof(HDR))
            self.mm.waveInStart(self.h)
    def read(self):
        """Every finished chunk, oldest first."""
        got = []
        while self.hdr[self.i].flags & DONE and len(got) < len(self.hdr):
            h = self.hdr[self.i]
            got.append(np.frombuffer(self.mem[self.i].raw[:h.rec], np.int16))
            h.flags &= ~DONE
            self.mm.waveInAddBuffer(self.h, ctypes.byref(h), ctypes.sizeof(HDR))
            self.i = (self.i + 1) % len(self.hdr)
        return got
    def free(self): return bool(self.hdr[self.i].flags & DONE)
    def write(self, x):
        h = self.hdr[self.i]; h.flags &= ~DONE
        ctypes.memmove(self.mem[self.i], x.tobytes(), CHUNK * 2)
        self.mm.waveOutWrite(self.h, ctypes.byref(h), ctypes.sizeof(HDR))
        self.i = (self.i + 1) % len(self.hdr)
    def close(self):
        getattr(self.mm, f"wave{self.d}Reset")(self.h)
        for h in self.hdr: getattr(self.mm, f"wave{self.d}UnprepareHeader")(self.h, ctypes.byref(h), ctypes.sizeof(HDR))
        getattr(self.mm, f"wave{self.d}Close")(self.h)

def installed():
    """True when VB-CABLE's two ends are there."""
    try: return any(map(CABLE_IN.search, wave_devices(True))) and any(map(CABLE_OUT.search, wave_devices()))
    except Exception: return False

class AllMics:
    """Runs from the press of an ask button until Claude has stopped recording."""
    QUEUE = 5                                                 # output buffers: 0.1 s
    TAIL = Track.DELAY / RATE + QUEUE * CHUNK / RATE + 0.15   # s the sound arrives late: keep Claude recording that much longer
    LEAD = 0.8                                                # s of silence first: the app's dictation needs a moment to start
    gaps = 0                                                  # times the cable ran dry, so a bit of sound went missing
    waiting = False                                           # hands-free: keep the sound until go()
    ear = staticmethod(lambda name, rms: None)                # gets the level of every chunk
    def __init__(self, prefer=None, sink=None, hold=False, given=None):
        """prefer: pattern of the microphone to favour, hold: see Picker. sink: function taking the chunks instead of the cable (tests)."""
        self.sink, self.out, self.mics, self.tracks = sink, None, {}, {}
        if given:                                             # smc_follow's open microphones, with what they just heard
            self.mics, self.tracks, first, self.ear, hist = given; self.waiting = True
        for name, i in ({} if given else wave_devices()).items():
            if VIRTUAL.search(name): continue
            try: self.mics[name], self.tracks[name] = Stream(i, False, 25), Track()
            except OSError as e: log.info("ask claude: can't listen through %s (%s)", name, e)
        if not self.mics: raise RuntimeError("no microphone could be opened")
        if sink is None:
            try: self.out = Stream(next(i for n, i in wave_devices(True).items() if CABLE_IN.search(n)), True, self.QUEUE)
            except Exception: self._close(); raise
        self.prefer = next((n for n in self.mics if prefer and re.search(prefer, n, re.I)), None)
        self.pick = Picker(self.mics, self.prefer, hold)
        self.trail = deque(maxlen=1)                          # the pick, as late as the sound is
        if given: self.pick.best = first; self.pick.hist = {n: list(h) for n, h in hist.items()}   # knows the room already
        self.time = dict.fromkeys(self.mics, 0)               # chunks passed on from each
        self.level = {n: [[], 0, 0] for n in self.mics}       # for loudness(): rms of every chunk, highest sample, samples at the limit
        self._stop, self._cut, self._lock = threading.Event(), False, threading.Lock()
        self._t = threading.Thread(target=self._run, daemon=True, name="all-mics"); self._t.start()
    def live(self):
        """Sound is arriving from the microphone in use (a Bluetooth one takes most of a second)."""
        return self.tracks[self.prefer or self.pick.best].alive
    def _run(self):
        cur, next_t = None, time.perf_counter()
        try:
            while not self._stop.is_set():
                fresh = {}
                for n, s in self.mics.items():
                    got = s.read()
                    for x in got:
                        if self._cut: x = np.zeros_like(x)
                        self.tracks[n].add(x)
                        fresh.setdefault(n, []).append(float(np.sqrt(np.mean(x.astype(np.float32) ** 2))) if len(x) else 0.0)
                        self.ear(n, fresh[n][-1])
                        if len(x) and not self._cut:
                            lv, top = self.level[n], np.abs(x.astype(np.int32))
                            lv[0].append(fresh[n][-1]); lv[1] = max(lv[1], int(top.max())); lv[2] += int((top >= 32700).sum())
                while any(fresh.values()): self.trail.append(self.pick.feed({n: v.pop(0) for n, v in fresh.items() if v}))
                if self.out and cur and not self.waiting and all(h.flags & DONE for h in self.out.hdr): self.gaps += 1
                while self.out.free() if self.out else time.perf_counter() >= next_t:
                    if self.waiting:
                        x = np.zeros(CHUNK, np.int16)
                        if self.out: self.out.write(x)
                        else: next_t += CHUNK / RATE
                        continue
                    best = self.trail[0] if self.trail else self.pick.best
                    x = None
                    if best != cur:
                        self.tracks[best].seek(); x = self.tracks[best].take(CHUNK)
                        if cur:                               # fade over, so the switch doesn't click
                            k = np.linspace(0, 1, CHUNK); x = (self.tracks[cur].take(CHUNK) * (1 - k) + x * k).astype(np.int16)
                        cur = best
                    if x is None: x = self.tracks[cur].take(CHUNK)
                    self.time[cur] += 1
                    if self.out: self.out.write(x)
                    else: self.sink(x); next_t += CHUNK / RATE
                time.sleep(0.005)
        except Exception as e: log.exception("ask claude, listening through every microphone: %s", e)
    def go(self):
        """Claude is recording now: play from the marks on, so it hears the first words too. Everything stays that
        much behind, so it needs the same time longer at the end."""
        if not self.waiting: return
        for t in self.tracks.values(): t.DELAY = max(Track.DELAY, t.end - t.mark + int(self.LEAD * RATE))
        late = max(t.DELAY for t in self.tracks.values()) - Track.DELAY
        self.TAIL = AllMics.TAIL + late / RATE
        self.trail = deque([self.pick.best] * (late // CHUNK), maxlen=max(1, late // CHUNK))
        self.waiting = False
    def cut(self):
        """The button was let go: what was said until now still goes through, nothing after it."""
        self._cut = True
    def stop(self):
        with self._lock:
            if self._stop.is_set(): return
            self._stop.set()
        self._t.join(2); self._close()
    def _close(self):
        for s in [*self.mics.values(), *([self.out] if self.out else [])]:
            try: s.close()
            except Exception as e: log.debug("closing a microphone: %s", e)
    def shares(self):
        """{microphone: part of the time it was the one passed on}, most used first."""
        total = sum(self.time.values()) or 1
        return {n: t / total for n, t in sorted(self.time.items(), key=lambda kv: -kv[1])}
    def loudness(self):
        """How loud the voice was in each microphone that was used, and whether its sensitivity fits."""
        out = []
        for n, share in self.shares().items():
            v, top, limit = self.level[n]
            if share < 0.05 or not v: continue
            said = [r for r in v if r > max(40.0, 4 * max(1.0, sorted(v)[len(v) // 10]))]
            what = "too loud, distorts" if limit > 20 else "close to too loud" if top > 29500 else "very quiet" if top < 1000 else "fine"
            out.append(f"{n} peak {top / 327.68:.0f}%, average {np.median(said) / 327.68 if said else 0:.1f}%: {what}")
        return ("; ".join(out) or "not heard") + (f" ({self.gaps} gaps in the sound)" if self.gaps else "")
    def summary(self): return ", ".join(f"{n} {s:.0%}" for n, s in self.shares().items())
