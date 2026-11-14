"""Windows audio state on every active output device: device level/mute and each app's level/mute there.

    python tools\\audio_diag.py                 read only, safe while the bridge runs
    python tools\\audio_diag.py --fix chrome.exe  also put that app back to 100% and unmuted on every device

Why this exists: Windows keeps a separate volume for each app on each output device. On Nov 13 2026 Chrome
was at 0% on the monitor and laptop speakers but 100% on the headphones, so it was silent on two of three
outputs while everything in the Launcher looked normal.
"""
import sys
sys.coinit_flags = 0
import comtypes, psutil
from pycaw.pycaw import AudioUtilities, IAudioSessionControl2, ISimpleAudioVolume, IAudioMeterInformation

fix = sys.argv[sys.argv.index("--fix") + 1].lower() if "--fix" in sys.argv else None
default_id = AudioUtilities.GetSpeakers().id
try: devices = AudioUtilities.GetAllDevices(data_flow=0, device_state=1)
except TypeError: devices = AudioUtilities.GetAllDevices()
for d in devices:
    if not (str(d.state).endswith("Active") and d.id.startswith("{0.0.0.")): continue
    ep = d.EndpointVolume
    print(f"== {d.FriendlyName}{'  [DEFAULT]' if d.id == default_id else ''}  level={ep.GetMasterVolumeLevelScalar():.2f} mute={ep.GetMute()}")
    en = d.AudioSessionManager.GetSessionEnumerator()
    for i in range(en.GetCount()):
        c = en.GetSession(i)
        pid = c.QueryInterface(IAudioSessionControl2).GetProcessId()
        try: exe = psutil.Process(pid).name() if pid else "System sounds"
        except Exception: exe = f"pid {pid}"
        vol, meter = c.QueryInterface(ISimpleAudioVolume), c.QueryInterface(IAudioMeterInformation)
        note = ""
        if fix and exe.lower() == fix and (vol.GetMasterVolume() < 0.999 or vol.GetMute()):
            note = f"   <- was {vol.GetMasterVolume():.2f}{' muted' if vol.GetMute() else ''}, now 1.00"
            vol.SetMasterVolume(1.0, None); vol.SetMute(0, None)
        print(f"   {exe:<22} {'playing' if c.GetState() == 1 else 'quiet  '} vol={vol.GetMasterVolume():.2f} mute={vol.GetMute()} peak={meter.GetPeakValue():.3f}{note}")
