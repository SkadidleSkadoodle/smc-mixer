"""Spotify's official Web API for the mixer: play exactly what was asked for, the queue, playlists, likes, devices.

Log in once from the Launcher's Voice tab with the Client ID of your own free app (developer.spotify.com/dashboard, with
redirect address http://127.0.0.1:47910/spotify/callback). PKCE: no client secret and no password ever gets here. The
login is kept in smc_spotify_login.bin, encrypted for this Windows user; Spotify ends it after 180 days.
Everything here talks to the internet, so never call it on the bridge's thread.
"""
import base64, ctypes, difflib, hashlib, json, logging, os, re, secrets, socket, threading, time, urllib.error, urllib.parse, urllib.request

log = logging.getLogger()
HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "smc_spotify_login.bin")
REDIRECT = "http://127.0.0.1:47910/spotify/callback"
ACCOUNTS, API = "https://accounts.spotify.com", "https://api.spotify.com/v1"
SCOPES = ("user-read-playback-state user-modify-playback-state user-read-recently-played user-top-read playlist-read-private "
          "playlist-modify-private playlist-modify-public user-library-read user-library-modify")
DAYS = 180

class SpotifyError(Exception): pass

class _Blob(ctypes.Structure): _fields_ = [("n", ctypes.c_uint32), ("p", ctypes.POINTER(ctypes.c_char))]
def _crypt(data, lock):
    """Windows' own encryption (DPAPI), tied to the user's Windows account."""
    buf = ctypes.create_string_buffer(data, len(data)); a, b = _Blob(len(data), buf), _Blob()
    f = getattr(ctypes.windll.crypt32, "CryptProtectData" if lock else "CryptUnprotectData")
    if not f(ctypes.byref(a), None, None, None, None, 1, ctypes.byref(b)): raise OSError("Windows couldn't " + ("encrypt" if lock else "decrypt") + " the Spotify login")
    try: return ctypes.string_at(b.p, b.n)
    finally: ctypes.windll.kernel32.LocalFree(b.p)

def flat(s): return re.sub(r"[^a-z0-9]", "", s.lower())

def label(x):
    """"Roman Holiday by Fontaines D.C."; an artist or playlist is just its name."""
    who = ", ".join(a["name"] for a in x.get("artists") or [])
    return x["name"] + (f" by {who}" if who else "")

def brief(x):
    return {"name": x["name"], "uri": x["uri"], "type": x.get("type"), **({"artists": [a["name"] for a in x["artists"]]} if x.get("artists") else {}), **({"album": x["album"]["name"]} if x.get("album") else {})}

class Spotify:
    def __init__(self, store=STORE, local=None):
        self.local = local                                   # what Windows says the app on this computer plays (Smtc.now)
        self.store, self.lock, self.pending, self.access, self.lists = store, threading.Lock(), None, (None, 0.0), ([], 0.0)
        self.d, self.error = {}, None                        # client_id, refresh, since
        try:
            with open(store, "rb") as f: self.d = json.loads(_crypt(f.read(), False))
        except FileNotFoundError: pass
        except Exception as e: self.error = str(e); log.warning("spotify login: %s", e)

    # ----- login -----
    @property
    def connected(self): return bool(self.d.get("refresh"))

    def info(self):
        since = self.d.get("since")
        return {"connected": self.connected, "client_id": self.d.get("client_id", ""), "redirect": REDIRECT, "error": self.error,
                "until": since + DAYS * 86400 if since and self.connected else None}

    def _save(self):
        if not self.d:
            try: os.remove(self.store)
            except FileNotFoundError: pass
            return
        tmp = self.store + ".tmp"
        with open(tmp, "wb") as f: f.write(_crypt(json.dumps(self.d).encode(), True))
        os.replace(tmp, self.store)

    def begin(self, client_id):
        """The address to log in at."""
        client_id = str(client_id).strip()
        if not re.fullmatch(r"[0-9a-fA-F]{32}", client_id): raise SpotifyError("That isn't a Client ID. It's 32 letters and numbers, on your app's page at Spotify.")
        verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(24)
        self.pending, self.error = (client_id, verifier, state, time.time()), None
        if not self.connected and self.d.get("client_id") != client_id: self.d = {"client_id": client_id}; self._save()
        ch = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return ACCOUNTS + "/authorize?" + urllib.parse.urlencode({"client_id": client_id, "response_type": "code", "redirect_uri": REDIRECT, "scope": SCOPES,
                                                                  "code_challenge_method": "S256", "code_challenge": ch, "state": state})

    def finish(self, q):
        """What Spotify's page came back with. Only the login that was started here, once, within a day (the page may wait for you)."""
        p, self.pending = self.pending, None
        if not p or time.time() - p[3] > 86400 or not secrets.compare_digest(q.get("state", ""), p[2]):
            raise SpotifyError("This login wasn't started from the Launcher, or took too long. Click Connect again.")
        if q.get("error") or not q.get("code"): self.error = "The login was cancelled."; raise SpotifyError(self.error)
        t = self._token({"grant_type": "authorization_code", "code": q["code"], "redirect_uri": REDIRECT, "client_id": p[0], "code_verifier": p[1]})
        with self.lock:
            self.d = {"client_id": p[0], "refresh": t["refresh_token"], "since": time.time()}
            self.access, self.lists = (t["access_token"], time.time() + t.get("expires_in", 3600) - 60), ([], 0.0); self._save()
        log.info("spotify: connected")

    def forget(self):
        with self.lock: cid = self.d.get("client_id"); self.d = {"client_id": cid} if cid else {}; self.access, self.error = (None, 0.0), None; self._save()
        log.info("spotify: disconnected"); return self.info()

    def _token(self, form):
        r = urllib.request.Request(ACCOUNTS + "/api/token", urllib.parse.urlencode(form).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(r, timeout=10) as f: return json.loads(f.read())
        except urllib.error.HTTPError as e:
            try: why = json.loads(e.read())
            except Exception: why = {}
            if why.get("error") == "invalid_grant" and form["grant_type"] == "refresh_token":
                self.d.pop("refresh", None); self.error = "The login ended. Click Connect to log in again."; self._save(); raise SpotifyError(self.error) from None
            raise SpotifyError(f"Spotify's login said: {why.get('error_description') or why.get('error') or e.code}") from None
        except OSError as e: raise SpotifyError("Spotify can't be reached.") from e

    def _access(self, fresh=False):
        with self.lock:                                       # one refresh at a time: the old token may stop working
            if not self.connected: raise SpotifyError(self.error or "Spotify isn't connected. Connect it in the Launcher's Voice tab.")
            if fresh or not self.access[0] or time.time() > self.access[1]:
                t = self._token({"grant_type": "refresh_token", "refresh_token": self.d["refresh"], "client_id": self.d["client_id"]})
                if t.get("refresh_token") and t["refresh_token"] != self.d["refresh"]: self.d["refresh"] = t["refresh_token"]; self._save()
                self.access = t["access_token"], time.time() + t.get("expires_in", 3600) - 60
            return self.access[0]

    def req(self, method, path, query=None, body=None, tries=2):
        url = API + path + ("?" + urllib.parse.urlencode(query) if query else ""); token = self._access()
        for n in range(tries):
            data = json.dumps(body).encode() if body is not None else b"" if method in ("PUT", "POST") else None
            r = urllib.request.Request(url, data, {"Authorization": "Bearer " + token, "Content-Type": "application/json"}, method=method)
            try:
                with urllib.request.urlopen(r, timeout=10) as f:
                    raw = f.read()
                    try: return json.loads(raw) if raw.strip() else {}
                    except ValueError: return {}              # some player calls answer with a bare id
            except urllib.error.HTTPError as e:
                try: err = json.loads(e.read()).get("error") or {}
                except Exception: err = {}
                reason, text = (err.get("reason", ""), err.get("message", "")) if isinstance(err, dict) else ("", str(err))
                wait = int(e.headers.get("Retry-After") or 1)
                if e.code == 401 and n + 1 < tries: token = self._access(True); continue
                if e.code == 429 and reason != "QUOTA_EXCEEDED" and wait <= 4 and n + 1 < tries: time.sleep(wait); continue
                if e.code == 429: raise SpotifyError(f"Spotify wants a break of {wait} seconds.") from None
                x = SpotifyError({"PREMIUM_REQUIRED": "That needs Spotify Premium.", "NO_ACTIVE_DEVICE": "Spotify isn't open anywhere."}.get(reason) or f"Spotify said {e.code}: {text or 'no reason'}")
                x.code = e.code; raise x from None
            except OSError as e: raise SpotifyError("Spotify can't be reached.") from e

    # ----- finding -----
    def search(self, q, kinds="track", limit=5):
        return self.req("GET", "/search", {"q": q[:250], "type": kinds, "limit": max(1, min(10, limit)), **({"best_match": "true"} if "," in kinds else {})})

    def track(self, what):
        """A song by name, "X by Y", or its link."""
        m = re.search(r"track[:/]([A-Za-z0-9]{22})", what)
        if m: return self.req("GET", "/tracks/" + m[1])
        items = [x for x in self.search(what)["tracks"]["items"] if x]
        if not items and " by " in what:
            a, b = what.rsplit(" by ", 1); items = [x for x in self.search(f"{a} {b}")["tracks"]["items"] if x]
        if not items: raise SpotifyError(f"I couldn't find {what}.")
        return items[0]

    def playlists(self, fresh=False):
        if fresh or time.time() - self.lists[1] > 300:
            got, off = [], 0
            while off < 1000:
                p = self.req("GET", "/me/playlists", {"limit": 50, "offset": off}); got += [x for x in p["items"] if x]; off += 50
                if not p.get("next"): break
            self.lists = got, time.time()
        return self.lists[0]

    def playlist(self, name, least=0.72):
        """One of your own lists, as it's called out loud ("gym" finds "Gym 2026")."""
        m = re.search(r"playlist[:/]([A-Za-z0-9]{22})", name)
        for fresh in (False, True):
            got = self.playlists(fresh)
            if m: hit = [x for x in got if x["id"] == m[1]]
            else:
                want = flat(re.sub(r"^(my|the)\s+|\s+playlist$", "", name.strip(), flags=re.I))
                if not want: break
                hit = [x for x in got if flat(x["name"]) == want] or [x for x in got if flat(x["name"]).startswith(want)] or [x for x in got if len(want) > 3 and want in flat(x["name"])]
                if not hit:
                    names = {flat(x["name"]): x for x in got if flat(x["name"])}
                    hit = [names[n] for n in difflib.get_close_matches(want, names, 1, least)]
            if hit: return hit[0]
        return None

    def songs_in(self, pl, limit=1000):
        got, off = [], 0
        while off < limit:
            p = self.req("GET", f"/playlists/{pl['id']}/items", {"limit": 100, "offset": off}); off += 100
            got += [t for x in p["items"] if (t := x.get("item") or x.get("track")) and t.get("uri")]
            if not p.get("next"): break
        return got[:limit]

    # ----- playing -----
    def device(self, name=None):
        """Where to play: the named one, else the active one, else this computer (opens the app if it isn't there)."""
        for n in range(12):
            ds = [d for d in self.req("GET", "/me/player/devices").get("devices", []) if d.get("id") and not d.get("is_restricted")]
            if name:
                kind = {"phone": "smartphone", "computer": "computer", "laptop": "computer", "pc": "computer", "tv": "tv", "speaker": "speaker"}.get(name.lower())
                for d in ds:
                    if flat(name) in flat(d["name"]) or kind == d["type"].lower(): return d
                if kind != "computer": raise SpotifyError(f"I can't see {name} in Spotify. Open Spotify there first.")
            else:
                for d in ds:
                    if d.get("is_active"): return d
            here = [d for d in ds if flat(d["name"]) == flat(socket.gethostname())] or [d for d in ds if d["type"].lower() == "computer"]
            if here: return here[0]
            if n == 0: os.startfile("spotify:")
            time.sleep(1.5)
        raise SpotifyError("Spotify doesn't open.")

    def _start(self, body, device=None): self.req("PUT", "/me/player/play", {"device_id": self.device(device)["id"]}, body)

    def play(self, what, device=None, shuffle=None):
        """Plays a song, artist, album or playlist by name or link. Your own playlists win when "playlist" is said."""
        what = what.strip(); x = None; m = re.search(r"(album|artist|playlist)[:/]([A-Za-z0-9]{22})", what)
        if m: x = {"name": what, "uri": f"spotify:{m[1]}:{m[2]}", "type": m[1]}
        elif "track:" in what or "/track/" in what: x = self.track(what)
        elif re.search(r"\bplaylist$", what, re.I) or re.match(r"my ", what, re.I): x = self.playlist(what)
        if not x:
            q = re.sub(r"^(the )?(song|album|artist|playlist) |\bplaylist$", "", what, flags=re.I).strip() or what
            got = self.search(q, "track,artist,album,playlist"); first = lambda k: [i for i in (got.get(k) or {}).get("items") or [] if i]
            named = next((k for k in ("album", "artist", "playlist") if re.match(rf"(the )?{k} ", what, re.I) or k == "playlist" and re.search(r"\bplaylist$", what, re.I)), None)
            who = [a for a in first("artists") if flat(a["name"]) == flat(q)]
            best = [i for i in (got.get("best_match") or {}).get("items") or [] if i and i.get("type") in ("track", "artist", "album", "playlist")]
            x = next(iter((first(named + "s") if named else []) or who or best or first("tracks") or first("artists") or first("albums")), None)
            if not x: raise SpotifyError(f"I couldn't find {what}.")
        dev = self.device(device)
        if shuffle is not None: self._quietly("PUT", "/me/player/shuffle", {"state": str(bool(shuffle)).lower(), "device_id": dev["id"]})
        # a song starts inside its album, so something follows it
        body = {"context_uri": x["uri"]} if x["type"] != "track" else {"context_uri": x["album"]["uri"], "offset": {"uri": x["uri"]}} if (x.get("album") or {}).get("uri") else {"uris": [x["uri"]]}
        try: self.req("PUT", "/me/player/play", {"device_id": dev["id"]}, body)
        except SpotifyError:
            if "offset" not in body: raise
            self.req("PUT", "/me/player/play", {"device_id": dev["id"]}, {"uris": [x["uri"]]})
        return {"playing": label(x), "uri": x["uri"], "type": x["type"], "on": dev["name"]}

    def _quietly(self, *a):
        try: self.req(*a)
        except SpotifyError as e: log.debug("spotify: %s", e)

    def current(self):
        """Spotify's server can stay stuck on an old song of this computer's app (seen 40 minutes behind), so for this
        computer Windows decides. Another device's song only the server knows."""
        p = self.req("GET", "/me/player", {"additional_types": "track,episode"}); t = p.get("item"); dev = (p.get("device") or {}).get("name")
        w = self.local() if self.local and (not dev or flat(dev) == flat(socket.gethostname())) else None
        if not w or not w.get("title"): return p, t
        p["is_playing"] = w["playing"]
        if not (t and self._same(t, w)): t = self._find(w)
        return p, t

    @staticmethod
    def _same(t, w):
        if t["name"].strip().lower() != w["title"].strip().lower(): return False
        a = w.get("artist", "").strip().lower(); return not a or any(x["name"].strip().lower() in a for x in t.get("artists") or [])

    def _find(self, w):
        """The song Windows names, on Spotify. Only an exact match counts: it may be about to go into a playlist."""
        for q in (f'track:"{w["title"]}" artist:"{w["artist"]}"', f'{w["title"]} {w["artist"]}'):
            hit = [x for x in self.search(q, limit=10)["tracks"]["items"] if x and self._same(x, w)]
            if hit: return next((x for x in hit if (x.get("album") or {}).get("name", "").lower() == (w.get("album") or "").lower()), hit[0])
        return {"name": w["title"], "uri": None, "type": "unknown", "artists": [{"name": w["artist"]}] if w.get("artist") else []}

    def _this(self):
        t = self.current()[1]
        if t and t.get("type") == "unknown": raise SpotifyError(f"I can't tell which {t['name']} on Spotify this is.")
        if not t or t.get("type") != "track": raise SpotifyError("There's no song playing.")
        return t

    def queue(self, what):
        t = self.track(what); self.req("POST", "/me/player/queue", {"uri": t["uri"], "device_id": self.device()["id"]}); return {"queued": label(t), "uri": t["uri"]}

    def move_to(self, device):
        d = self.device(device); self.req("PUT", "/me/player", None, {"device_ids": [d["id"]], "play": True}); return {"on": d["name"]}

    def like(self):
        t = self._this(); self.req("PUT", "/me/library", {"uris": t["uri"]}); return {"liked": label(t)}

    # ----- playlists -----
    def _mine(self, name):
        pl = self.playlist(name)
        if not pl: raise SpotifyError(f"You have no playlist called {name}.")
        return pl

    def add(self, name, songs, create=False, again=False):
        """songs: names, links, or "this" for what's playing. Songs already in the list are skipped."""
        pl, made = self.playlist(name, 0.72 if not create else 0.97), False
        if not pl and create: pl, made = self.req("POST", "/me/playlists", None, {"name": name, "public": False}), True; self.lists = ([], 0.0)
        if not pl: raise SpotifyError(f"You have no playlist called {name}.")
        have = set() if made or again else {t["uri"] for t in self.songs_in(pl)}; new, there, missing = [], [], []
        for s in songs:
            try: t = self._this() if s.strip().lower() == "this" else self.track(s)
            except SpotifyError as e:
                if len(songs) == 1: raise
                missing.append(s); continue
            if t["uri"] in have: there.append(label(t))
            else: new.append(t); have.add(t["uri"])
        for i in range(0, len(new), 100): self.req("POST", f"/playlists/{pl['id']}/items", None, {"uris": [t["uri"] for t in new[i:i + 100]]})
        return {"playlist": pl["name"], "uri": pl["uri"], "created": made, "added": [label(t) for t in new], "already_there": there, "not_found": missing}

    def remove(self, name, songs):
        pl = self._mine(name); have = self.songs_in(pl); out, missing = [], []
        for s in songs:
            if s.strip().lower() == "this": u = self._this()["uri"]; hit = [t for t in have if t["uri"] == u]
            elif m := re.search(r"track[:/]([A-Za-z0-9]{22})", s): hit = [t for t in have if t["uri"].endswith(m[1])]
            else:
                hit = [t for t in have if flat(s) in (flat(t["name"]), flat(label(t)), flat(t["name"] + " " + " ".join(a["name"] for a in t.get("artists") or [])))]
            if hit and len({t["uri"] for t in hit}) == 1: out.append(hit[0])
            else: missing.append(s + (" (several match, use the link)" if hit else ""))
        for i in range(0, len(out), 100): self.req("DELETE", f"/playlists/{pl['id']}/items", None, {"items": [{"uri": t["uri"]} for t in out[i:i + 100]]})
        return {"playlist": pl["name"], "removed": [label(t) for t in out], "not_found": missing}

    # ----- one door for the web server and Claude -----
    def do(self, d):
        a, n = d.get("action"), max(1, min(50, int(d.get("limit") or 20))); songs = d.get("songs") or []
        songs = [songs] if isinstance(songs, str) else [str(s) for s in songs]
        if a == "now":
            p, t = self.current()
            return {"playing": bool(p.get("is_playing")), "song": brief(t) if t else None, "on": (p.get("device") or {}).get("name"), "volume": (p.get("device") or {}).get("volume_percent")}
        if a == "search":
            got = self.search(d["q"], d.get("kinds") or "track,artist,album,playlist", n); return {k: [brief(x) for x in v["items"] if x] for k, v in got.items() if isinstance(v, dict) and v.get("items")}
        if a == "play": return self.play(d["q"], d.get("device"), d.get("shuffle"))
        if a == "queue": return {"queued": [self.queue(s)["queued"] for s in songs]}
        if a == "devices": return {"devices": [{k: x.get(k) for k in ("name", "type", "is_active")} for x in self.req("GET", "/me/player/devices").get("devices", [])]}
        if a == "move": return self.move_to(d["device"])
        if a == "like": return self.like()
        if a == "playlists": return {"playlists": [{"name": x["name"], "uri": x["uri"], "songs": (x.get("items") or x.get("tracks") or {}).get("total"), "by": (x.get("owner") or {}).get("display_name")} for x in self.playlists(True)]}
        if a == "songs": pl = self._mine(d["playlist"]); return {"playlist": pl["name"], "songs": [brief(t) for t in self.songs_in(pl)]}
        if a == "add": return self.add(d["playlist"], songs, bool(d.get("create")))
        if a == "remove": return self.remove(d["playlist"], songs)
        if a == "top": return {"top": [brief(x) for x in self.req("GET", "/me/top/" + ("artists" if d.get("kinds") == "artists" else "tracks"), {"time_range": d.get("range") if d.get("range") in ("short_term", "medium_term", "long_term") else "medium_term", "limit": n})["items"]]}
        if a == "recent": return {"recent": [{**brief(x["track"]), "at": x["played_at"]} for x in self.req("GET", "/me/player/recently-played", {"limit": n})["items"]]}
        raise SpotifyError(f"unknown action {a}")
