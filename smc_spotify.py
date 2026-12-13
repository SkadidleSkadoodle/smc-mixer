"""Play something in the Spotify app by name, without its web API: opens the app's own quick search (Ctrl+K), types the
name and plays the top result (Shift+Enter). Links (spotify:track:...) only open the page, they don't start it.

    py -3.12 smc_spotify.py one more time daft punk
"""
import ctypes, logging, os, sys, threading, time
from ctypes import wintypes

log, user32 = logging.getLogger(), ctypes.WinDLL("user32")
lock = threading.Lock()
RESULTS = 1.6                                                 # s the search needs before its top result is the right one

def _exe(hwnd):
    import psutil
    pid = wintypes.DWORD(); user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    try: return psutil.Process(pid.value).name().lower()
    except Exception: return ""

def window():
    found = []
    def cb(h, _):
        if user32.IsWindowVisible(wintypes.HWND(h)) and user32.GetWindowTextLengthW(wintypes.HWND(h)) and _exe(h) == "spotify.exe": found.append(h)
        return True
    user32.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(cb), 0)
    return found[0] if found else None

def front(h, secs=3.0):
    """Windows takes a moment to switch, and reports no window meanwhile."""
    t = time.time()
    while time.time() - t < secs:
        if user32.GetForegroundWindow() == h: return True
        if user32.IsIconic(wintypes.HWND(h)): user32.ShowWindow(wintypes.HWND(h), 9)
        user32.keybd_event(0, 0, 0, 0); user32.SetForegroundWindow(wintypes.HWND(h)); time.sleep(0.1)
    return False

def play(name, type_text):
    """False when it couldn't. Puts the window that was in front back there after."""
    with lock:
        before, h = user32.GetForegroundWindow(), window()
        if not h:
            os.startfile("spotify:"); t = time.time()
            while not h and time.time() - t < 15: time.sleep(0.5); h = window()
            time.sleep(3)
        def keys(*codes):
            if user32.GetForegroundWindow() != h: raise RuntimeError("Spotify lost the focus")      # never type into something else
            for c in codes: user32.keybd_event(c, 0, 0, 0)
            for c in reversed(codes): user32.keybd_event(c, 0, 2, 0)
        hidden = bool(h) and bool(user32.IsIconic(wintypes.HWND(h)))
        try:
            if not h or not front(h): log.info("spotify: no window to search in"); return False
            time.sleep(0.15); keys(0x11, 0x4B); time.sleep(0.5)                 # Ctrl+K
            keys(0x11, 0x41)                                                    # over what was searched before
            if user32.GetForegroundWindow() != h: return False
            type_text(name); time.sleep(RESULTS)
            keys(0x10, 0x0D); time.sleep(0.4)                                   # Shift+Enter
            return True
        except RuntimeError as e: log.info("spotify: %s", e); return False
        finally:
            if hidden: user32.ShowWindow(wintypes.HWND(h), 6)
            if before and before != h: front(before, 1.5)

if __name__ == "__main__":
    import smc_ask
    print(play(" ".join(sys.argv[1:]), smc_ask.Windows(None).type))
