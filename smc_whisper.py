"""The recognizer behind smc_wake.py: a small Whisper model (faster-whisper, offline, CPU) in its own process, so its
memory (about 135 MB) is gone when "hey Claude" is off. Idle until something is said.

One line in: base64 of 16 kHz 16-bit mono sound, then | and words to expect when a whole sentence is wanted (just - : no hint at all, for telling what any sound says). One line
out: wake|foil|none, the confidence (0-1) and the words. --model NAME, --words "hey claude|hi claude". Ends when the bridge closes its input. The model is downloaded by hand once: py -3.12 smc_whisper.py --get [--model base.en]
"""
import base64, os, re, sys
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")       # see smc_bridge.py
import numpy as np

MODEL, HINT = "tiny.en", "Hey Claude."                        # the hint: without it soft speech becomes "Thank God", "Take one"
MODELS = ("tiny.en", "base.en", "small.en")

def wake_re(words):
    """Matches a text that starts with one of these phrases."""
    one = ["\\W+".join(re.escape(w) for w in re.findall(r"[\w']+", p)) for p in words]
    return re.compile(r"^\W*(?:" + "|".join(filter(None, one)) + r")\b", re.I)
WORD = wake_re(("hey claude", "hi claude"))

def installed(name):
    import glob, os
    hub = os.environ.get("HF_HUB_CACHE") or os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub")
    return bool(glob.glob(os.path.join(hub, f"models--Systran--faster-whisper-{name}", "snapshots", "*", "model.bin")))

def load(get=False):
    from faster_whisper import WhisperModel
    return WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=2, local_files_only=not get)

def judge(model, x, expect=""):
    """(wake|foil|none, confidence, words). expect: words to expect, for a whole sentence."""
    x = x.astype(np.float32)
    x = np.concatenate([np.zeros(3200), x * (0.3 / max(1.0, float(np.abs(x).max()))), np.zeros(4800)]).astype(np.float32)
    got = list(model.transcribe(x, language="en", beam_size=1, without_timestamps=True, max_new_tokens=48 if expect else 12, temperature=0,
                                initial_prompt=None if expect == "-" else HINT + " " + expect if expect else HINT, condition_on_previous_text=False)[0])
    text = " ".join(s.text.strip() for s in got)
    if not text: return "none", 0.0, ""
    return "wake" if WORD.match(text) else "foil", float(np.exp(got[0].avg_logprob)), text

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    arg = lambda k: sys.argv[sys.argv.index(k) + 1] if k in sys.argv[:-1] else None
    MODEL = arg("--model") or MODEL
    if arg("--words"):
        words = [w for w in arg("--words").split("|") if w.strip()]
        WORD, HINT = wake_re(words), words[0].strip().title() + "."
    m = load("--get" in sys.argv)
    if "--get" in sys.argv: sys.exit(print("model ready"))
    judge(m, np.zeros(8000, np.int16))                        # the first one is slow
    print("ready", flush=True)
    for line in sys.stdin:
        snd, _, expect = line.strip().partition("|")
        try: kind, conf, text = judge(m, np.frombuffer(base64.b64decode(snd), np.int16), expect)
        except Exception: kind, conf, text = "none", 0.0, ""
        print(f"{kind}|{conf:.2f}|{' '.join(text.split())}", flush=True)
