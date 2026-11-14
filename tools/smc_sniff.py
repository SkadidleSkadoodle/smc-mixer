"""Log every MIDI message from the SMC-Mixer. Usage: python smc_sniff.py [seconds]"""
import sys, time, mido

secs = float(sys.argv[1]) if len(sys.argv) > 1 else 60
names = [n for n in mido.get_input_names() if "SMC-Mixer" in n]
ports = [mido.open_input(n) for n in names]
print("listening on", names, "for", secs, "s", flush=True)
end = time.time() + secs
last = None
while time.time() < end:
    for p in ports:
        for m in p.iter_pending():
            s = f"{p.name} | {m}"
            if s != last:
                print(s, flush=True)
                last = s
    time.sleep(0.002)
print("done", flush=True)
