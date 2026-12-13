"""Says text out loud on the current Windows output with the built-in voices (offline). Used for answers to questions
asked with an ask_claude button that has speak = true: Claude calls the connector's smc_speak tool, which lands here."""
import logging, re, threading

log = logging.getLogger()
ONECORE = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"
MAX_CHARS = 4000

def plain(text):
    """Markdown reads badly out loud: keep the words, drop the symbols, code blocks and link addresses."""
    t = re.sub(r"```.*?(```|$)", " ", str(text), flags=re.S)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"^\s*(#+|[-*]|>)\s+", "", t, flags=re.M)
    t = re.sub(r"[*`|]|__", "", t)
    return re.sub(r"[ \t]+", " ", t).strip()[:MAX_CHARS]

class Speaker:
    def __init__(self): self._stop, self.thread, self.lock = threading.Event(), None, threading.Lock()

    def busy(self): return bool(self.thread and self.thread.is_alive())

    def stop(self): self._stop.set()

    def say(self, text, voice=None, rate=1):
        """Starts talking and returns at once. A new text replaces the one being read."""
        text = plain(text)
        if not text: raise ValueError("nothing to say")
        with self.lock:
            self._stop.set()                                 # each run has its own event, so this only ends the old one
            self._stop = threading.Event()
            self.thread = threading.Thread(target=self._run, args=(text, voice, int(rate), self._stop), daemon=True)
            self.thread.start()
        return len(text)

    def _run(self, text, voice, rate, stop):
        try:
            import comtypes, comtypes.client
            try: comtypes.CoInitializeEx(0)
            except OSError: pass
            v = comtypes.client.CreateObject("SAPI.SpVoice")     # a new one each time follows the current output device
            tok = self._voice(comtypes.client, v, voice or "Mark")
            if tok is not None: v.Voice = tok
            v.Rate = max(-10, min(10, rate))
            v.Speak(text, 1 | 16)                                # async, not XML
            while not v.WaitUntilDone(50):
                if stop.is_set(): v.Speak("", 1 | 2); return     # 2 = drop what's left
        except Exception as e: log.warning("speaking: %s", e)

    @staticmethod
    def _voice(client, v, part):
        cat = client.CreateObject("SAPI.SpObjectTokenCategory")
        toks = []
        try: cat.SetId(ONECORE, False); toks += list(cat.EnumerateTokens())
        except Exception: pass
        toks += list(v.GetVoices())
        return next((t for t in toks if part.lower() in t.GetDescription().lower()), None)
