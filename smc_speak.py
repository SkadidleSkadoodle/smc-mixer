"""Says text out loud on the current Windows output with the built-in voices (offline). Used for answers to questions
asked with an ask_claude button that has speak = true: Claude calls the connector's smc_speak tool, which lands here."""
import logging, os, re, threading

log = logging.getLogger()
ONECORE = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"
MAX_CHARS = 4000
LEAD_MS = 300                                                # silence before each answer, so its first sound isn't clipped
QUIET, AUDIBLE = 0.10, 0.30                                  # an output below QUIET is raised to AUDIBLE for the answer

def open_output(ep):
    """Make sure the output can be heard. Returns a function that puts it back the way it was."""
    muted, level = bool(ep.GetMute()), ep.GetMasterVolumeLevelScalar()
    if muted: ep.SetMute(0, None)
    if level < QUIET: ep.SetMasterVolumeLevelScalar(AUDIBLE, None)
    if muted or level < QUIET: log.info("speaking: output was %s, opened it for the answer", "muted" if muted else f"at {level:.0%}")
    def back():
        # only undo what's still as we left it: a fader or mute button used meanwhile wins
        if level < QUIET and abs(ep.GetMasterVolumeLevelScalar() - AUDIBLE) < 0.02: ep.SetMasterVolumeLevelScalar(level, None)
        if muted: ep.SetMute(1, None)
    return back

def open_own_sessions():
    """The voice's own entry in the Windows volume mixer: never muted, always 100%."""
    from pycaw.pycaw import AudioUtilities
    for s in AudioUtilities.GetAllSessions():
        if s.ProcessId != os.getpid(): continue
        v = s.SimpleAudioVolume
        if v.GetMute(): v.SetMute(0, None); log.info("speaking: the voice was muted in Windows, unmuted it")
        if v.GetMasterVolume() < 1: v.SetMasterVolume(1.0, None)

def plain(text):
    """Markdown reads badly out loud: keep the words, drop the symbols, code blocks and link addresses."""
    t = re.sub(r"```.*?(```|$)", " ", str(text), flags=re.S)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"^\s*(#+|[-*]|>)\s+", "", t, flags=re.M)
    t = re.sub(r"[*`|]|__", "", t)
    return re.sub(r"[ \t]+", " ", t).strip()[:MAX_CHARS]

class Speaker:
    def __init__(self):
        self._stop, self.thread, self.lock = threading.Event(), None, threading.Lock()
        self.run = None                                      # the run started last, which may still be waiting
        self.talking = None                                  # the run that is talking right now (its stop event)
        self.hold = lambda: False                            # True while a question is being asked: don't talk over it

    def busy(self): return bool(self.thread and self.thread.is_alive())

    def stop(self): self._stop.set()

    def say(self, text, voice=None, rate=1, own_volume=True):
        """Starts talking and returns at once. A new text replaces the one being read. own_volume puts the voice's own
        entry in the Windows volume mixer at 100% and unmuted; pass False when a strip controls it."""
        text = plain(text)
        if not text: raise ValueError("nothing to say")
        with self.lock:
            self._stop.set()                                 # each run has its own event, so this only ends the old one
            self._stop = self.run = threading.Event()        # talking is run = this answer is being read, not an earlier one
            self.thread = threading.Thread(target=self._run, args=(text, voice, int(rate), self._stop, self.thread, own_volume), daemon=True)
            self.thread.start()
        return len(text)

    def _my_turn(self, stop):
        """Waits while a question is being asked. False when this answer was stopped meanwhile."""
        if self.hold() and not stop.is_set(): log.info("speaking: waiting until the question is asked")
        while self.hold() and not stop.wait(0.05): pass
        return not stop.is_set()

    def _run(self, text, voice, rate, stop, prev, own_volume=True):
        back = None
        if prev: prev.join(3)                                # let the old answer put the output back first
        if not self._my_turn(stop): return
        try:
            import comtypes, comtypes.client
            try: comtypes.CoInitializeEx(0)
            except OSError: pass
            v = comtypes.client.CreateObject("SAPI.SpVoice")     # a new one each time follows the current output device
            tok = self._voice(comtypes.client, v, voice or "Mark")
            if tok is not None: v.Voice = tok
            v.Rate = max(-10, min(10, rate))
            try:
                from pycaw.pycaw import AudioUtilities
                back = open_output(AudioUtilities.GetSpeakers().EndpointVolume)
                if own_volume: open_own_sessions()
            except Exception as e: log.warning("speaking, checking the volume: %s", e)
            # a fresh SpVoice opens a new output stream each answer, and the first ~0.1-0.3 s it plays can be lost while
            # that stream starts (heard as the first letters missing, Dec 16 2026), so lead with silence the voice skips
            esc = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            v.Speak(f'<silence msec="{LEAD_MS}"/>{esc}', 1 | 8)  # async, XML (only for the silence)
            self.talking = stop
            n = 0
            while not v.WaitUntilDone(50):
                n += 1
                if own_volume and n in (2, 10):                                 # the first time, its volume entry only exists once it talks
                    try: open_own_sessions()
                    except Exception as e: log.warning("speaking, checking the volume: %s", e)
                if stop.is_set(): v.Speak("", 1 | 2); return     # 2 = drop what's left
        except Exception as e: log.warning("speaking: %s", e)
        finally:
            if self.talking is stop: self.talking = None
            try:
                if back: back()
            except Exception as e: log.warning("speaking, putting the volume back: %s", e)

    @staticmethod
    def _voice(client, v, part):
        cat = client.CreateObject("SAPI.SpObjectTokenCategory")
        toks = []
        try: cat.SetId(ONECORE, False); toks += list(cat.EnumerateTokens())
        except Exception: pass
        toks += list(v.GetVoices())
        return next((t for t in toks if part.lower() in t.GetDescription().lower()), None)
