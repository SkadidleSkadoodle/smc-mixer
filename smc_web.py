"""Local web UI + JSON API for the SMC-Mixer bridge: http://127.0.0.1:47910

Static files come from web/ (no caching, and open pages reload themselves when a file there changes).
API (JSON):
  GET  /api/status            live status (strips, what they control, Chrome tabs, monitors, devices)
  GET  /api/events            server-sent events: "status" on every change, "reload" when web/ changes
  GET  /api/config            {"text": <smc_config.toml>, "path": ...}
  PUT  /api/config            {"text": ...}                      replace the whole config (validated first)
  POST /api/config/patch      {"section","key","value"|null}     set or remove one entry
  POST /api/volume            {"strip": n, "volume": 0..1}
  POST /api/pick              {"strip": n, "tab_id"|"title"|"mode": "wait"|"clear"}
  POST /api/restart           restart the bridge (picks up code changes)
  POST /api/light             {"state": "waiting"|"done"|"off"}  Claude status light
  POST /api/output/next       switch Windows to the next output device
  POST /api/reset             every app and Chrome tab back to 100% and unmuted, speakers unmuted
  GET  /api/log?lines=N
Only answers requests addressed to 127.0.0.1/localhost, and changes need the X-SMC header, so web pages
in your browser can't reach in.
"""
import html, json, os, queue, sys, threading, time, mimetypes
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

PORT = 47910
HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")


class Api:
    def __init__(self, bridge, here):
        self.b, self.here = bridge, here
        self.web = os.path.join(here, "web")
        self.q = queue.Queue()

    # run fn on the bridge's own thread (audio COM objects and MIDI ports live there)
    def call(self, fn, timeout=4):
        box, ev = {}, threading.Event()
        self.q.put((fn, box, ev))
        if not ev.wait(timeout):
            raise TimeoutError("the bridge didn't answer in time")
        if "err" in box:
            raise box["err"]
        return box.get("val")

    def drain(self):
        while True:
            try:
                fn, box, ev = self.q.get_nowait()
            except queue.Empty:
                return
            try:
                box["val"] = fn()
            except Exception as e:
                box["err"] = e
            ev.set()

    def web_version(self):
        v = 0
        for root, _, files in os.walk(self.web):
            for f in files:
                try: v = max(v, os.path.getmtime(os.path.join(root, f)))
                except OSError: pass
        return v

    def start(self):
        log = self.b.log

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                # The default prints a full traceback to stderr (smc_crash.log) every time a Launcher tab is
                # closed or reloaded mid-request, which buried the real crashes in there.
                e = sys.exc_info()[1]
                if isinstance(e, (ConnectionError, TimeoutError)): return
                log.warning("web request from %s failed: %r", client_address, e)

        try:
            srv = Server(("127.0.0.1", PORT), make_handler(self))
        except OSError as e:
            self.b.log.error("web UI could not start on port %s: %s", PORT, e)
            return
        threading.Thread(target=srv.serve_forever, daemon=True, name="smc-web").start()
        self.b.log.info("web UI on http://127.0.0.1:%s", PORT)


def make_handler(api):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

        def _host_ok(self):
            if self.headers.get("Host", "") not in HOSTS:
                return self._refuse("local only")
            return True

        def _write_ok(self):
            origin = self.headers.get("Origin")
            if origin and origin.split("//", 1)[-1] not in HOSTS:
                return self._refuse("cross-site request refused")
            if self.headers.get("X-SMC") != "1":
                return self._refuse("missing X-SMC header")
            return True

        def _refuse(self, why):
            self.close_connection = True          # the request body was never read, so don't reuse the socket
            self._json(403, {"error": why})
            return False

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def do_GET(self):
            if not self._host_ok(): return
            try:
                self._get()
            except (ConnectionError, TimeoutError):
                raise
            except Exception as e:                # e.g. the config file is locked for a moment
                self.close_connection = True
                try: self._json(500, {"error": f"{type(e).__name__}: {e}"})
                except Exception: pass

        def _get(self):
            u = urlparse(self.path); p = u.path
            if p == "/api/status":
                return self._json(200, api.b.status_snapshot or {})
            if p == "/api/config":
                with open(api.b.CFG_PATH, encoding="utf-8") as f:
                    return self._json(200, {"text": f.read(), "path": api.b.CFG_PATH})
            if p == "/spotify/callback":                          # Spotify's login page sends you back here
                try: api.b.quick.spotify.finish({k: v[0] for k, v in parse_qs(u.query).items()}); head, text = "Spotify is connected", "You can close this page."
                except Exception as e: head, text = "Spotify isn't connected", str(e)
                return self._send(200, f"<!doctype html><meta charset=utf-8><title>SMC Mixer</title><body style='font:18px system-ui;background:#17181b;color:#eee;display:grid;place-content:center;height:90vh;text-align:center'><h1>{html.escape(head)}</h1><p>{html.escape(text)}</p>".encode(), "text/html; charset=utf-8")
            if p == "/api/voice":
                return self._json(200, api.b.voice.info())
            if p == "/api/log":
                try: n = int(parse_qs(u.query).get("lines", ["60"])[0])
                except ValueError: n = 60
                try:
                    with open(os.path.join(api.here, "smc_bridge.log"), encoding="utf-8", errors="replace") as f:
                        lines = f.read().splitlines()[-max(1, min(n, 2000)):]
                except OSError:
                    lines = []
                return self._json(200, {"lines": lines})
            if p == "/api/events":
                return self._events()
            rel = "index.html" if p in ("/", "") else p.lstrip("/")
            root = os.path.normpath(api.web)
            full = os.path.normpath(os.path.join(root, rel))
            if not full.startswith(root + os.sep) or not os.path.isfile(full):   # only files inside web/
                return self._json(404, {"error": "not found"})
            with open(full, "rb") as f:
                body = f.read()
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, body, ctype)

        def do_PUT(self):
            if not (self._host_ok() and self._write_ok()): return
            if urlparse(self.path).path != "/api/config":
                return self._json(404, {"error": "not found"})
            self._run(lambda d: api.b.api_write_config(d.get("text", "")))

        def do_POST(self):
            if not (self._host_ok() and self._write_ok()): return
            slow = {                                              # over the internet: on this thread, not the bridge's
                "/api/spotify/connect": lambda d: {"url": api.b.quick.spotify.begin(d.get("client_id", ""))},
                "/api/spotify/disconnect": lambda d: api.b.quick.spotify.forget(),
                "/api/spotify": lambda d: api.b.quick.spotify.do(d),
            }.get(urlparse(self.path).path)
            if slow: return self._run(slow, False)
            routes = {
                "/api/config/patch": lambda d: api.b.api_patch_config(d.get("section"), d.get("key"), d.get("value")),
                "/api/sim": lambda d: api.b.api_sim(d.get("kind"), d.get("n"), d.get("value"), d.get("name"), d.get("down")),
                "/api/volume": lambda d: api.b.api_set_volume(int(d["strip"]), float(d["volume"])),
                "/api/pick": lambda d: api.b.api_pick(int(d["strip"]), d.get("tab_id"), d.get("title"), d.get("mode")),
                "/api/restart": lambda d: api.b.api_restart(),
                "/api/light": lambda d: api.b.api_light(d.get("state", "off")),
                "/api/output/next": lambda d: api.b.api_output(),
                "/api/reset": lambda d: api.b.api_reset(),
                "/api/speak": lambda d: api.b.api_speak(d.get("text", ""), bool(d.get("stop"))),
                "/api/ask/new": lambda d: api.b.api_ask_new(),
                "/api/ask/follow": lambda d: api.b.api_ask_follow(),
                "/api/voice/try": lambda d: api.b.voice.attempt(d.get("text", ""), bool(d.get("run"))),
                "/api/voice/model": lambda d: api.b.voice.get_model(d.get("name")),
                "/api/voice/test": lambda d: api.b.api_voice_test(),
                "/api/voice/snapshot": lambda d: api.b.quick.snapshot(),
                "/api/voice/scene": lambda d: api.b.api_scene(d.get("key")),
                "/api/voice/timer": lambda d: api.b.quick.cancel(d.get("cancel")),
                "/api/ask/level": lambda d: api.b.api_ask_level(d.get("level", 30)),
                "/api/play": lambda d: api.b.api_play(d.get("name", "")),
                "/api/wake": lambda d: api.b.api_wake(bool(d.get("enabled", True))),
                "/api/light/enabled": lambda d: api.b.api_light_enabled(bool(d.get("enabled", True))),
                "/api/extension/reload": lambda d: api.b.api_reload_extension(),
            }
            fn = routes.get(urlparse(self.path).path)
            if not fn:
                return self._json(404, {"error": "not found"})
            self._run(fn)

        def _run(self, fn, bridge=True):
            try:
                d = self._body()
                self._json(200, {"ok": True, "result": api.call(lambda: fn(d)) if bridge else fn(d)})
            except (ValueError, KeyError, TypeError) as e:
                self._json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                if type(e).__name__ == "SpotifyError": self._json(400, {"ok": False, "error": str(e)})
                else: self._json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

        def _events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last, lastv, ping = None, api.web_version(), time.time()
            try:
                while True:
                    st = api.b.status_snapshot
                    if st is not last and st is not None:
                        self.wfile.write(b"event: status\ndata: " + json.dumps(st).encode("utf-8") + b"\n\n")
                        last = st
                    v = api.web_version()
                    if v != lastv:
                        self.wfile.write(b"event: reload\ndata: {}\n\n"); lastv = v
                    if time.time() - ping > 15:
                        self.wfile.write(b": ping\n\n"); ping = time.time()
                    self.wfile.flush()
                    time.sleep(0.15)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return
    return H
