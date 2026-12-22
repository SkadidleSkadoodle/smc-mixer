"""What the PC is playing right now, as sound (WASAPI loopback of the default output, 16 kHz mono, only in memory).
smc_follow.py compares it with what a microphone hears, so a video isn't taken for someone talking."""
import ctypes, time
from ctypes import POINTER, HRESULT, byref, c_uint32, c_uint64, c_void_p
import numpy as np

RATE, KEEP = 16000, 16000 * 15

class Loop:
    """Call read() often. last(a, b): the sound from a to b seconds ago. Needs COM on the calling thread."""
    def __init__(self):
        from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown
        from pycaw.api.audioclient import IAudioClient, WAVEFORMATEX
        from pycaw.pycaw import AudioUtilities
        class Capture(IUnknown):
            _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
            _methods_ = (COMMETHOD([], HRESULT, "GetBuffer", (["out"], POINTER(c_void_p), "data"), (["out"], POINTER(c_uint32), "n"),
                                   (["out"], POINTER(c_uint32), "flags"), (["out"], POINTER(c_uint64), "pos"), (["out"], POINTER(c_uint64), "qpc")),
                         COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "n")),
                         COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "n")))
        self.client = AudioUtilities.GetSpeakers()._dev.Activate(IAudioClient._iid_, CLSCTX_ALL, None).QueryInterface(IAudioClient)
        f = WAVEFORMATEX(); f.wFormatTag, f.nChannels, f.nSamplesPerSec, f.nAvgBytesPerSec, f.nBlockAlign, f.wBitsPerSample, f.cbSize = 1, 1, RATE, RATE * 2, 2, 16, 0
        self.client.Initialize(0, 0x00020000 | 0x80000000 | 0x08000000, 20_000_000, 0, byref(f), None)     # loopback, Windows converts
        self.cap = self.client.GetService(byref(Capture._iid_)).QueryInterface(Capture)
        self.client.Start(); self.t0, self.n, self.buf = time.perf_counter(), 0, np.zeros(0, np.int16)

    def read(self):
        got = []
        for _ in range(500):
            if not self.cap.GetNextPacketSize(): break
            data, n, flags, _pos, _qpc = self.cap.GetBuffer()
            got.append(np.zeros(n, np.int16) if flags & 2 or not data else np.frombuffer(ctypes.string_at(data, n * 2), np.int16))
            self.cap.ReleaseBuffer(n)
        x = np.concatenate(got) if got else np.zeros(0, np.int16)
        late = int((time.perf_counter() - self.t0) * RATE) - self.n - len(x)
        if late > RATE // 10: x = np.concatenate([np.zeros(late, np.int16), x])       # Windows sends nothing while nothing plays
        self.n += len(x); self.buf = np.concatenate([self.buf, x])[-KEEP:]

    def last(self, a, b=0.0):
        e = len(self.buf) - int(b * RATE)
        return self.buf[max(0, e - int((a - b) * RATE)):max(0, e)]

    def close(self):
        try: self.client.Stop()
        except Exception: pass
        self.cap = self.client = None
