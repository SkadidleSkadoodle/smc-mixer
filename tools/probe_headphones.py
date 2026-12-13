"""Shows what Bluetooth headphones' touch gestures look like to Windows: media keys (with the device they come from), the
headphones' volume and play/pause of every media app. Normal typing is never looked at. Nothing is blocked or changed.

    py -3.12 tools/probe_headphones.py [seconds] [headphones' name part]
"""
import asyncio, ctypes, sys, threading, time
from ctypes import wintypes as w
SECS, NAME = float(sys.argv[1]) if len(sys.argv) > 1 else 120, sys.argv[2] if len(sys.argv) > 2 else "WH-1000XM4"
u, k = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32")
t0 = time.time()
def say(*a): print(f"{time.strftime('%H:%M:%S')} {time.time() - t0:6.2f}", *a, flush=True)
KEYS = {0xAD: "mute", 0xAE: "volume down", 0xAF: "volume up", 0xB0: "next", 0xB1: "previous", 0xB2: "stop", 0xB3: "play/pause", 0xB5: "select media"}
LRESULT = ctypes.c_ssize_t
PROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, w.WPARAM, w.LPARAM)
WND = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
class KB(ctypes.Structure): _fields_ = [("vk", w.DWORD), ("scan", w.DWORD), ("flags", w.DWORD), ("time", w.DWORD), ("extra", ctypes.c_size_t)]
class WC(ctypes.Structure): _fields_ = [("style", w.UINT), ("proc", WND), ("a", ctypes.c_int), ("b", ctypes.c_int), ("inst", w.HINSTANCE), ("icon", w.HANDLE), ("cur", w.HANDLE), ("bg", w.HANDLE), ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]
class RID(ctypes.Structure): _fields_ = [("page", w.USHORT), ("usage", w.USHORT), ("flags", w.DWORD), ("hwnd", w.HWND)]
class HEAD(ctypes.Structure): _fields_ = [("type", w.DWORD), ("size", w.DWORD), ("dev", w.HANDLE), ("wp", w.WPARAM)]
u.CallNextHookEx.argtypes = [w.HANDLE, ctypes.c_int, w.WPARAM, w.LPARAM]; u.CallNextHookEx.restype = LRESULT
u.SetWindowsHookExW.argtypes = [ctypes.c_int, PROC, w.HINSTANCE, w.DWORD]; u.SetWindowsHookExW.restype = w.HANDLE
u.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]; u.DefWindowProcW.restype = LRESULT
u.CreateWindowExW.restype = w.HWND
u.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD] + [ctypes.c_int] * 4 + [w.HWND, w.HANDLE, w.HINSTANCE, w.LPVOID]
u.GetRawInputData.argtypes = [w.HANDLE, w.UINT, w.LPVOID, ctypes.POINTER(w.UINT), w.UINT]
u.GetRawInputDeviceInfoW.argtypes = [w.HANDLE, w.UINT, w.LPVOID, ctypes.POINTER(w.UINT)]
k.GetModuleHandleW.restype = w.HMODULE; k.GetModuleHandleW.argtypes = [w.LPCWSTR]
@PROC
def hook(n, wp, lp):
    if n >= 0:
        e = ctypes.cast(lp, ctypes.POINTER(KB))[0]
        if e.vk in KEYS: say("KEY", KEYS[e.vk], "up" if e.flags & 0x80 else "down", "(made by software)" if e.flags & 0x10 else "", "scan", e.scan)
    return u.CallNextHookEx(None, n, wp, lp)
@WND
def wnd(h, m, wp, lp):
    if m == 0xFF:                                             # WM_INPUT, consumer controls only
        n = w.UINT(0); u.GetRawInputData(lp, 0x10000003, None, ctypes.byref(n), ctypes.sizeof(HEAD))
        b = ctypes.create_string_buffer(n.value); u.GetRawInputData(lp, 0x10000003, b, ctypes.byref(n), ctypes.sizeof(HEAD))
        hd = HEAD.from_buffer_copy(b); name = ctypes.create_unicode_buffer(400); c = w.UINT(400)
        u.GetRawInputDeviceInfoW(hd.dev, 0x20000007, name, ctypes.byref(c))
        say("RAW", b.raw[ctypes.sizeof(HEAD) + 8:].hex(), name.value or f"no device ({hd.dev})")
    return u.DefWindowProcW(h, m, wp, lp)

def volumes():
    import comtypes; comtypes.CoInitialize()
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    eps = {d.FriendlyName: d.EndpointVolume for d in AudioUtilities.GetAllDevices(data_flow=0, device_state=1) if NAME.lower() in (d.FriendlyName or "").lower()}
    say("volume of", list(eps) or "nothing, the headphones aren't connected"); was = {}
    while True:
        for n, e in eps.items():
            try: v = (round(e.GetMasterVolumeLevelScalar(), 3), e.GetMute())
            except Exception as x: v = str(x)[:60]
            if was.get(n) != v: say("VOLUME", n, v); was[n] = v
        time.sleep(0.1)
def media():
    async def run():
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M
        mgr, was = await M.request_async(), {}
        while True:
            for s in mgr.get_sessions():
                v = {3: "stopped", 4: "playing", 5: "paused"}.get(int(s.get_playback_info().playback_status), "?")
                if was.get(s.source_app_user_model_id) != v: say("MEDIA", s.source_app_user_model_id, v); was[s.source_app_user_model_id] = v
            await asyncio.sleep(0.1)
    asyncio.run(run())
for f in (volumes, media): threading.Thread(target=f, daemon=True).start()
inst = k.GetModuleHandleW(None); wc = WC(); wc.proc, wc.inst, wc.name = wnd, inst, "smc_probe_headphones"; u.RegisterClassW(ctypes.byref(wc))
hwnd = u.CreateWindowExW(0, wc.name, "", 0, 0, 0, 0, 0, None, None, inst, None)
r = RID(0x0C, 1, 0x100, hwnd); ok = u.RegisterRawInputDevices(ctypes.byref(r), 1, ctypes.sizeof(RID))
hk = u.SetWindowsHookExW(13, hook, inst, 0)
say("watching for", int(SECS), "s; raw input", bool(ok), "keys", bool(hk))
msg = w.MSG()
while time.time() - t0 < SECS:
    while u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1): u.TranslateMessage(ctypes.byref(msg)); u.DispatchMessageW(ctypes.byref(msg))
    time.sleep(0.005)
say("done")
