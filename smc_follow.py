"""Hands-free follow-up: after an answer was read out loud, notice when the user starts talking back.

With send, the microphones and the last seconds of sound go to smc_mics.AllMics, so Claude hears the first words too.
Without it only the verdict is logged. Nothing is stored; sound only exists in memory for a few seconds.
The hard part is the speakers: the microphones hear them too. Windows tells how loud the output is at every moment, and
while the answer is read out the microphones show how much of that reaches them. Afterwards only sound clearly louder
than the speakers can explain counts as a voice.
"""
import logging, re, threading, time
from collections import deque
import numpy as np
import smc_mics

log = logging.getLogger()
db = lambda x: 20 * float(np.log10(max(x, 1e-6)))

class Detector:
    OVER_ECHO, OVER_NOISE, MIN = 2.0, 4.0, 60.0               # 6 dB above the speakers, 12 dB above the room, smallest rms
    NEED, OF = 12, 25                                         # loud 20 ms chunks out of the last 0.5 s
    def __init__(self, names):
        self.ratio, self.hist, self.hits = ({n: [] for n in names} for _ in range(3))
        self.new = set()                                      # microphones opened only after the answer
        self.room = {}                                        # fixed once a voice was heard
        self.gain, self.best = {}, {n: -99.0 for n in names}  # best: dB above the speakers while listening
    def _note(self, n, rms):
        h = self.hist[n]; h.append(rms); del h[:-200]
    def learn(self, n, rms, out):
        """While the answer plays. out: loudest output level (0-1) of the last quarter second."""
        self._note(n, rms)
        if out > 0.01: self.ratio[n].append(rms / out)
    def ready(self):
        self.gain = {n: float(np.percentile(r, 95)) for n, r in self.ratio.items() if len(r) >= 50}    # 1 s of sound
    def worn(self, n):
        """This microphone is on the headphones the sound plays on: it doesn't hear what they play."""
        self.gain[n], self.new = 0.0, {n}
    def hear(self, n, rms, out):
        """After the answer. True once this microphone hears a voice."""
        self._note(n, rms)
        if n not in self.gain: return False                   # it never learned the speakers: can't tell
        h = self.hist[n]; room = self.room.get(n) or max(sorted(h)[len(h) // 10], 1.0)
        if n in self.new and len(h) < 50: room = min(room, 60.0)       # just opened: someone who talks at once isn't the room's noise
        echo = self.gain[n] * out
        loud = rms > self.MIN and rms > self.OVER_NOISE * room and rms > self.OVER_ECHO * echo
        if rms > self.MIN and rms > self.OVER_NOISE * room: self.best[n] = max(self.best[n], db(rms / max(echo, room)))
        k = self.hits[n]; k.append(loud); del k[:-self.OF]
        return sum(k) >= self.NEED

    def freeze(self):
        self.room = {n: max(sorted(h)[len(h) // 10], 1.0) for n, h in self.hist.items() if h}

class FollowUp:
    """One run per answer. talking() is True while it's read out; on_end(microphone or None, seconds, detector)."""
    TAIL = 0.4                                                # s the room needs to go quiet after the last word
    BACK, SILENCE, LONGEST = 6.0, 4.0, 120.0                  # s kept from before it noticed (at most back to the end of the answer); pause that ends it; cap
    LATE, SETTLE = 3.0, 0.3                                   # s at most until the headphones' microphone delivers sound; s to leave out of its start
    open, hp = False, False                                   # open: it waits for a reply. hp: the headphones' microphone is open here
    def __init__(self, talking, on_end, secs=5.0, send=None, cue=lambda kind: None, use=lambda name: True, late=lambda name: False):
        """send(given): a voice was heard, start the question with these microphones. Returns active(), True while it
        records, and finish(), which ends and sends it. use(name): whether to listen through this microphone.
        late(name): open it only when the answer is over (the headphones' one, which spoils what they play)."""
        self.late = late
        self.talking, self.on_end, self.secs, self.send, self.cue, self.use = talking, on_end, secs, send, cue, use
        self.out, self.heard_t = 0.0, 0.0
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="follow-up"); self.thread.start()
    def stop(self): self._stop.set()
    def _run(self):
        mics = {}
        try:
            import comtypes
            try: comtypes.CoInitializeEx(0)
            except OSError: pass
            from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
            meter = AudioUtilities.GetSpeakers()._dev.Activate(IAudioMeterInformation._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(IAudioMeterInformation)
            t0 = time.time()
            while not self.talking():                         # it may still be waiting for its turn
                if self._stop.wait(0.05) or time.time() - t0 > 330: return
            for n, i in smc_mics.wave_devices().items():
                if smc_mics.VIRTUAL.search(n) or not self.use(n): continue
                try: mics[n] = smc_mics.Stream(i, False, 25)
                except OSError as e: log.info("follow-up: can't listen through %s (%s)", n, e)
            later = {n: i for n, i in smc_mics.wave_devices().items() if not smc_mics.VIRTUAL.search(n) and n not in mics and self.late(n)}
            det, outs, end, worn, opened, ready = Detector([*mics, *later]), deque(maxlen=25), None, None, 0.0, 0.0
            tracks = {n: smc_mics.Track() for n in mics}
            for t in tracks.values(): t.KEEP = smc_mics.RATE * 15
            while not self._stop.wait(0.01):
                outs.append(meter.GetPeakValue()); out, now = max(outs), time.time()
                if not self.talking() and end is None: end = now + self.TAIL
                if end is not None and later:
                    n, i = later.popitem(); later = {}; opened = now
                    try: mics[n], tracks[n], worn, self.hp = smc_mics.Stream(i, False, 25), smc_mics.Track(), n, True; tracks[n].KEEP = smc_mics.RATE * 15
                    except OSError as e: log.info("follow-up: can't listen through %s (%s)", n, e)
                if worn and not ready:                        # the time to answer starts when the headphones hear you
                    if tracks[worn].alive: ready = now + self.SETTLE; end = max(end, ready)
                    elif now - opened > self.LATE: log.info("follow-up: no sound came from %s", worn); ready, end = now, max(end, now)
                    else: end = max(end, now + 0.05)
                live = end is not None and now >= end
                if live and not det.gain:
                    det.ready()
                    if worn and tracks[worn].alive: det.worn(worn)
                    if not det.gain: log.info("follow-up: the answer was too short to learn the speakers"); return
                    self.open = True; self.cue("open")
                for n, s in mics.items():
                    for x in s.read():
                        tracks[n].add(x)
                        rms = float(np.sqrt(np.mean(x.astype(np.float32) ** 2))) if len(x) else 0.0
                        if n == worn and (not ready or now < ready): continue      # switching on: silence and clicks
                        if not live: det.learn(n, rms, out) if not worn else det._note(n, rms)
                        elif det.hear(n, rms, out):
                            self.open = False; self.on_end(n, now - end, det)
                            if self.send: given, mics, self.hp = (mics, tracks, n, self._ear(det), det.hist), {}, False; self._question(given, det, meter, outs, now - end)
                            return
                if live and now - end > self.secs: self.open = False; self.cue("closed"); self.on_end(None, self.secs, det); return
        except Exception as e: log.warning("follow-up: %s", e, exc_info=True)
        finally:
            self.open = self.hp = False
            for s in mics.values():
                try: s.close()
                except Exception as e: log.debug("follow-up, closing a microphone: %s", e)

    def _ear(self, det):
        def ear(n, rms):
            if det.hear(n, rms, self.out): self.heard_t = time.time()
        return ear

    def _question(self, given, det, meter, outs, waited):
        """Let the question run until a pause of SILENCE s."""
        det.freeze(); det.NEED = 5                            # it's known to be a voice now: quiet words and endings count too
        for t in given[1].values(): t.mark = max(t.start, t.end - int(smc_mics.RATE * min(self.BACK, waited + self.TAIL)))
        self.heard_t = t0 = time.time()
        active, finish = self.send(given)
        while not self._stop.wait(0.01):
            outs.append(meter.GetPeakValue()); self.out, now = max(outs), time.time()
            if not active(): return
            if now - self.heard_t > self.SILENCE: finish(self.SILENCE); return
            if now - t0 > self.LONGEST: finish(0); return
