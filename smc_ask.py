"""Hold-to-talk button for the Claude desktop app (button action "ask_claude").

Hold: opens a new chat in the app and holds its dictation shortcut (Ctrl+D) down. Let go: the shortcut is released,
which stops the dictation, and Enter sends what was heard. The app does the listening and the transcribing.

The app treats the shortcut as hold-to-talk when it's held for 0.5 s or more, and as start/stop when tapped.
The app's recording session in Windows' mixer tells us whether Claude is really listening: nothing is sent unless it
was. (Windows' microphone privacy list has no start/stop times for the Claude app, so that can't be used.) Keys are only pressed while a Claude window is in front (Ctrl+D is "bookmark" in Chrome).
"""
import ctypes, glob, json, logging, os, re, threading, time
from ctypes import wintypes

log = logging.getLogger()
user32 = ctypes.windll.user32
URLS = {"chat": "claude://claude.ai/new?surface=chat", "code": "claude://code/new", "current": None}
# Typed after the dictated question. No underscores or asterisks: the message box would turn them into formatting.
INTRO = ("[About this chat: I ask these questions out loud with a button on my SMC Mixer, so expect dictation mistakes. "
         "The SMC Mixer connector's voice help tool explains it.]")
SPEAK = "[Asked %s%s: also say your answer out loud with the SMC Mixer connector's speak tool.]"
HEADPHONES = re.compile(r"head(phone|set)|earbud", re.I)

def mic_words(name):
    """A microphone's Windows name in plain words (names from the wave API are cut at 31 characters)."""
    if HEADPHONES.search(name): return "my headphones' microphone"
    if re.match(r"microphone array|internal mic", name, re.I): return "my laptop's built-in microphone"
    part = re.sub(r"[^\w .+-]|_", " ", (re.search(r"\((?:\d+- )?([^)]*)", name) or [name, name])[1])
    return "the " + " ".join(part.split()) + " microphone"

def heard_through(shares):
    """', heard through ...' for the note after a question, from {microphone: share of the time}. A second one is
    named from a fifth of the time on. Empty when unknown."""
    top = sorted(((s, n) for n, s in shares.items() if s > 0), reverse=True)
    if not top: return ""
    if len(top) > 1 and top[1][0] >= 0.2: return f", heard mostly through {mic_words(top[0][1])} and partly through {mic_words(top[1][1])}"
    return ", heard through " + mic_words(top[0][1])

def device_part(name):
    """'Headphones (2- WH-1000XM4)' -> 'wh-1000xm4': what a device's output and its microphone have in common."""
    m = re.search(r"\((.+)\)\s*$", name or "")
    return re.sub(r"^\d+- ", "", m.group(1)).lower() if m else ""

def headset_mic(output, mics):
    """The microphone (id) built into the headphones the sound is on, from mics {id: name}. None on speakers."""
    part = device_part(output)
    if not part or not HEADPHONES.search(output): return None
    return next((i for i, n in mics.items() if device_part(n) == part), None)

CHAT_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
RECENTS = r"%LOCALAPPDATA%\Claude-Data\claude_*\Session Storage\*.log"

def recent_chats():
    """[(id, title, unix time)] from the app's own list of recently opened chats. The app has no other way to say
    which chat it just made. Empty if a later version keeps the list somewhere else."""
    out = {}
    for p in glob.glob(os.path.expandvars(RECENTS)):
        try:
            with open(p, "rb") as f: text = f.read().replace(b"\0", b"").decode("utf-8", "replace")
        except OSError: continue
        for m in re.finditer(r'\{"key":"chat:[^{}]*\}', text):
            try:
                c = json.loads(m.group(0)); cid = c["key"][5:]
                if CHAT_ID.fullmatch(cid): out[(cid, c["at"])] = (cid, c.get("title") or "", c["at"] / 1000)
            except (ValueError, KeyError, TypeError): pass
    return list(out.values())
VK = {"ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "enter": 0x0D, "space": 0x20,
      **{f"f{i}": 0x6F + i for i in range(1, 13)}}

def vk(name):
    name = name.strip().lower()
    if name in VK: return VK[name]
    if len(name) == 1 and name.isalnum(): return ord(name.upper())
    raise ValueError(f"unknown key {name!r}")

class Windows:
    """Everything that touches the real desktop, so the checks can swap it out."""
    FLOW, EXE = 1, "claude.exe"                             # 1 = capture devices
    def __init__(self, pid_exe): self.pid_exe, self.mics, self.used = pid_exe, [], {}

    def open(self, url): os.startfile(url)

    # ----- the headphones' own microphone, for asking away from the laptop -----
    mix = None                                               # smc_mics.AllMics while it listens through every microphone
    shares = {}                                              # {microphone: share of the time} of the latest question
    swapped = None                                           # {"to": mic id, "was": {role: mic id}} while it's in use
    on_mic = staticmethod(lambda: None)                      # called when swapped changes

    def _default_mics(self):
        from pycaw.pycaw import AudioUtilities
        en = AudioUtilities.GetDeviceEnumerator()
        return {r: en.GetDefaultAudioEndpoint(1, r).GetId() for r in (0, 1, 2)}

    def _set_mic(self, mic, roles):
        from pycaw.pycaw import AudioUtilities
        from pycaw.constants import ERole
        AudioUtilities.SetDefaultDevice(mic, roles=[ERole(r) for r in roles])

    def _swap_mic(self, mic):
        """Make mic Windows' default one, remembering the normal one. False when it already is."""
        self.mic_back()                                      # never take a borrowed microphone for the normal one
        was = {r: i for r, i in self._default_mics().items() if i != mic}
        if not was: return False
        self.swapped = {"to": mic, "was": was}; self.on_mic()
        self._set_mic(mic, list(was))
        return True

    quiet = 0.0                                              # s of silence that ended a hands-free question: nothing left to wait for
    given = None                                             # hands-free: smc_follow's microphones, already listening

    def go_live(self):
        if self.mix: self.mix.go()

    def use_all_mics(self):
        """Listen through every microphone and give Claude the one that hears best. Needs VB-CABLE; False without it."""
        mix = None
        try:
            import smc_mics
            if not smc_mics.installed(): return False
            from pycaw.pycaw import AudioUtilities
            cable = next(d.id for d in AudioUtilities.GetAllDevices(data_flow=1, device_state=1) if smc_mics.CABLE_OUT.search(d.FriendlyName))
            out = AudioUtilities.GetSpeakers().FriendlyName
            part = device_part(out) if HEADPHONES.search(out) else ""
            # sound on the speakers: connected headphones are still favoured, for asking from across the room
            given, self.given = self.given, None
            mix = smc_mics.AllMics(prefer=re.escape(part) if part else HEADPHONES.pattern, hold=not part, **({"given": given} if given else {}))
            self._swap_mic(cable)
            self.mix = mix
            log.info("ask claude: listening through %s", ", ".join(mix.mics))
            return True
        except Exception as e:
            log.warning("ask claude, listening through every microphone: %s", e)
            if mix: mix.stop()
            return False

    def end_sound(self):
        """The button was let go. The microphones' sound arrives a little late, so let the last words through first."""
        if self.mix: self.mix.cut(); time.sleep(max(type(self.mix).TAIL, self.mix.TAIL - max(0.0, self.quiet - 0.5)))

    def stop_mics(self):
        mix, self.mix = self.mix, None
        if mix: mix.stop(); self.shares = mix.shares(); log.info("ask claude: heard through %s", mix.summary()); log.info("ask claude: your voice: %s", mix.loudness())

    def heard_by(self):
        """{microphone: share} for this question. Without smc_mics it's the one Claude recorded from."""
        return self.shares or ({max(self.used, key=self.used.get): 1.0} if self.used else {})

    def use_headset_mic(self):
        """Sound on headphones that have a microphone: make it Windows' default one for this question, which is what
        the Claude app records from."""
        from pycaw.pycaw import AudioUtilities
        try:
            out = AudioUtilities.GetSpeakers()
            mics = {d.id: d.FriendlyName for d in AudioUtilities.GetAllDevices(data_flow=1, device_state=1)}
            mic = headset_mic(out.FriendlyName, mics)
            if not mic: return
            if self._swap_mic(mic): log.info("ask claude: using the microphone of %s", mics[mic])
        except Exception as e: log.warning("ask claude, switching to the headphones' microphone: %s", e)

    def mic_back(self):
        """Put the normal microphone back, unless another one was chosen meanwhile."""
        self.stop_mics()
        sw = self.swapped
        if not sw: return
        try:
            now = self._default_mics()
            for r, i in sw["was"].items():
                if now.get(int(r)) == sw["to"]: self._set_mic(i, [int(r)])
        except Exception as e: log.warning("ask claude, putting the microphone back: %s", e)
        self.swapped = None; self.on_mic()

    def mic_live(self):
        """A Bluetooth microphone is 'recording' most of a second before any sound arrives: wait for the sound."""
        if self.mix: return self.mix.live()
        return not self.swapped or (self.mic_open() and any(self.used.values()))
    def recent_chats(self): return recent_chats()

    def type(self, text):
        """A few letters at a time, and only while Claude is in front: a click on another window used to send the rest
        there, where single letters can be shortcuts (Dec 13 2026: a video in Chrome started and stopped)."""
        for i in range(0, len(text), 4):
            if not self._hold_front(): log.info("ask claude: stopped typing, Claude isn't in front any more"); return
            self._letters(text[i:i + 4]); time.sleep(0.01)
        time.sleep(0.3)

    def _letters(self, text):
        from pynput.keyboard import Controller
        self.kb = getattr(self, "kb", None) or Controller()
        self.kb.type(text)

    def _hold_front(self, secs=5.0):
        """Claude is in front, if needed after bringing it back. Its box needs a moment to get the focus too."""
        if self.claude_in_front(): return True
        end = time.time() + secs
        while time.time() < end:
            self.bring_claude(); time.sleep(0.1)
            if self.claude_in_front(): log.info("ask claude: brought Claude back while typing"); time.sleep(0.15); return True
        return False

    def clear(self):
        """Empty Claude's message box (Ctrl+Z in the box brings the text back)."""
        for code, down in ((0x11, True), (0x41, True), (0x41, False), (0x11, False), (0x08, True), (0x08, False)):
            self.key(code, down); time.sleep(0.02)

    def add_on(self):
        """Cursor to the end of Claude's message box, and a space before what's said next."""
        self.key(0x11, True); self.key(0x23, True); self.key(0x23, False); self.key(0x11, False)
        self.type(" ")

    def _exe(self, hwnd):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        return self.pid_exe(pid.value)

    def claude_in_front(self):
        h = user32.GetForegroundWindow()
        return bool(h) and self._exe(h) == "claude.exe"

    def bring_claude(self):
        """Put the app's main window in front. False while it has no window yet."""
        found = []
        def cb(hwnd, _):
            if user32.IsWindowVisible(wintypes.HWND(hwnd)) and self._exe(hwnd) == "claude.exe":
                title, cls = ctypes.create_unicode_buffer(200), ctypes.create_unicode_buffer(60)
                user32.GetWindowTextW(wintypes.HWND(hwnd), title, 200)
                user32.GetClassNameW(wintypes.HWND(hwnd), cls, 60)
                if title.value and cls.value.startswith("Chrome_WidgetWin"): found.append(hwnd)
            return True
        user32.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(cb), 0)
        if not found: return False
        h = wintypes.HWND(found[0])
        if user32.IsIconic(h): user32.ShowWindow(h, 9)
        user32.keybd_event(0, 0, 0, 0)                   # Windows only lets the process with the latest input take focus
        user32.SetForegroundWindow(h)
        return True

    def begin(self):
        """Once per question, on its thread: look up the microphones."""
        from pycaw.pycaw import AudioUtilities, IAudioSessionManager2
        from pycaw.api.endpointvolume import IAudioMeterInformation
        from comtypes import CLSCTX_ALL, CoInitializeEx
        try: CoInitializeEx(0)
        except OSError: pass
        self.mics, self.used, self.shares = [], {}, {}
        col = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(self.FLOW, 1)      # active ones only
        for i in range(col.GetCount()):
            dev = col.Item(i)
            try:
                self.mics.append((AudioUtilities.CreateDevice(dev).FriendlyName,
                                  dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2),
                                  dev.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None).QueryInterface(IAudioMeterInformation)))
            except Exception as e: log.warning("ask claude, microphone %d: %s", i, e)

    def mic_open(self):
        """True while the Claude app is recording from any microphone. Also notes which one and how loud it got."""
        from pycaw.pycaw import IAudioSessionControl2
        live = False
        for name, mgr, meter in self.mics:
            try:
                ss = mgr.GetSessionEnumerator()
                for i in range(ss.GetCount()):
                    s = ss.GetSession(i).QueryInterface(IAudioSessionControl2)
                    if s.GetState() == 1 and self.pid_exe(s.GetProcessId()) == self.EXE:
                        live = True
                        self.used[name] = max(self.used.get(name, 0.0), meter.GetPeakValue())
            except Exception: pass                           # unplugged meanwhile
        return live

    def heard(self):
        return ", ".join(f"{n}, peak {p:.0%}" for n, p in self.used.items()) or "no microphone"

    def key(self, code, down):
        user32.keybd_event(code, user32.MapVirtualKeyW(code, 0), 0 if down else 2, 0)

class AskClaude:
    """One question at a time, on its own thread. state: off | opening | listening | sending | failed."""
    MIC_WAIT, TRIES, OPEN_WAIT, MAX_HOLD = 2.5, 4, 15.0, 300.0
    BACK_WAIT = 5.0                                          # s to keep trying to get Claude back in front before sending
    TAP, SETTLE = 0.5, 1.0                                   # s: a shorter second press is a tap; least time for the text to land before recording on

    def __init__(self, desk):
        self.desk, self.state, self.state_t, self.note = desk, "off", 0.0, None
        self.up, self.cancelled, self.thread = threading.Event(), False, None
        self.chat = None                                     # {"id", "title"} of the chat app = "same" keeps using
        self.sent_new = None                                 # when the question that started that chat was sent
        self.on_chat = lambda: None                          # called when self.chat changes
        self.sent_t = 0.0                                    # when Enter was last pressed on a question
        self.lock, self.let_go, self.dropped, self.gone = threading.Lock(), False, False, False     # see again()
        self.held_t, self.more, self.lingers = None, False, 0      # when it was pressed again; held long enough: record on
        self.free, self.turn = False, 0                      # hands-free question; see press()
        self.linger = 0.0                                    # s it keeps listening after the button is let go
        self.follow_code = False                             # the last question went to a new Claude Code session:
                                                             # app = "same" carries on there (whatever the app shows)

    def new_chat(self):
        self.chat = self.sent_new = None
        self.follow_code = False
        self.on_chat()

    def learn_chat(self):
        """Find the chat the last question started: the app stamps it within a second or so of the send."""
        if self.chat or not self.sent_new: return
        near = [(abs(t - self.sent_new), cid, title) for cid, title, t in self.desk.recent_chats() if -2 <= t - self.sent_new <= 20]
        if near:
            _, cid, title = min(near)
            self.chat, self.sent_new = {"id": cid, "title": title, "intro": True}, None
            log.info("ask claude: questions now go to the chat %r", title or cid)
            self.on_chat()

    def busy(self): return bool(self.thread and self.thread.is_alive())

    def press(self, note, a, given=None):
        """given: hands-free, with microphones that already heard the first words. It ends with finish(); pressing the
        button meanwhile works like pressing it again: a tap cancels, holding keeps it going until let go."""
        if self.busy(): return False
        self.free = given is not None
        self.up.clear(); self.cancelled, self.note = False, note
        self.let_go = self.dropped = self.gone = self.more = False; self.held_t = None
        self.linger = max(0.0, min(5.0, float(a.get("release_delay", 0.6))))
        self.desk.quiet = 0.0
        if self.free: self.desk.given, self.let_go = given, True
        self.lingers += 1; self.turn = self.lingers
        self._set("opening")
        self.thread = threading.Thread(target=self._run, args=(dict(a),), daemon=True)
        self.thread.start()
        return True

    def release(self):
        """The button was let go. People let go on their last word, so it keeps listening a moment longer.
        True when this was the tap that cancels the question."""
        with self.lock:
            held, self.held_t, self.let_go = self.held_t, None, True
            if held is not None and time.time() - held < self.TAP and not self.gone: self.dropped = True
            elif held is not None and self.up.is_set(): self.more = True; return False       # _pause picks it up
            self.lingers += 1; mine = self.lingers
        if self.dropped: self.up.set(); return held is not None
        if self.state != "listening" or not self.linger: self.up.set(); return False
        def end():
            if self.lingers == mine: self.up.set()           # not pressed again, and not a later question's
        t = threading.Timer(self.linger, end); t.daemon = True; t.start()
        return False

    def hands_free(self):
        """True while a hands-free question records and the button hasn't taken over."""
        return self.free and self.busy() and not self.up.is_set() and self.lingers == self.turn

    def finish(self, quiet=0.0):
        if self.hands_free(): self.desk.quiet = quiet; self.up.set()

    def again(self):
        """The same button went down again before the question was sent: a tap cancels it, holding it records on,
        after what's already in the box. False when it's too late."""
        with self.lock:
            if not self.busy() or not self.let_go or self.gone or self.dropped: return False
            self.held_t, self.let_go = time.time(), False
            self.lingers += 1                                # still listening: just keep going
        return True

    def cancel(self):
        """The mixer went away mid-question: stop listening and send nothing."""
        if self.busy(): self.cancelled, self.held_t = True, None; self.up.set()

    def led(self):
        dt = time.time() - self.state_t
        if self.state == "listening": return True
        if self.state in ("opening", "sending"): return int(dt / 0.15) % 2 == 0
        if self.state == "failed":
            if dt < 1.5: return dt < 1.2
            self.state = "off"
        return False

    def _set(self, s): self.state, self.state_t = s, time.time()

    def _until(self, cond, secs, stop_on_release=False):
        end = time.time() + secs
        while time.time() < end:
            if cond(): return True
            if stop_on_release and self.up.is_set(): return False
            time.sleep(0.03)
        return False

    def _run(self, a):
        try: why = self._ask(a)
        except Exception as e:
            log.exception("ask claude: %s", e); why = str(e)
        finally: self.desk.mic_back()
        if why: log.info("ask claude: nothing sent (%s)", why)
        self._set("failed" if why else "off")

    def _ask(self, a):
        d = self.desk
        app, starts = a.get("app", "same"), False
        if app == "same":
            self.learn_chat()
            # "same" = carry on the last conversation. After a Claude Code question that's the session the app is
            # showing (its id can't be reopened by link), otherwise the remembered chat.
            if self.follow_code: url = None
            elif self.chat: url = "claude://claude.ai/chat/" + self.chat["id"]
            # just started and not in the app's list yet: the list is written when you leave a chat, so it's still open
            elif self.sent_new and time.time() - self.sent_new < 3600: url = None
            else: url, starts = URLS["chat"], True
        else: url = URLS[app]
        keys = [vk(k) for k in str(a.get("keys", "ctrl+d")).split("+")]
        def mics():
            d.begin()
            if d.mic_open(): return "Claude is already listening"
            if a.get("all_mics", True) is not False and d.use_all_mics(): pass
            elif a.get("headset_mic", True) is not False: d.use_headset_mic()
        why = mics()
        if why: return why
        if url: d.open(url)
        def front():
            return d.claude_in_front() or (d.bring_claude() and d.claude_in_front())
        def back():
            # Windows needs up to 0.1 s to switch and reports no window at all meanwhile, so one check always failed
            # (Dec 13 2026: the question stayed in the box).
            if d.claude_in_front(): return True
            if not self._until(front, self.BACK_WAIT): return False
            log.info("ask claude: brought Claude back to the front"); time.sleep(0.15)        # its box needs the focus too
            return True
        if not self._until(front, self.OPEN_WAIT, True):
            return "let go before Claude opened" if self.up.is_set() else "couldn't bring Claude to the front"
        if url: self.up.wait(float(a.get("open_delay", 0.7)))             # the new chat's box needs a moment
        why = self._record(keys, back)
        while not why:
            if not self._pause(float(a.get("send_delay", 1.5))): break    # the last words are still being transcribed
            if not back(): return "couldn't bring Claude to the front, the text is in its box"
            log.info("ask claude: held again, recording on")
            self._set("opening")
            d.add_on()                                                    # carry on after what's already in the box
            why = mics() or self._record(keys, back)
            if why and self.up.is_set() and not self.cancelled: why = None         # let go too soon: send what there is
        if why: return why
        if self.cancelled: return "the mixer disconnected"
        # Something else took the focus while the last words were transcribed (a click on another monitor): bring
        # Claude back rather than leave the question unsent in its box.
        if not back(): return "Claude isn't in front any more, the text is in its box"
        if self.dropped: d.clear(); return "cancelled with the button"
        intro = app == "same" and not self.follow_code and (starts or (self.chat and not self.chat.get("intro")))      # once per chat
        extra = [t for t, on in ((INTRO, intro), (SPEAK % (a.get("how", "hands-free, right after your last spoken answer") if self.free else "with the speak button", heard_through(d.heard_by())), a.get("speak"))) if on]
        if extra:
            d.type(" " + " ".join(extra))
            if not back(): return "Claude isn't in front any more, the text is in its box"
        while self.held_t is not None and time.time() - self.held_t < self.TAP: time.sleep(0.02)     # a tap still cancels it
        with self.lock:
            if not self.dropped: self.gone, self.sent_t = True, time.time()
        if self.dropped: d.clear(); return "cancelled with the button"
        d.key(VK["enter"], True); d.key(VK["enter"], False)
        if intro and self.chat: self.chat["intro"] = True; self.on_chat()
        if starts: self.sent_new = time.time()
        # the next "same" question follows this one: into the new Code session, the new chat, or the same chat
        if app == "code": self.follow_code = True; self.on_chat()        # saved, so a bridge restart keeps it
        elif app == "chat":
            self.follow_code, self.chat, self.sent_new = False, None, time.time()   # learn_chat finds it later
            self.on_chat()
        log.info("ask claude: sent")
        return None

    def _pause(self, delay):
        """Between the recording and sending it. True when the button is held again: record on."""
        t0 = time.time()
        while True:
            now, held = time.time(), self.held_t
            if self.cancelled: return False
            if not self.dropped and now - t0 >= min(self.SETTLE, delay):
                with self.lock:
                    if self.held_t is not None and now - self.held_t >= self.TAP:
                        self.held_t = None; self.more = False; self.up.clear(); return True
            if self.more: self.more = False; t0 = now        # let go before recording could start: just wait afresh
            if held is None and now - t0 >= delay: return False
            time.sleep(0.02)

    def _record(self, keys, front):
        """Start the dictation, wait for the button to be let go, stop it. Returns what went wrong, or None.
        The shortcut is only tapped (a short press starts it, another stops it): held down for the whole question, Ctrl
        stayed pressed for the computer too, so scrolling zoomed and typing ran shortcuts (Dec 13 2026)."""
        d = self.desk
        def tap():
            try:
                for k in keys: d.key(k, True)
            finally:
                for k in reversed(keys): d.key(k, False)
        for _ in range(self.TRIES):
            if self.up.is_set(): return "let go before Claude was listening"
            if not front(): continue
            t0 = time.time(); tap()
            if not self._until(d.mic_open, self.MIC_WAIT, True):
                if d.mic_open() and front(): tap()                # it opened after all: don't leave it on
                continue
            d.go_live()
            self._until(d.mic_live, 2.5, True)
            self._set("listening"); log.info("ask claude: listening")
            end = time.time() + self.MAX_HOLD
            while not self.up.wait(0.1) and time.time() < end: d.mic_open()      # keeps the peak level
            d.end_sound()
            time.sleep(max(0.0, 0.7 - (time.time() - t0)))        # not so soon that the app misses the second tap
            break
        else:
            return "Claude didn't turn the microphone on"
        self._set("sending")
        log.info("ask claude: let go after %.1f s (%s)", time.time() - t0, d.heard())
        if d.mic_open():
            if not front(): return "still listening, but Claude isn't in front"
            tap()
            self._until(lambda: not d.mic_open(), 3.0)
        d.stop_mics()
        return "the mixer disconnected" if self.cancelled else None

