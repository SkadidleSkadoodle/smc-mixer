"""Quick commands after "hey Claude": what the mixer does itself instead of asking Claude.

parse() turns the recognized words into (what, details) or None (then it's a question for Claude). It has to match the
whole sentence, so "what song should I play next" never becomes "next song". Quick runs them for the bridge: everything
that touches audio happens on the bridge's thread, slow things (Spotify, Snapmural) on their own.
"""
import datetime, difflib, json, logging, os, re, threading, time, urllib.request
import smc_chirp, smc_spotify

log = logging.getLogger()
SNAPMURAL = "http://127.0.0.1:47920"
ONES = dict(zip("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(), range(20)))
TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))

# ----- words -----
def clean(text, digits=True):
    """Lower case, no punctuation, numbers as digits, no politeness."""
    t = text.lower().replace("’", "'").replace("%", " percent ")
    t = re.sub(r"\b([ap])\.?\s?m\b\.?", r"\1m", t)
    t = re.sub(r"(\d)[:.](\d\d)\b", r"\1:\2", t)
    t = re.sub(r"[^a-z0-9:' ]+", " ", t)
    out = []
    for w in t.split():
        if not digits: out.append(w)
        elif w in TENS: out.append(str(TENS[w]))
        elif w in ONES:
            if out and re.fullmatch(r"[2-9]0", out[-1]) and 0 < ONES[w] < 10: out[-1] = str(int(out[-1]) + ONES[w])
            else: out.append(str(ONES[w]))
        elif w == "hundred": out[-1:] = [str(int(out[-1]) * 100)] if out and out[-1].isdigit() else ["100"]
        else: out.append(w)
    t = re.sub(r"\b1 100\b|\ba 100\b", "100", " ".join(out))
    t = re.sub(r"^((can|could|would) you|please|okay|ok|um|uh|so|just|now)\s+", "", re.sub(r"^((can|could|would) you|please|okay|ok|um|uh|so|just|now)\s+", "", t))
    return re.sub(r"\s+(please|now|for me|thanks|thank you)$", "", t).strip()

UNIT = r"(?:seconds?|secs?|minutes?|mins?|hours?)"
AMOUNT = r"(?:\d+(?: and a half)?|an?|half an?)"
DUR = rf"(?:{AMOUNT} {UNIT}(?: and a half)?(?: (?:and )?{AMOUNT} {UNIT})?)"
CLOCK = r"(?:(?:tomorrow (?:at )?)?(?:\d{1,2}(?::\d\d| \d\d)?(?: ?[ap]m)?|noon|midnight|half past \d{1,2})(?: tomorrow)?)"

def duration(t):
    """Seconds in "10 minutes", "an hour and a half", "1 hour and 20 minutes"."""
    total, last = 0.0, 0
    for n, half, unit, more in re.findall(rf"(\d+|half an?|an?)( and a half)? ({UNIT})( and a half)?", t):
        last = 3600 if unit[0] == "h" else 60 if unit[0] == "m" else 1
        total += ((0.5 if n.startswith("half") else 1 if n[0] == "a" else int(n)) + (0.5 if half or more else 0)) * last
    return total

def morning(t):
    """An alarm for 7 means the morning."""
    p = re.fullmatch(r"(tomorrow (?:at )?)?(\d{1,2})([: ]\d\d)?( tomorrow)?", t)
    return clock(f"{p[1] or ''}{p[2]}{p[3] or ''} am{p[4] or ''}" if p and 4 <= int(p[2]) <= 11 else t)

def clock(t, now=None):
    """The next time it's that late, as a timestamp. Without am or pm: whichever comes first."""
    now = now or datetime.datetime.now()
    day = now.date() + datetime.timedelta(days=1) if "tomorrow" in t else None
    t = t.replace("tomorrow", "").strip()
    if "noon" in t: h, m, half = 12, 0, "pm"
    elif "midnight" in t: h, m, half = 0, 0, "x"
    elif p := re.search(r"half past (\d{1,2})", t): h, m, half = int(p[1]), 30, ""
    else:
        p = re.search(r"(\d{1,2})(?:[: ](\d\d))? ?([ap]m)?", t)
        h, m, half = int(p[1]), int(p[2] or 0), p[3] or ""
    if h > 24 or m > 59: return None
    if half == "pm" and h < 12: h += 12
    if half == "am" and h == 12: h = 0
    at = datetime.datetime.combine(day or now.date(), datetime.time(h % 24, m))
    if day:
        return at.timestamp()
    for _ in range(4):                                        # 12 hours later when am/pm is open, else a day
        if at > now: return at.timestamp()
        at += datetime.timedelta(hours=12 if not half and 0 < h <= 12 else 24)

def spoken(secs):
    """60 -> "1 minute", 5400 -> "1 hour and 30 minutes"."""
    secs = int(round(secs)); h, m, s = secs // 3600, secs % 3600 // 60, secs % 60
    if h: s = 0
    parts = [f"{n} {w}{'' if n == 1 else 's'}" for n, w in ((h, "hour"), (m, "minute"), (s, "second")) if n]
    return " and ".join(parts) or "0 seconds"

def at_words(ts):
    d = datetime.datetime.fromtimestamp(ts); days = (d.date() - datetime.date.today()).days
    return f"{d.hour % 12 or 12}{f':{d.minute:02d}' if d.minute else ''} {'AM' if d.hour < 12 else 'PM'}" + (" tomorrow" if days == 1 else "")

def me_to_you(t): return re.sub(r"\b(my|me|i'm|i am|i)\b", lambda m: {"my": "your", "me": "you", "i": "you"}.get(m[0], "you're"), t)

# ----- what can be said -----
MUSIC = r"(?:the |my |this |that )?(?:music|songs?|track|spotify|playback|player)"
RULES = [(re.compile("(?:" + p + r")\Z"), f) for p, f in (
    (rf"(?:pause|stop)(?: (?:{MUSIC}|it|that|playing))?", lambda m: ("music", "pause")),
    (rf"(?:play|resume|continue|unpause|start)(?: {MUSIC})?(?: again)?|keep playing", lambda m: ("music", "play")),
    (rf"(?:play |go to )?(?:the )?next(?: (?:song|track|1))?|skip(?: {MUSIC}| it| this(?: 1)?| that)?", lambda m: ("music", "next")),
    (r"(?:play |go to )?(?:the )?(?:previous|last)(?: (?:song|track|1))|go back(?: (?:a|1) (?:song|track))?|previous", lambda m: ("music", "previous")),
    (r"(?:set |turn |put )?(?:the |my )?(music|spotify|song)(?: volume)? (?:up |down )?(?:to |at )?(\d+)(?: percent)?", lambda m: ("volume", {"of": "music", "to": int(m[2])})),
    (r"(?:(?:set|turn|put|change) )?(?:the |my )?(?:volume|sound|it)(?: up| down)? ?(?:to|at)? (\d+)(?: percent)?", lambda m: ("volume", {"to": int(m[1])})),
    (r"turn (?:up|down) (?:the )?(?:volume|sound) to (\d+)(?: percent)?", lambda m: ("volume", {"to": int(m[1])})),
    (r"(?:turn )?(?:the |my )?(music|spotify|song) (up|down)(?: (?:by )?(\d+)(?: percent)?)?", lambda m: ("volume", {"of": "music", "by": (1 if m[2] == "up" else -1) * int(m[3] or 10)})),
    (r"turn (up|down) (?:the |my )?(music|spotify|song)(?: (?:by )?(\d+)(?: percent)?)?", lambda m: ("volume", {"of": "music", "by": (1 if m[1] == "up" else -1) * int(m[3] or 10)})),
    (r"(?:turn )?(?:the |my )?(?:volume|sound|it) (up|down)(?: (?:by )?(\d+)(?: percent)?| a (?:bit|little))?", lambda m: ("volume", {"by": (1 if m[1] == "up" else -1) * int(m[2] or 10)})),
    (r"turn (up|down)(?: the (?:volume|sound))?(?: (?:by )?(\d+)(?: percent)?| a (?:bit|little))?", lambda m: ("volume", {"by": (1 if m[1] == "up" else -1) * int(m[2] or 10)})),
    (r"(?:a (?:bit|little) )?(louder|quieter)", lambda m: ("volume", {"by": 10 if m[1] == "louder" else -10})),
    (r"mute(?: (?:it|everything|the sound|all|the volume|the speakers))?", lambda m: ("mute", True)),
    (r"unmute(?: (?:it|everything|the sound|all|the volume|the speakers))?", lambda m: ("mute", False)),
    (r"(?:set |turn |put )?(?:the |my )?(?:(?:screen|monitor) )?(?:brightness|screens?|monitors?)(?: up| down)? ?(?:to|at)? (\d+)(?: percent)?", lambda m: ("brightness", {"to": int(m[1])})),
    (r"(?:set |turn |put )?(?:the )?(?:screen|monitor) (\d)(?: brightness)? (?:to|at) (\d+)(?: percent)?", lambda m: ("brightness", {"to": int(m[2]), "monitor": int(m[1])})),
    (r"(?:turn )?(?:the |my )?(?:brightness|screens?|monitors?) (up|down)(?: (?:by )?(\d+)(?: percent)?)?", lambda m: ("brightness", {"by": (1 if m[1] == "up" else -1) * int(m[2] or 15)})),
    (r"turn (up|down) (?:the |my )?(?:brightness|screens?|monitors?)(?: (?:by )?(\d+)(?: percent)?)?", lambda m: ("brightness", {"by": (1 if m[1] == "up" else -1) * int(m[2] or 15)})),
    (r"(?:make it )?(?:a (?:bit|little) )?(brighter|dimmer|darker)", lambda m: ("brightness", {"by": 15 if m[1] == "brighter" else -15})),
    (r"(?:switch|change|go|move)(?: the (?:sound|output|audio))? (?:over )?to (?:the |my )?(headphones?|headset|speakers?|laptop speakers?|monitor speakers?)|use (?:the |my )?(headphones?|headset|speakers?|laptop speakers?|monitor speakers?)",
        lambda m: ("output", m[1] or m[2])),
    (r"(?:switch|change|next)(?: the)? (?:output|audio output|sound output)", lambda m: ("output", "next")),
    (rf"(?:(?:set|start|make|create|put on) )?(?:me )?(?:an? |another )?(?:new )?(?:timer (?:for |of |to )?)?({DUR})(?: timers?)?(?: (?:for|to|called|named) (?:the |my )?(.+))?", lambda m: ("timer", {"secs": duration(m[1]), "what": m[2] or ""}) if "timer" in m[0] else None),
    (rf"remind me (?:in|after) ({DUR}) (?:to |about |that )?(.+)", lambda m: ("timer", {"secs": duration(m[1]), "what": m[2], "remind": True})),
    (rf"remind me (?:to |about |that )(.+) (?:in|after) ({DUR})", lambda m: ("timer", {"secs": duration(m[2]), "what": m[1], "remind": True})),
    (rf"remind me (?:at )?({CLOCK}) (?:to |about |that )(.+)", lambda m: ("timer", {"at": clock(m[1]), "what": m[2], "remind": True})),
    (rf"remind me (?:to |about |that )(.+) (?:at )({CLOCK})", lambda m: ("timer", {"at": clock(m[2]), "what": m[1], "remind": True})),
    (rf"(?:(?:set )?(?:an? |the )?alarm (?:for |at )?|wake me up (?:at )?)({CLOCK})", lambda m: ("timer", {"at": morning(m[1]), "what": "alarm"})),
    (r"(?:cancel|stop|clear|delete|remove|turn off) (?:the |my |all |all my |all the |that )*(?:timers?|alarms?|reminders?)", lambda m: ("timers", "cancel")),
    (r"how (?:much (?:time|longer)|long)(?: is| do i have)?(?: left)?(?: (?:on|in) (?:the |my )?(?:timers?|alarm))?|(?:what|which) timers.*|what's left on (?:the |my )?timer", lambda m: ("timers", "left")),
    (r"what(?: time is it|'s the time| is the time)", lambda m: ("tell", "time")),
    (r"what(?: day is it| day is today|'s the date| is the date|'s today's date)(?: today)?", lambda m: ("tell", "date")),
    (r"(?:(?:show|give me|set|put on|switch to) )?(?:the |an?(?:other)? )?(?:next|new|another|different|random) wall ?paper|change (?:the |my )?wall ?paper", lambda m: ("wallpaper", "next")),
    (r"(?:(?:show|go back to|put on) )?(?:the |my )?(?:previous|last|old) wall ?paper", lambda m: ("wallpaper", "previous")),
    (r"(?:stop|turn off) (?:the )?(?:live |animated |moving )?(?:wall ?paper|animation)", lambda m: ("wallpaper", "still")),
    (r"(?:(?:set|put on|click on|show|change|switch to|use|put|start) )?(?:the |my |an? )?(.+?) (?:live )?wall ?paper(?: on)?", lambda m: ("wallpaper", m[1])),
    (r"(?:(?:set|put|change|switch) )?(?:the |my )?wall ?paper (?:to )?(?:the |an? )?(.+)", lambda m: ("wallpaper", m[1])),
    (r"(?:stop|turn off) (?:listening|hey \w+)|go to sleep", lambda m: ("listen", False)),
    (r"never ?mind|cancel(?: that)?|forget it|nothing", lambda m: ("nothing", None)),
    (r"(?:(?:run|execute|do|initiate|start) )?order (?:66|6 6)", lambda m: ("order66", None)),     # does what the desktop_reset button does
)]
# only with Spotify connected (smc_spotify_api), otherwise these are questions for Claude. Song names keep their own words
THIS = r"(?:this|this (?:song|track|one)|the (?:current )?song|it|that song)"
SPOTIFY = [(re.compile("(?:" + p + r")\Z"), f) for p, f in (
    (rf"(?:add|save|put) {THIS} (?:to|in|into|on) (?:the |my )?(.+?) playlist", lambda m: {"action": "add", "songs": ["this"], "playlist": m[1]}),
    (r"(?:add|save|put) (?:this|the) song (?:to|in|into|on) (?:the |my )?playlist (?:called )?(.+)", lambda m: {"action": "add", "songs": ["this"], "playlist": m[1]}),
    (rf"(?:remove|delete|take) {THIS} (?:from|off|out of) (?:the |my )?(.+?) playlist", lambda m: {"action": "remove", "songs": ["this"], "playlist": m[1]}),
    (r"(?:queue|queue up)(?: the song)? (.+)|(?:add|put) (.+) (?:to|in|on) (?:the |my )?queue|play (.+) next", lambda m: {"action": "queue", "songs": [m[1] or m[2] or m[3]]}),
    (r"add (.+) to (?:the |my )?(.+?) playlist", lambda m: {"action": "add", "songs": [m[1]], "playlist": m[2]}),
    (rf"(?:like|save|heart) {THIS}|i like this song|(?:add|save) {THIS} to my (?:liked songs|likes|favorites|library)", lambda m: {"action": "like"}),
    (r"what(?:'s| is)(?: the name of)? (?:this song|this track|playing|the song|this song called|playing right now)|what song is (?:this|playing|that)|who(?:'s| is) (?:this|singing)(?: song by)?", lambda m: {"action": "now"}),
    (r"(?:play|move|switch|put) (?:the music|the song|spotify|this|it) (?:on|to|over to) (?:the |my )?(phone|computer|laptop|pc|tv)|play on (?:the |my )?(phone|computer|laptop|pc|tv)", lambda m: {"action": "move", "device": m[1] or m[2]}),
    (r"(?:shuffle|play) (?:the |my )?(.+? playlist)(?: on shuffle)?|shuffle (.+)", lambda m: {"action": "play", "q": m[1] or m[2], **({"shuffle": True} if "shuffle" in m[0] else {})}),
)]
# a name for Spotify, unless it needs judgement ("something", "my ...") or asks for more than playing
PLAY = re.compile(r"play (?:me )?(?:the (?:song|album|artist|playlist) |some |songs by |music by )?(.+?)(?: on spotify)?\Z")
NOT_PLAY = re.compile(r"\b(something|anything|similar|video|youtube|movie|game|similar to|like this|same|based on|that song)\b")
STARTS = ("pause", "stop", "play", "resume", "continue", "unpause", "start", "keep playing", "next", "skip", "go to", "go back", "previous", "last song", "set", "turn", "put",
          "volume", "music", "spotify", "louder", "quieter", "a bit", "a little", "mute", "unmute", "brightness", "screen", "monitor", "brighter", "dimmer", "darker", "make it",
          "switch", "change", "use", "timer", "remind me", "alarm", "wake me", "cancel", "clear", "how much time", "how much longer", "how long", "what time", "what day", "what's the time", "what's the date",
          "wallpaper", "order", "run", "execute", "do order", "initiate", "never mind", "nevermind", "another", "new", "random", "an", "half", "forget it", "nothing", "show", "delete", "remove", "add", "save", "queue", "cube", "cue", "q ", "like this", "i like", "heart", "shuffle", "move", "what song", "what's playing", "what is playing", "what's this song", "what is this song", "who", "take")

def scene_name(key): return key.replace("_", " ").lower()

def closest(name, names, least=0.7):
    """The one that's meant, if it's clear enough: tiny Whisper hears "koi pond" as "coy pond"."""
    flat = {re.sub(r"[^a-z0-9]", "", n.lower()): n for n in names}
    got = difflib.get_close_matches(re.sub(r"[^a-z0-9]", "", name.lower()), flat, 1, least)
    return flat[got[0]] if got else None

def parse(text, scenes=(), walls=(), spotify=False):
    """text: what was said after "hey Claude". scenes: their names in the config, walls: Snapmural's live scenes."""
    t = clean(text)
    if not t: return None
    if spotify:
        own = re.sub(r"^(cube|cue|q|kew|que) (?=\w)", "queue ", clean(text, False))      # how "queue" gets heard
        for rule, make in SPOTIFY if len(own.split()) <= 14 else ():
            if m := rule.match(own): return "spotify", make(m)
    s = re.sub(r"^(?:(?:turn on|set|start|activate|switch to|go to|put on|use|it's|time for) )?(?:the |my |to )*(.+?)(?: (?:mode|scene))?(?: on)?\Z", r"\1", t)
    for k in scenes:
        n = scene_name(k)
        if t == n or s == re.sub(r" (mode|scene)$", "", n): return "scene", k
    if re.search(r" (mode|scene)$", t) and (k := closest(s, [re.sub(r" (mode|scene)$", "", scene_name(x)) for x in scenes])):
        return "scene", next(x for x in scenes if re.sub(r" (mode|scene)$", "", scene_name(x)) == k)
    for rule, make in RULES:
        m = rule.match(t)
        if not m: continue
        got = make(m)
        if not got: continue
        what, d = got
        if what == "wallpaper" and d not in ("next", "previous", "still"):
            w = closest(d, walls)
            if not w: return None                             # "a wallpaper of mountains": Claude can look for one
            return "wallpaper", w
        if what == "timer" and not (d.get("secs") or d.get("at")): return None
        if isinstance(d, dict) and "to" in d and not 0 <= d["to"] <= 100: return None
        return got
    t = clean(text, False); m = PLAY.match(t)
    if m and len(t.split()) <= 12 and not NOT_PLAY.search(t): return "song", m[1]
    return None

def could(text, scenes=()):
    """Might still become a command when more is said."""
    t = clean(text)
    if not t or t[0].isdigit(): return True
    return any(t.startswith(s) or s.startswith(t) for s in (*STARTS, *(scene_name(k) for k in scenes)))

def hint(scenes=(), walls=()):
    """Words Whisper should expect: it spells what it has been shown."""
    s = ", ".join(scene_name(k) for k in scenes)
    return "Pause. Next song. Volume 30. Set a timer for 10 minutes. Remind me at 6 PM. Play Daft Punk. Brightness 50. Switch to speakers. Next wallpaper. Order 66. Add this song to my gym playlist." + (f" {s}." if s else "") + (" " + ", ".join(walls[:25]) + " wallpaper." if walls else "")

# ----- Snapmural -----
def snapmural(path, body=None, timeout=20):
    r = urllib.request.Request(SNAPMURAL + path, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as f: return json.loads(f.read() or b"{}")

def walls():
    """{spoken name: scene} of Snapmural's live wallpapers; empty when it isn't running."""
    try: return {s["name"].replace("-", " "): s["name"] for s in snapmural("/api/live", timeout=2).get("scenes") or []}
    except Exception as e: log.debug("snapmural: %s", e); return {}

def set_wall(what):
    if what in ("next", "previous"): return snapmural("/api/slideshow/next", {"back": what == "previous"})
    if what == "still": return snapmural("/api/live", {"enabled": False})
    if re.search(r"\.(jpe?g|png|webp|bmp)$", what, re.I):
        path = what if os.path.isabs(what) else next((i["path"] for i in snapmural("/api/wallpapers").get("images") or [] if i["name"].lower() == what.lower()), None)
        if not path: raise ValueError(f"no wallpaper called {what}")
        return snapmural("/api/apply", {"images": [path], "mode": "span"})
    return snapmural("/api/live", {"enabled": True, "scene": what.replace(" ", "-")})

# ----- doing it -----
class Quick:
    def __init__(self, b, brightness, smtc, timers=(), spotify=None):
        self.spotify, self.tell = spotify, None               # tell: an answer from another thread, drive() says it
        self.b, self.brightness, self.smtc, self.timers = b, brightness, smtc, [t for t in timers if isinstance(t, dict) and "at" in t]
        self.ring, self.walls, self.last = None, {}, None
        self.refresh()

    def refresh(self):
        """Snapmural's scene names, asked in the background."""
        def go(): self.walls = walls() or self.walls
        threading.Thread(target=go, daemon=True).start()

    def scenes(self): return self.b.cfg.get("scenes") or {}
    def parse(self, text): return parse(text, self.scenes(), self.walls, bool(self.spotify and self.spotify.connected))
    def hint(self): return hint(self.scenes(), list(self.walls))

    def run(self, cmd):
        """On the bridge's thread. Returns what was done in words; info is also said out loud."""
        what, d = cmd
        done, say = getattr(self, "_" + what)(d)
        self.last = {"what": done, "time": datetime.datetime.now().isoformat(timespec="seconds")}
        self.b.status_due = True; log.info("hey Claude, quick command: %s", done)
        if say: self.b.say_answer(say, notice=True)
        elif what != "nothing": smc_chirp.play("stop")
        else: smc_chirp.play("cancel")
        return done

    def _later(self, name, fn):
        def go():
            try:
                if fn() is False: raise RuntimeError("it didn't work")
            except Exception as e:
                log.warning("quick command, %s: %s", name, e)
                if type(e).__name__ == "SpotifyError": self.tell = str(e)       # says what's wrong in plain words
                else: self.fail = name
        self.fail = None
        threading.Thread(target=go, daemon=True, name="quick-command").start()
    fail = None                                               # what went wrong on another thread: drive() says it

    def _nothing(self, d): return "never mind", None
    def _order66(self, d):
        """"Order 66": the desktop_reset button without its second press. It only runs as a whole sentence."""
        a = next((a for a in self.b.cfg.get("buttons", {}).values() if a.get("action") == "desktop_reset"), None)
        if not a: return "order 66: no button does desktop_reset", "No button is set up to close the desktop."
        self.b.desk_reset.run(int(a.get("desktop", 1)), float(a.get("force_after", 2)), bool(a.get("dry")))
        return f"order 66: closing desktop {int(a.get('desktop', 1))}", None
    def _listen(self, on): self.b.set_wake(on); return "stopped listening", None
    def _music(self, key): self._later("the music", lambda: self.smtc.command("Spotify.exe", key)); return f"music: {key}", None
    def _song(self, name):
        import smc_ask
        if self.spotify and self.spotify.connected:
            self._later("playing " + name, lambda: self.spotify.play(name)); return f"play {name}", None
        self._later("playing " + name, lambda: smc_spotify.play(name, smc_ask.Windows(None).type)); return f"play {name}", None
    def _spotify(self, d):
        def go():
            r = self.spotify.do(d); a = d["action"]
            if a == "add": self.tell = f"Added to {r['playlist']}." if r["added"] and d["songs"] == ["this"] else f"Added {r['added'][0]} to {r['playlist']}." if r["added"] else f"That's already in {r['playlist']}."
            elif a == "remove": self.tell = f"Removed from {r['playlist']}." if r["removed"] else f"That isn't in {r['playlist']}."
            elif a == "queue": self.tell = f"Next up, {r['queued'][0]}."
            elif a == "now": s = r["song"]; self.tell = f"{s['name']}" + (f" by {' and '.join(s['artists'])}." if s.get("artists") else ".") if s else "Nothing is playing."
            elif a == "like": self.tell = "Saved to your liked songs."
        self._later("Spotify", go)
        return "spotify: " + " ".join(str(x) for x in (d["action"], d.get("q") or ", ".join(d.get("songs") or []), d.get("playlist") or d.get("device") or "") if x), None
    def _tell(self, what):
        n = datetime.datetime.now()
        return what, f"It's {at_words(n.timestamp())}." if what == "time" else f"It's {n:%A}, {n:%B} {n.day}."

    def _ents(self, of):
        self.b.end_preview()
        return self.b.resolve_target("Spotify.exe" if of == "music" else "master")
    def _volume(self, d):
        v = None
        for e in self._ents(d.get("of")):
            now = self.b.ent_get(e)
            v = d["to"] / 100 if "to" in d else max(0.0, min(1.0, (now or 0) + d["by"] / 100))
            e.vol, e.touched = v, True; self.b.ent_apply(e)
            if v and self.b.ent_mute_get(e): self.b.ent_mute_set(e, False)
        self.b.sync_leds()
        if v is None: return "volume: nothing to change", "Spotify isn't open." if d.get("of") else "I couldn't find the output."
        return f"{'music ' if d.get('of') else ''}volume {v:.0%}", None
    def _mute(self, on):
        for e in self._ents(None): self.b.ent_mute_set(e, on)
        self.b.sync_leds(); return "muted" if on else "unmuted", None

    def _brightness(self, d):
        pct = self.brightness.pct
        if isinstance(d.get("to"), list): want = {i + 1: v for i, v in enumerate(d["to"]) if isinstance(v, (int, float))}
        else: want = {n: d["to"] if "to" in d else p + d["by"] for n, p in pct.items() if d.get("monitor") in (None, n)}
        for n, v in want.items():
            if n in pct and round(v) != pct[n]: self.brightness.step(max(0, min(100, round(v))) - pct[n], [n])
        return "brightness " + (str(d["to"]) if "to" in d else f"{d['by']:+d}"), None if pct else "I can't reach the screens' brightness."

    def _output(self, name):
        b = self.b
        turn = next((a.get("devices") for a in b.cfg.get("buttons", {}).values() if a.get("action") == "output_cycle" and a.get("devices")), None)
        if name == "next": return f"output: {b.cycle_output(turn)}", None
        every = b.output_names(); mine = [n for n in b.output_names(turn) if n in every] + every
        part = "head" if name.startswith("head") else "realtek" if "laptop" in name else r"display audio|dell" if "monitor" in name else "speaker"
        hit = next((n for n in mine if n == name), None) or next((n for n in mine if re.search(part, n, re.I)), None) if part != "speaker" or name.startswith("speaker") else next((n for n in mine if name.lower() in n.lower()), None)
        if not hit: return f"output {name}: not connected", f"I can't find the {name}."
        if b.current_output() != hit: b.set_output(hit)
        return f"output: {hit}", None

    def _wallpaper(self, what):
        self._later("the wallpaper", lambda: set_wall(what)); return f"wallpaper: {what}", None

    def _scene(self, key):
        s = self.scenes().get(key) or {}; todo = []
        if s.get("output"): todo.append(self._output(str(s["output"]))[0])
        if s.get("brightness") is not None: todo.append(self._brightness({"to": s["brightness"]})[0])
        if s.get("volume") is not None: todo.append(self._volume({"to": s["volume"]})[0])
        if s.get("music_volume") is not None: todo.append(self._volume({"of": "music", "to": s["music_volume"]})[0])
        if s.get("wallpaper"): todo.append(self._wallpaper(str(s["wallpaper"]))[0])
        if s.get("song"): todo.append(self._song(str(s["song"]))[0])
        elif s.get("music") in ("play", "pause"): todo.append(self._music(s["music"])[0])
        return f"{scene_name(key)} ({', '.join(todo) or 'empty'})", s.get("say") or (None if todo else f"{scene_name(key)} has nothing in it yet.")

    def snapshot(self):
        """What's set now, to start a scene from."""
        pct = self.brightness.pct; v = list(pct.values()); out = self.b.current_output(ask=False); e = self.b.resolve_target("master")
        got = {"brightness": None if not v else v[0] if len(set(v)) == 1 else [pct.get(i + 1, "") for i in range(max(pct))], "output": out, "volume": round((self.b.ent_get(e[0]) or 0) * 100) if e else None}
        return {k: x for k, x in got.items() if x is not None}

    # ----- timers and reminders -----
    def _timer(self, d):
        at = d.get("at") or time.time() + d["secs"]; what = me_to_you(d.get("what") or "")
        self.timers.append({"id": int(time.time() * 1000), "at": at, "secs": d.get("secs"), "what": what, "remind": bool(d.get("remind"))})
        self.timers.sort(key=lambda t: t["at"]); self.b.state_dirty = True
        when = f"at {at_words(at)}" if d.get("at") else f"in {spoken(d['secs'])}"
        if d.get("remind"): return f"reminder {when}", f"Okay, I'll remind you {when}: {what}."
        if what == "alarm": return f"alarm {when}", f"Alarm set for {at_words(at)}."
        return f"timer {spoken(d['secs'])}", f"{spoken(d['secs'])}{', ' + what if what else ''}, starting now."

    def _timers(self, what):
        if what == "cancel":
            n, self.timers, self.ring = len(self.timers), [], None; self.b.state_dirty = True
            return f"cancelled {n} timers", "There's no timer running." if not n else "Timer cancelled." if n == 1 else f"All {n} cancelled."
        if not self.timers: return "timers: none", "There's no timer running."
        left = [f"{spoken(max(1, t['at'] - time.time()))} left" + (f" for {t['what']}" if t["what"] else "") if t.get("secs") else f"{t['what']} at {at_words(t['at'])}" for t in self.timers[:4]]
        return "time left", ", and ".join(left) + "."

    def cancel(self, ident):
        self.timers = [t for t in self.timers if t["id"] != ident]; self.b.state_dirty = self.b.status_due = True

    def quiet(self):
        """Something was pressed or said: a timer that went off doesn't repeat."""
        self.ring = None

    def drive(self, busy):
        """Every tick, on the bridge's thread. busy: Claude is talking or a question is being asked."""
        now = time.time()
        if self.fail and not busy: name, self.fail = self.fail, None; self.b.say_answer(f"Sorry, {name} didn't work.", notice=True)
        if self.tell and not busy: text, self.tell = self.tell, None; self.b.say_answer(text, notice=True)
        r = self.ring
        if r and now >= r["t"] and not busy:                  # a chime, then the words; once more after 15 s
            if r["chime"]: r["chime"], r["t"] = False, now + 1.4; smc_chirp.play("timer"); return
            self.b.say_answer(r["text"], notice=True)
            r["left"] -= 1; r["chime"], r["t"] = True, now + 15
            if not r["left"]: self.ring = None
        if self.timers and now >= self.timers[0]["at"] and not busy and not self.ring:
            t = self.timers.pop(0); self.b.state_dirty = self.b.status_due = True
            late = f" It was for {at_words(t['at'])}." if now - t["at"] > 90 else ""
            text = f"Reminder: {t['what']}." if t["remind"] else f"It's {at_words(now)}, your alarm." if t["what"] == "alarm" else f"Your {spoken(t['secs'])} timer{' for ' + t['what'] if t['what'] else ''} is done."
            log.info("timer went off%s", " late" if late else "")
            self.ring = {"t": now, "text": text + late, "chime": True, "left": 2}
