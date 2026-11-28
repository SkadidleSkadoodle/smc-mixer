"""Bluetooth side of the SMC-Mixer.

Battery level and connection state come from the device properties Windows keeps for the paired
mixer (cfgmgr32, no extra packages). Windows refreshes the battery value only while the mixer is
connected over Bluetooth, so on USB the last Bluetooth reading is shown with its time.

MIDI over Bluetooth goes through Windows' own BLE MIDI driver (WinRT Windows.Devices.Midi). That
needs the winrt-Windows.Devices.Midi and winrt-Windows.Devices.Enumeration packages; without them
the bridge stays USB only and reports why in the status.
"""
import asyncio, csv, ctypes, datetime, logging, os, queue, threading, time, uuid
from ctypes import wintypes
import mido

log = logging.getLogger()

# ---------- device properties (cfgmgr32) ----------
class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

class DEVPROPKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", ctypes.c_ulong)]

def _key(s, pid):
    u, g = uuid.UUID(s), GUID()
    g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
    g.Data4[:] = list(u.bytes[8:])
    return DEVPROPKEY(g, pid)

KEY_NAME = _key("b725f130-47ef-101a-a5f1-02608c9eebac", 10)            # DEVPKEY_NAME
KEY_CONNECTED = _key("83da6326-97a6-4088-9453-a1923f573b29", 15)       # DEVPKEY_Device_IsConnected
KEY_BATTERY = _key("104ea319-6ee2-4701-bd47-8ddbf425bbe5", 2)          # Bluetooth battery level, %
KEY_BATTERY_TIME = _key("104ea319-6ee2-4701-bd47-8ddbf425bbe5", 7)     # when Windows last read it

_cm = ctypes.WinDLL("cfgmgr32")
_cm.CM_Get_Device_ID_List_SizeW.argtypes = [ctypes.POINTER(ctypes.c_ulong), wintypes.LPCWSTR, ctypes.c_ulong]
_cm.CM_Get_Device_ID_ListW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
_cm.CM_Locate_DevNodeW.argtypes = [ctypes.POINTER(ctypes.c_ulong), wintypes.LPCWSTR, ctypes.c_ulong]
_cm.CM_Get_DevNode_PropertyW.argtypes = [ctypes.c_ulong, ctypes.POINTER(DEVPROPKEY), ctypes.POINTER(ctypes.c_ulong),
                                         ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong]
FILTER_ENUMERATOR, LOCATE_PHANTOM = 0x1, 0x1

def _ids(enumerator):
    n = ctypes.c_ulong()
    if _cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(n), enumerator, FILTER_ENUMERATOR) or not n.value: return []
    buf = ctypes.create_unicode_buffer(n.value)
    if _cm.CM_Get_Device_ID_ListW(enumerator, buf, n.value, FILTER_ENUMERATOR): return []
    return [s for s in buf[:n.value].split("\0") if s]

def _prop(devinst, key):
    t, size = ctypes.c_ulong(), ctypes.c_ulong(0)
    _cm.CM_Get_DevNode_PropertyW(devinst, ctypes.byref(key), ctypes.byref(t), None, ctypes.byref(size), 0)
    if not size.value: return None
    buf = (ctypes.c_ubyte * size.value)()
    if _cm.CM_Get_DevNode_PropertyW(devinst, ctypes.byref(key), ctypes.byref(t), buf, ctypes.byref(size), 0): return None
    raw, typ = bytes(buf), t.value
    if typ == 0x12: return raw.decode("utf-16-le").rstrip("\0")       # string
    if typ == 0x11: return raw[0] != 0                                # boolean
    if typ in (0x02, 0x03): return raw[0]                             # byte
    if typ == 0x10:                                                   # FILETIME
        ft = int.from_bytes(raw[:8], "little")
        return datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(microseconds=ft // 10)
    return raw

def ble_info(match):
    """The paired mixer's Bluetooth state, or None if it was never paired."""
    for iid in _ids("BTHLE"):
        dn = ctypes.c_ulong()
        if _cm.CM_Locate_DevNodeW(ctypes.byref(dn), iid, LOCATE_PHANTOM): continue
        if match.lower() not in (_prop(dn.value, KEY_NAME) or "").lower(): continue
        when = _prop(dn.value, KEY_BATTERY_TIME)
        level = _prop(dn.value, KEY_BATTERY)
        return {"connected": bool(_prop(dn.value, KEY_CONNECTED)),
                "battery": level if isinstance(level, int) else None,
                "battery_time": when.astimezone().strftime("%Y-%m-%dT%H:%M:%S") if isinstance(when, datetime.datetime) else None}
    return None

# ---------- MIDI over Bluetooth (WinRT) ----------
try:
    from winrt.windows.devices.enumeration import DeviceInformation
    from winrt.windows.devices.midi import MidiInPort, MidiOutPort
    from winrt.windows.storage.streams import DataWriter
    HAVE_MIDI, MISSING = True, None
except Exception as e:                       # packages not installed: USB only
    HAVE_MIDI, MISSING = False, f"Bluetooth MIDI needs winrt-Windows.Devices.Midi and winrt-Windows.Devices.Enumeration ({e})"

RO_E_CLOSED = -2147483629                    # "The object has been closed."

class BlePort:
    """A Bluetooth MIDI connection shaped like a mido input + output: name, iter_pending, send, close."""
    def __init__(self, name, inp, out):
        self.name, self._in, self._out = name, inp, out
        self.q, self.closed, self.opened, self.last_rx = queue.SimpleQueue(), False, time.time(), 0.0
        self._tok = inp.add_message_received(self._got)

    def _got(self, sender, args):               # WinRT thread pool
        try:
            data = bytes(args.message.raw_data)
            self.last_rx = time.time()
            if data and data[0] < 0xF0: self.q.put(mido.Message.from_bytes(list(data)))
        except Exception:
            pass

    def iter_pending(self):
        while True:
            try: yield self.q.get_nowait()
            except queue.Empty: return

    def send(self, msg):
        if self.closed: return
        w = DataWriter()
        w.write_bytes(bytes(msg.bytes()))
        try:
            self._out.send_buffer(w.detach_buffer())
        except OSError as e:
            # RO_E_CLOSED: Windows closed the port under us (link dropped, PC slept). Mark it dead so BleLink
            # reopens right away instead of keeping a dead port while Windows still reports the mixer connected.
            if getattr(e, "winerror", None) == RO_E_CLOSED:
                log.info("Bluetooth MIDI port was closed by Windows, reopening")
                self.close()
            raise

    def close(self):
        if self.closed: return
        self.closed = True
        for f in (lambda: self._in.remove_message_received(self._tok), self._in.close, self._out.close):
            try: f()
            except Exception: pass

async def _find(selector, match):
    try: coll = await DeviceInformation.find_all_async_aqs_filter(selector)
    except AttributeError: coll = await DeviceInformation.find_all_async(selector)
    found = [(d.id, d.name or "") for d in coll if match.lower() in (d.name or "").lower()]
    ble = [f for f in found if ".BLE" in f[0].upper() or "BTH" in f[0].upper()]
    return ble, found

class BleLink:
    """Keeps a Bluetooth MIDI connection to the mixer while it's wanted (USB unplugged).
    Driven from the bridge's main thread once a second; opening runs on a helper thread.

    Only one open is ever in flight. Before Nov 28 2026 a timed-out open was left running and a new one started
    8 s later, so while the mixer was off or the link was wedged, unfinished WinRT opens piled up (one every
    28 s, for hours). Now a timed-out open is cancelled, and no new one starts until it has really finished
    (STUCK s at most, then it is abandoned with a log line)."""
    RETRY, GRACE, LOST, TIMEOUT, STUCK, REPORT = 8.0, 12.0, 4.0, 20.0, 120.0, 600.0

    def __init__(self, loop):
        self.loop, self.port, self.want, self.busy = loop, None, False, False
        self.next_try, self.info, self.info_t, self.lost_since, self.match = 0.0, None, 0.0, None, "SMC-Mixer"
        self.note = MISSING
        self._fail = None                    # last open error that was logged
        self._pending, self._pending_t = None, 0.0   # the open still running in Windows, and since when
        self.step = ""                       # which WinRT call the current open is waiting on
        self.fails, self._report_t = 0, 0.0  # failed opens in a row; last time that was summarised

    def possible(self):
        return HAVE_MIDI and bool(self.info)

    def ready(self):
        p, i = self.port, self.info
        if p and not p.closed and ((i and i["connected"]) or p.last_rx): return p
        return None

    def poll(self, match, want):
        now, self.match, self.want = time.time(), match, want
        if self.port and self.port.closed: self.port = None
        if now - self.info_t > (3 if (self.port or want) else 30):
            self.info_t = now
            try: self.info = ble_info(match)
            except Exception as e: log.warning("bluetooth info: %s", e)
        if self.port and not want:
            self.port.close(); self.port = None
            return
        if self.port:
            gone = self.info and not self.info["connected"] and now - self.port.opened > self.GRACE and now - self.port.last_rx > 20
            if gone:
                self.lost_since = self.lost_since or now
                if now - self.lost_since > self.LOST:
                    log.info("Bluetooth MIDI connection dropped")
                    self.port.close(); self.port, self.lost_since = None, None
                    self.next_try = now + self.RETRY
            else:
                self.lost_since = None
        elif want and HAVE_MIDI and self.info and not self.busy and now >= self.next_try and self._clear(now):
            self.busy = True
            threading.Thread(target=self._open, daemon=True, name="ble-open").start()

    def _clear(self, now):
        """True when no earlier open is still running inside Windows."""
        p = self._pending                    # threading.Event, set when the open coroutine has really ended
        if p is None or p.is_set():
            self._pending = None
            return True
        if now - self._pending_t < self.STUCK: return False
        log.warning("Bluetooth MIDI open stuck in Windows for %.0f s (at %s) and won't cancel; starting a new one",
                    now - self._pending_t, self.step or "?")
        self._pending = None
        return True

    def _open(self):
        # The future run_coroutine_threadsafe returns counts as done as soon as it's cancelled, even while the
        # coroutine is still waiting in Windows, so "still running" is tracked by the coroutine itself.
        ended = threading.Event()
        async def tracked():
            try: return await self._open_async()
            finally: ended.set()
        self._pending, self._pending_t = ended, time.time()
        fut = asyncio.run_coroutine_threadsafe(tracked(), self.loop)
        try:
            port = fut.result(self.TIMEOUT)
            if port and self.want and not self.port:
                self.port = port
                if self.fails: log.info("Bluetooth MIDI open worked after %d failed tries", self.fails)
                self.fails = 0
            elif port: port.close()
            self._fail = None
        except Exception as e:
            self.fails += 1
            # Stop waiting in Windows too (cancels the WinRT call); if Windows finishes opening anyway,
            # close that port instead of leaking it open.
            fut.cancel()
            fut.add_done_callback(lambda f: f.cancelled() or f.exception() or (f.result() and f.result().close()))
            # The mixer being off or out of range fails the same way every 28 s for hours: say it once, then
            # sum it up every REPORT s so a wedged link can be told apart from a mixer that's switched off.
            now, conn = time.time(), bool(self.info and self.info.get("connected"))
            if repr(e) != self._fail:
                self._fail, self._report_t = repr(e), now
                log.info("Bluetooth MIDI open failed: %r at %s, Windows says connected=%s (retrying quietly until it works)",
                         e, self.step or "?", conn)
            elif now - self._report_t > self.REPORT:
                self._report_t = now
                log.info("Bluetooth MIDI still not open after %d tries (last %r at %s, Windows says connected=%s)",
                         self.fails, e, self.step or "?", conn)
        finally:
            self.next_try, self.busy = time.time() + self.RETRY, False

    async def _open_async(self):
        self.step = "find in"
        ins, all_in = await _find(MidiInPort.get_device_selector(), self.match)
        self.step = "find out"
        outs, all_out = await _find(MidiOutPort.get_device_selector(), self.match)
        if not ins or not outs:
            if all_in and not getattr(self, "_logged", False):
                self._logged = True
                log.info("no Bluetooth MIDI port among %s / %s", all_in, all_out)
            return None
        self.step = "open in"
        inp = await MidiInPort.from_id_async(ins[0][0])
        self.step = "open out"
        try: out = await MidiOutPort.from_id_async(outs[0][0])
        except BaseException:                # cancelled or failed: don't leave the IN port open
            try: inp and inp.close()
            except Exception: pass
            raise
        if not inp or not out:
            for p in (inp, out):
                try: p and p.close()
                except Exception: pass
            return None
        log.info("Bluetooth MIDI ports open: %s", ins[0][1])
        return BlePort(f"{self.match} (Bluetooth)", inp, out)


# ---------- battery log + time-left estimate ----------
class BatteryLog:
    """Samples the Bluetooth battery level once a minute into battery_log.csv (time, level, link, LEDs lit)
    and estimates time left from the current discharge run.

    The mixer reports a coarse, voltage-based level that flips between two values (e.g. 68/75) when it's
    near a step and under load, so single readings are noise. The estimate fits a line through 30-minute
    averages instead. A run ends when there's a gap of more than 10 minutes (USB charging, mixer off),
    and its first 10 minutes are skipped because the level reads high right after charging."""
    EVERY, GAP, SETTLE, BIN, MIN_BINS = 60, 600, 600, 1800, 3

    def __init__(self, path):
        self.path, self.rows, self.next_t = path, [], 0.0
        try:
            with open(path, encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    self.rows.append((datetime.datetime.fromisoformat(r["time"]).timestamp(), int(r["level"]),
                                      r.get("via", ""), int(r.get("leds_lit") or 0)))
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("battery log: %s", e)

    def add(self, info, via, leds):
        now = time.time()
        if not info or not info.get("connected") or info.get("battery") is None or now < self.next_t: return
        self.next_t = now + self.EVERY
        level = int(info["battery"])
        self.rows.append((now, level, via or "", int(leds)))
        try:
            new = not os.path.exists(self.path)
            with open(self.path, "a", encoding="utf-8") as f:
                if new: f.write("time,level,via,leds_lit\n")
                f.write(f"{datetime.datetime.fromtimestamp(now).strftime('%Y-%m-%dT%H:%M:%S')},{level},{via or ''},{leds}\n")
        except Exception as e:
            log.warning("battery log write: %s", e)

    def run(self):
        run = []
        for r in self.rows:
            if run and r[0] - run[-1][0] > self.GAP: run = []
            run.append(r)
        return [r for r in run if r[0] - run[0][0] >= self.SETTLE] if run else []

    def estimate(self, now=None):
        pts = self.run()
        if not pts: return None
        t0, bins = pts[0][0], {}
        for t, lvl, *_ in pts: bins.setdefault(int((t - t0) // self.BIN), []).append((t, lvl))
        xs = [(sum(t for t, _ in b) / len(b), sum(l for _, l in b) / len(b)) for b in bins.values() if len(b) >= 5]
        if len(xs) < self.MIN_BINS: return None
        n = len(xs); mt = sum(x for x, _ in xs) / n; ml = sum(y for _, y in xs) / n
        den = sum((x - mt) ** 2 for x, _ in xs)
        rate = -sum((x - mt) * (y - ml) for x, y in xs) / den * 3600 if den else 0     # % per hour
        if rate <= 0.05: return None
        now = now or time.time()
        level_now = max(0.0, ml - rate * (now - mt) / 3600)
        return {"rate": round(rate, 2), "level_now": round(level_now, 1), "hours_left": round(level_now / rate, 1),
                "full_hours": round(100 / rate, 1), "based_on_h": round((pts[-1][0] - pts[0][0]) / 3600, 1)}
