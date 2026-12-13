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
SPEAK = "[Asked with the speak button: also say your answer out loud with the SMC Mixer connector's speak tool.]"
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
    def recent_chats(self): return recent_chats()

    def type(self, text):
        from pynput.keyboard import Controller
        Controller().type(text)
        time.sleep(0.3)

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
        self.mics, self.used = [], {}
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

    def __init__(self, desk):
        self.desk, self.state, self.state_t, self.note = desk, "off", 0.0, None
        self.up, self.cancelled, self.thread = threading.Event(), False, None
        self.chat = None                                     # {"id", "title"} of the chat app = "same" keeps using
        self.sent_new = None                                 # when the question that started that chat was sent
        self.on_chat = lambda: None                          # called when self.chat changes

    def new_chat(self):
        self.chat = self.sent_new = None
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

    def press(self, note, a):
        if self.busy(): return False
        self.up.clear(); self.cancelled, self.note = False, note
        self._set("opening")
        self.thread = threading.Thread(target=self._run, args=(dict(a),), daemon=True)
        self.thread.start()
        return True

    def release(self): self.up.set()

    def cancel(self):
        """The mixer went away mid-question: stop listening and send nothing."""
        if self.busy(): self.cancelled = True; self.up.set()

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
        if why: log.info("ask claude: nothing sent (%s)", why)
        self._set("failed" if why else "off")

    def _ask(self, a):
        d = self.desk
        app, starts = a.get("app", "same"), False
        if app == "same":
            self.learn_chat()
            if self.chat: url = "claude://claude.ai/chat/" + self.chat["id"]
            # just started and not in the app's list yet: the list is written when you leave a chat, so it's still open
            elif self.sent_new and time.time() - self.sent_new < 3600: url = None
            else: url, starts = URLS["chat"], True
        else: url = URLS[app]
        keys = [vk(k) for k in str(a.get("keys", "ctrl+d")).split("+")]
        d.begin()
        if d.mic_open(): return "Claude is already listening"
        if url: d.open(url)
        def front():
            return d.claude_in_front() or (d.bring_claude() and d.claude_in_front())
        if not self._until(front, self.OPEN_WAIT, True):
            return "let go before Claude opened" if self.up.is_set() else "couldn't bring Claude to the front"
        if url: self.up.wait(float(a.get("open_delay", 0.7)))             # the new chat's box needs a moment
        for _ in range(self.TRIES):
            if self.up.is_set(): return "let go before Claude was listening"
            if not front(): continue
            heard, t0 = False, time.time()
            try:
                for k in keys: d.key(k, True)
                heard = self._until(d.mic_open, self.MIC_WAIT, True)
                if heard:
                    self._set("listening"); log.info("ask claude: listening")
                    end = time.time() + self.MAX_HOLD
                    while not self.up.wait(0.1) and time.time() < end: d.mic_open()      # keeps the peak level
                # under 0.5 s the app reads it as a tap and would keep listening
                time.sleep(max(0.0, 0.7 - (time.time() - t0)))
            finally:
                for k in reversed(keys): d.key(k, False)
            if heard: break
        else:
            return "Claude didn't turn the microphone on"
        self._set("sending")
        log.info("ask claude: let go after %.1f s (%s)", time.time() - t0, d.heard())
        if not self._until(lambda: not d.mic_open(), 3.0):                # hold to record is off in the app: tap to stop
            if not d.claude_in_front(): return "still listening, but Claude isn't in front"
            for k in keys: d.key(k, True)
            for k in reversed(keys): d.key(k, False)
            self._until(lambda: not d.mic_open(), 3.0)
        if self.cancelled: return "the mixer disconnected"
        time.sleep(float(a.get("send_delay", 1.5)))                       # the last words are still being transcribed
        if not d.claude_in_front(): return "Claude isn't in front any more, the text is in its box"
        intro = app == "same" and (starts or (self.chat and not self.chat.get("intro")))      # once per chat
        extra = [t for t, on in ((INTRO, intro), (SPEAK, a.get("speak"))) if on]
        if extra:
            d.type(" " + " ".join(extra))
            if not d.claude_in_front(): return "Claude isn't in front any more, the text is in its box"
        d.key(VK["enter"], True); d.key(VK["enter"], False)
        if intro and self.chat: self.chat["intro"] = True; self.on_chat()
        if starts: self.sent_new = time.time()
        log.info("ask claude: sent")
        return None
