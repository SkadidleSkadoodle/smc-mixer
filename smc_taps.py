"""Two double taps in a row on Bluetooth headphones start a question, like an ask button.

Windows hands a headphones' play/pause straight to the app that plays, without a key press or a word about where it came
from. So what shows is an app that pauses and plays again (or the other way round) shortly after, while nobody touched the
keyboard, the mouse or the mixer. The music ends up as it was. The headphones' microphone only opens then.
"""
import asyncio, ctypes, logging, threading, time
from collections import deque
from ctypes import wintypes as w
import numpy as np
import smc_ask, smc_follow, smc_mics

log = logging.getLogger()
PLAYING, PAUSED = 4, 5

class Pairs:
    """Finds the two double taps. toggle() gets every change between playing and paused."""
    LEAST, MOST, HANDS = 0.4, 5.0, 0.7                        # s between them (apps flicker for 0.1 s between songs); s after the keyboard or mouse that still counts as done there
    def __init__(self): self.state, self.last, self.pair = {}, None, ()     # pair: (app, t) of the two that counted
    def toggle(self, app, status, title, t, hands=99.0):
        """hands: s since the keyboard, mouse or mixer was used. Returns "go", why it doesn't count, or None."""
        was, self.state[app] = self.state.get(app), status
        if was is None or was == status or {was, status} != {PLAYING, PAUSED}: return None
        first, self.last = self.last, (app, title, t, hands)
        if not first or t - first[2] > self.MOST: return None
        # with two apps open Windows may give the second tap to the other one, and one tap may change both at once
        if t - first[2] < self.LEAST:
            if first[0] != app: return None
            self.last = None; return "too fast for two double taps"
        if first[0] == app and first[1] != title: return "another song"
        if min(hands, first[3]) < self.HANDS: return "the keyboard, mouse or mixer was used"
        self.last, self.pair = None, ((first[0], first[2]), (app, t))
        return "go"

class LASTINPUT(ctypes.Structure): _fields_ = [("size", w.UINT), ("t", w.DWORD)]
def idle():
    """s since the keyboard or mouse was last used."""
    i = LASTINPUT(ctypes.sizeof(LASTINPUT))
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(i)): return 99.0
    return ((ctypes.windll.kernel32.GetTickCount() - i.t) & 0xFFFFFFFF) / 1000

class Watch:
    """Follows every media app through Windows' events, so it costs nothing while nothing changes."""
    AROUND = 0.8                                              # s a page's word about a toggle may be away from Windows' one
    def __init__(self, smtc, on_go, hands, pages=lambda app: None):
        """smtc: the bridge's Smtc (its loop and session manager). on_go(app), hands(): s since the mixer was used.
        pages(app): times a play/pause reached that browser's pages from outside, None if it can't tell (not a linked browser)."""
        self.pages = pages
        self.smtc, self.on_go, self.hands, self.pairs, self.held = smtc, on_go, hands, Pairs(), []
        smtc.loop.call_soon_threadsafe(self._begin)
    def _begin(self): self._task = self.smtc.loop.create_task(self._start())          # a reference, or Python drops it
    async def _start(self):
        try:
            mgr = await self.smtc._manager()
            self._token = mgr.add_sessions_changed(lambda *_: self.smtc.loop.call_soon_threadsafe(self._attach))
            self._attach()
        except Exception as e: log.warning("headphone taps: %s", e)
    def _attach(self):
        for s, token in self.held:
            try: s.remove_playback_info_changed(token)
            except Exception: pass                            # the app is gone
        self.held = []
        for s in self.smtc.mgr.get_sessions():
            app = s.source_app_user_model_id or ""
            def changed(s, _, app=app): t, h = time.monotonic(), min(idle(), self.hands()); self.smtc.loop.call_soon_threadsafe(self._changed, s, app, t, h)
            try: self.pairs.state.setdefault(app, int(s.get_playback_info().playback_status)); self.held.append((s, s.add_playback_info_changed(changed)))
            except Exception as e: log.debug("headphone taps, %s: %s", app, e)
    def _changed(self, s, app, t, h):
        try:
            status = int(s.get_playback_info().playback_status)
            if status in (PLAYING, PAUSED) and self.pairs.state.get(app) != status: self._look = self.smtc.loop.create_task(self._toggle(s, app, status, t, h))
        except Exception as e: log.debug("headphone taps, %s: %s", app, e)
    def by_hand(self, pair):
        """Both came from outside the page. A Twitch ad blocker pauses and plays too, which set this off (Dec 17 2026)."""
        for app, t in pair:
            times = self.pages(app)
            if times is not None and not any(abs(h - t) < self.AROUND for h in times): return False
        return True
    async def _toggle(self, s, app, status, t, h):
        try: title = (await s.try_get_media_properties_async()).title
        except Exception: title = None
        why = self.pairs.toggle(app, status, title, t, h)
        if why == "go":
            pair = self.pairs.pair
            while not (real := self.by_hand(pair)) and time.monotonic() - t < self.AROUND: await asyncio.sleep(0.05)
            if real: self.on_go(app)
            else: log.info("headphone taps: %s toggled twice, not counted: the page did it itself (%s)", app, title)
        elif why: log.info("headphone taps: %s toggled twice, not counted: %s", app, why)

class Question:
    """One question by taps: opens every microphone, waits for the headphones' one, cues, and ends after a pause.
    Claude only opens once a voice is heard: a video that pauses and plays by itself looks just like the taps."""
    OPEN, SILENCE, FIRST, LONGEST = 4.0, 4.0, 7.0, 120.0      # s: for the headphones to switch; pause that sends it; nothing said; cap
    BEFORE = 1.0                                              # s kept from before the voice was noticed: the first word
    QUIET, CHECK = 150.0, 1.3                                 # as in smc_follow: rms too faint to be the user; s to listen before judging
    def __init__(self, cue, take, nothing=lambda: None, text=None):
        """cue(): the microphone is live. take(given): as in smc_wake.Wake. nothing(): nobody spoke, Claude was never opened.
        text(sound): its words, None if nothing can tell."""
        self.nothing, self.text = nothing, text
        self.cue, self.take, self.voice_t, self.hist, self.hits = cue, take, 0.0, {}, {}
        self.thread = threading.Thread(target=self._run, daemon=True, name="tap-question"); self.thread.start()
    def alive(self): return self.thread.is_alive()
    def ear(self, n, v):
        """The voice is listened for in the headphones' microphone only: the others hear the speakers too."""
        if not v: return                                      # it's still switching
        h = self.hist.setdefault(n, []); h.append(v); del h[:-200]
        if n != self.main: return
        k = self.hits.setdefault(n, deque(maxlen=25)); k.append(v > max(60.0, 4 * sorted(h)[len(h) // 10]))
        if sum(k) >= 5: self.voice_t = time.monotonic()
    def user(self, x):
        """Whether x, from the headphones' microphone, is someone talking: a bump or a rustle stands out from the silence too."""
        level = float(np.percentile([np.sqrt(np.mean(c.astype(np.float32) ** 2)) for c in np.array_split(x, max(1, len(x) // smc_mics.CHUNK))], 90))
        said = self.text(x) if level >= self.QUIET and self.text else None
        why = "too faint" if level < self.QUIET else "no words" if said is not None and not smc_follow.words(said) else None
        if why: log.info("headphone taps: a sound, but not you: %s (level %.0f)", why, level)
        return not why
    def _run(self):
        mics = {}
        try:
            for n, i in smc_mics.wave_devices().items():
                if smc_mics.VIRTUAL.search(n): continue
                try: mics[n] = smc_mics.Stream(i, False, 50)
                except OSError as e: log.info("headphone taps: can't listen through %s (%s)", n, e)
            self.main = next((n for n in mics if smc_ask.HEADPHONES.search(n)), None)
            if not self.main: log.info("headphone taps: the headphones have no microphone right now"); return
            tracks = {n: smc_mics.Track() for n in mics}
            for t in tracks.values(): t.KEEP = smc_mics.RATE * 15
            def read():
                for n, s in mics.items():
                    for x in s.read(): tracks[n].add(x); self.ear(n, float(np.sqrt(np.mean(x.astype(np.float32) ** 2))) if len(x) else 0.0)
            t0 = time.monotonic()
            while not tracks[self.main].alive and time.monotonic() - t0 < self.OPEN: read(); time.sleep(0.01)
            if not tracks[self.main].alive: log.info("headphone taps: no sound came from %s", self.main); return
            for t in tracks.values(): t.mark = t.end
            self.voice_t = 0.0; self.cue()
            t0 = time.monotonic()
            seen = 0.0                                        # when a sound was noticed; it's judged CHECK s later
            while True:
                read(); now = time.monotonic(); seen = seen or self.voice_t
                if seen and now - seen >= self.CHECK:         # longer than the cue, which has to be heard before Claude opens
                    ago = int(smc_mics.RATE * (now - seen + self.BEFORE)); x = tracks[self.main]
                    if self.user(x.buf[max(0, x.mark - x.start, len(x.buf) - ago):]): break
                    seen = self.voice_t = 0.0; self.hits.clear()
                elif not seen and now - t0 > self.FIRST:
                    log.info("headphone taps: nothing was said, so Claude wasn't opened"); self.nothing(); return
                time.sleep(0.01)
            for t in tracks.values(): t.mark = max(t.mark, t.end - ago)
            first = {m: list(h) for m, h in self.hist.items()}
            given, mics = (mics, tracks, self.main, self.ear, {m: first.get(m, []) for m in mics}), {}
            t0 = time.monotonic()
            active, listening, finish, drop = self.take(given)
            while active():
                time.sleep(0.02); now = time.monotonic()
                if now - t0 > self.LONGEST: finish(0)
                elif not listening(): continue                # Claude is still opening: the sound is kept
                elif self.voice_t and now - self.voice_t > self.SILENCE: finish(self.SILENCE)
                elif not self.voice_t and now - t0 > self.FIRST: drop()
        except Exception as e: log.warning("headphone taps: %s", e, exc_info=True)
        finally:
            for s in mics.values():
                try: s.close()
                except Exception as e: log.debug("headphone taps, closing a microphone: %s", e)
