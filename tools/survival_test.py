r"""Regression test: simulate the Claude app (or a terminal) closing. Starts the bridge inside a kill-on-close job,
closes the job, and checks the bridge is still answering. Stop the running bridge first; run from the repo root:
    python tools\survival_test.py new        (expect: answering after closing the job)
    python tools\survival_test.py nodetach   (expect: NOT answering, shows what the detach step protects against)"""
import ctypes, subprocess, time, sys, json, urllib.request
from ctypes import wintypes
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateJobObjectW.restype = wintypes.HANDLE
k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
k.CloseHandle.argtypes = [wintypes.HANDLE]
class BASIC(ctypes.Structure):
    _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", wintypes.DWORD), ("c", ctypes.c_size_t),
                ("d", ctypes.c_size_t), ("e", wintypes.DWORD), ("f", ctypes.c_size_t), ("g", wintypes.DWORD), ("h", wintypes.DWORD)]
class EXT(ctypes.Structure):
    _fields_ = [("Basic", BASIC), ("io", ctypes.c_uint64 * 6), ("m1", ctypes.c_size_t), ("m2", ctypes.c_size_t),
                ("m3", ctypes.c_size_t), ("m4", ctypes.c_size_t)]

def status():
    try:
        s = json.load(urllib.request.urlopen("http://127.0.0.1:47910/api/status", timeout=2))
        return f"answering (mixer={s.get('connected')})"
    except Exception:
        return "NOT answering"

def bridge_pids():
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | Where-Object CommandLine -match 'smc_bridge' | "
        "ForEach-Object { \"$($_.ProcessId):$(if($_.CommandLine -match '--child'){'bridge'}else{'watcher'})\" }"],
        capture_output=True, text=True).stdout.split()
    return out

mode = sys.argv[1]           # "new" = current smc_bridge.py, "nodetach" = same code without the detach step
job = k.CreateJobObjectW(None, None)
e = EXT(); e.Basic.LimitFlags = 0x2000           # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, no breakaway allowed
assert k.SetInformationJobObject(job, 9, ctypes.byref(e), ctypes.sizeof(e))
import os; os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
args = [os.path.join(os.path.dirname(sys.executable), "pythonw.exe"), "smc_bridge.py"]
if mode == "nodetach": args.append("--no-detach")
p = subprocess.Popen(args, creationflags=0x4)    # CREATE_SUSPENDED: in the job before it runs a single line
assert k.AssignProcessToJobObject(job, int(p._handle)), ctypes.get_last_error()
ctypes.windll.ntdll.NtResumeProcess(wintypes.HANDLE(int(p._handle)))
time.sleep(9)
print(f"[{mode}] before closing the job: {status()}  processes {bridge_pids()}", flush=True)
k.CloseHandle(job)                               # what happens when the Claude app closes
time.sleep(4)
print(f"[{mode}] after closing the job:  {status()}  processes {bridge_pids()}", flush=True)
