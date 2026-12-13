"""Probe: list buttons in the Claude desktop app's UI Automation tree (to find a 'Stop' / 'Send' button)."""
import sys, comtypes.client, psutil
comtypes.client.GetModule("UIAutomationCore.dll")
from comtypes.gen.UIAutomationClient import CUIAutomation, IUIAutomation, TreeScope_Descendants, UIA_ButtonControlTypeId

uia = comtypes.client.CreateObject(CUIAutomation, interface=IUIAutomation)
root = uia.GetRootElement()
wins = root.FindAll(2, uia.CreateTrueCondition())          # children
pids = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "claude.exe"}
cond = uia.CreatePropertyCondition(30003, UIA_ButtonControlTypeId)   # ControlType
print("top windows:", wins.Length, "claude pids:", len(pids), flush=True)
for i in range(wins.Length):
    w = wins.GetElement(i)
    if "claude" in (w.CurrentName or "").lower() or w.CurrentProcessId in pids:
        print("candidate:", repr(w.CurrentName), w.CurrentProcessId, w.CurrentClassName, flush=True)
    if w.CurrentProcessId not in pids: continue
    print("WINDOW:", repr(w.CurrentName))
    btns = w.FindAll(TreeScope_Descendants, cond)
    names = [btns.GetElement(j).CurrentName for j in range(btns.Length)]
    print(f"  {len(names)} buttons")
    for n in names:
        if n and any(k in n.lower() for k in ("stop", "send", "submit", "cancel", "retry", "dictat", "voice")): print("   ", repr(n))
