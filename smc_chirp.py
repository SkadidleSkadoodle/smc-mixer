"""Short audio cues for the ask-Claude buttons: a rising chirp when Claude starts listening, a falling one when it stops.

Played from the bridge's own process (pythonw.exe), so the strip that controls the spoken answers sets their volume too.
The sound is built in memory: no files, no extra packages.
"""
import io, logging, math, struct, threading, wave

log = logging.getLogger()
RATE, LEVEL = 44100, 0.35

def tones(freqs, ms=55, gap_ms=12, decay=0):
    """16-bit mono WAV bytes: each frequency for ms, with a short fade so it doesn't click. decay: dies away like a
    bell, faster the higher it is."""
    frames = bytearray()
    n, fade = int(RATE * ms / 1000), int(RATE * 0.006)
    for i, f in enumerate(freqs):
        for k in range(n):
            env = min(1.0, k / fade, (n - 1 - k) / fade) * math.exp(-decay * k / RATE)
            frames += struct.pack("<h", int(32767 * LEVEL * env * math.sin(2 * math.pi * f * k / RATE)))
        if i < len(freqs) - 1: frames += b"\0\0" * int(RATE * gap_ms / 1000)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(bytes(frames))
    return buf.getvalue()

SOUNDS = {"start": tones([880, 1320]), "stop": tones([1320, 880]), "cancel": tones([660, 440, 330], 80),
          "open": tones([466, 466], 260, 40, 12), "closed": tones([466], 260, decay=12),
          "timer": tones([784, 988, 1175, 784, 988, 1175], 170, 30, 6),
          "error": tones([392, 262], 140, 50)}
# hands-free: open twice = you can answer now, closed once = too late. error: low, slow, falling = Claude stopped on an
# error (usage limit, overload) and won't answer

def play(kind):
    """Plays the cue on its own thread and returns at once."""
    data = SOUNDS.get(kind)
    if not data: return
    def run():
        try:
            import winsound
            winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        except Exception as e: log.debug("chirp %s: %s", kind, e)
    threading.Thread(target=run, daemon=True).start()
