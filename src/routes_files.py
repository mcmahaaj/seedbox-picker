# --------------------------------------------------------------------------
# Web app
# --------------------------------------------------------------------------

app = Flask(__name__)


# Who may use the app. Three locks, checked on every request:
#  1. Network: only this PC, the home network (private addresses) and Tailscale
#     (100.64.0.0/10, fd7a:115c:a1e0::/48). Anything from the public internet is refused,
#     even if a router port is forwarded by mistake.
#  2. Host name: refuses look-alike web addresses, so a web page you visit can't
#     use your browser to reach the app ("DNS rebinding").
#  3. PIN: once set (⚙ Settings), every device except this PC must enter it. Tailscale
#     devices (your phone away from home) are refused until a PIN is set.
_NET_HOME = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "169.254.0.0/16", "fe80::/10", "fc00::/7")]
_NET_TAILSCALE = [ipaddress.ip_network(n) for n in ("100.64.0.0/10", "fd7a:115c:a1e0::/48")]
_LOGIN_FAILS = {}            # ip -> [times of wrong PINs]
_LOGIN_MAX_FAILS = 5         # wrong PINs allowed per 15 minutes, per device
_SESSION_KEY_PATH = os.path.join(APP_DIR, "session.key")


def _client_ip():
    try:
        ip = ipaddress.ip_address((request.remote_addr or "").split("%")[0])
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def client_kind():
    """'local' (this PC), 'home', 'tailscale' or 'outside'."""
    ip = _client_ip()
    if ip is None:
        return "outside"
    if ip.is_loopback:
        return "local"
    if any(ip in n for n in _NET_TAILSCALE):
        return "tailscale"
    if any(ip in n for n in _NET_HOME):
        return "home"
    return "outside"


def _host_ok():
    host = (request.host or "").lower()
    if host.startswith("["):                         # [::1]:8765
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:                       # name:8765
        host = host.split(":", 1)[0]
    if not host:
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if "." not in host:                              # localhost, PLEXPC, a MagicDNS short name
        return True
    if host.endswith((".ts.net", ".local", ".lan", ".home", ".home.arpa", ".localdomain")):
        return True
    return host in [h.lower() for h in CFG.get("allowed_hosts") or []]


def _session_key():
    try:
        with open(_SESSION_KEY_PATH, "rb") as f:
            k = f.read()
        if len(k) >= 32:
            return k
    except OSError:
        pass
    k = secrets.token_bytes(32)
    with open(_SESSION_KEY_PATH, "wb") as f:
        f.write(k)
    return k


def _pin_token(pin):
    """What the login cookie holds: proof of the PIN, never the PIN itself. Changing the PIN logs everyone out."""
    return hmac.new(_session_key(), ("pin:" + pin).encode(), hashlib.sha256).hexdigest()


def _logged_in():
    pin = CFG.get("access_pin")
    tok = request.cookies.get("auth") or ""
    if tok and hmac.compare_digest(tok, _pin_token(pin)):
        return True
    hdr = request.headers.get("X-Pin") or ""
    return bool(hdr) and hmac.compare_digest(hdr, pin)


@app.before_request
def check_access():
    kind = client_kind()
    if kind == "outside":
        abort(403, "Seedbox Picker only answers this PC, your home network and Tailscale.")
    if not _host_ok():
        abort(403, "Unknown web address for Seedbox Picker. Open it by IP address, PC name or Tailscale name.")
    if kind == "local" or request.path == "/api/login":
        return
    if not CFG.get("access_pin"):
        if kind == "tailscale":
            if request.path.startswith("/api/"):
                abort(403, "Set an access PIN first: ⚙ Settings → Phone & remote access, on a PC at home.")
            return ("<h2 style='font-family:sans-serif'>Seedbox Picker is locked</h2>"
                    "<p style='font-family:sans-serif'>For your safety it won't open over Tailscale until you set an "
                    "access PIN. On a PC at home, open the app, then ⚙ Settings → Phone &amp; remote access.</p>", 403)
        return
    if _logged_in():
        return
    if request.path.startswith("/api/"):
        abort(401)


@app.post("/api/login")
def login():
    pin = str((request.get_json(silent=True) or {}).get("pin") or "")
    real = CFG.get("access_pin") or ""
    if not real:
        return jsonify(ok=True)
    ip = request.remote_addr or "?"
    now = time.time()
    fails = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 900]
    _LOGIN_FAILS[ip] = fails
    if len(fails) >= _LOGIN_MAX_FAILS:
        return jsonify(ok=False, error="Too many wrong PINs. Try again in 15 minutes."), 429
    if pin and hmac.compare_digest(pin, real):
        _LOGIN_FAILS.pop(ip, None)
        resp = jsonify(ok=True)
        resp.set_cookie("auth", _pin_token(real), httponly=True, samesite="Strict", max_age=60 * 60 * 24 * 30)
        resp.delete_cookie("pin")  # older versions kept the PIN itself in a cookie
        return resp
    fails.append(now)
    time.sleep(1)
    return jsonify(ok=False, error="Wrong PIN."), 401


@app.get("/api/config")
def api_config():
    return jsonify(
        root=CFG["seedbox"]["remote_root"],
        start=CFG["seedbox"]["downloads_dir"],
        can_add=bool(CFG["seedbox"]["watch_dir"] or (CFG.get("rutorrent") or {}).get("url")),
        libraries=[{"name": n, "folders": [folder_info(p) for p in lib["paths"]]}
                   for n, lib in CFG["libraries"].items()],
        pin_required=bool(CFG.get("access_pin")),
    )


@app.get("/api/list")
def api_list():
    path = safe_remote(request.args.get("path", ""))
    remote = connect()
    try:
        entries = [e for e in remote.list(path) if not e["name"].startswith(".")]
        entries.sort(key=lambda x: x["mtime"] or 0, reverse=True)
        return jsonify(path=path, entries=entries)
    finally:
        remote.close()


def real_path(p):
    """A mapped network drive (e.g. Z:) can look missing to a program started in the
    background until Explorer reconnects it. Fall back to the share's own address
    (\\\\server\\share), which Windows stores under HKCU\\Network\\<letter>."""
    if not p or os.path.isdir(p) or os.name != "nt" or len(p) < 2 or p[1] != ":":
        return p
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Network\\" + p[0].upper()) as k:
            unc = winreg.QueryValueEx(k, "RemotePath")[0]
        alt = unc.rstrip("\\") + p[2:]
        if os.path.isdir(alt) or os.path.isdir(unc):
            return alt
    except OSError:
        pass
    return p


def folder_info(p):
    try:
        u = shutil.disk_usage(real_path(p))
        return {"path": p, "ok": True, "free": u.free, "total": u.total}
    except OSError:
        return {"path": p, "ok": False, "free": 0, "total": 0}


def resolve_dest(library, folder, subfolder):
    """Destination must be one of the library's configured folders, optionally
    plus a subfolder (e.g. a show name) made only of safe names."""
    if library not in CFG["libraries"]:
        abort(400, "Unknown library")
    if folder not in CFG["libraries"][library]["paths"]:
        abort(400, "That folder is not part of this library in config.json")
    if not os.path.isdir(real_path(folder)):
        abort(400, f"Folder not available right now: {folder}")
    parts = [p for p in (subfolder or "").replace("\\", "/").split("/") if p.strip()]
    return os.path.join(folder, *[safe_local_name(p) for p in parts])


@app.get("/api/subfolders")
def api_subfolders():
    library, folder = request.args.get("library"), request.args.get("folder")
    base = real_path(resolve_dest(library, folder, request.args.get("in", "")))
    if not os.path.isdir(base):
        return jsonify(folders=[], exists=False)
    names = sorted((e.name for e in os.scandir(base) if e.is_dir()), key=str.lower)
    eps = {}
    if request.args.get("in") and library_kind(library) in ("tv", "anime"):
        for nm in names:  # which episodes each season folder already holds
            got = {}
            _scan_show_folder(os.path.join(base, nm), lambda s, e: got.setdefault(s, set()).add(e), 1, _season_of_folder(nm))
            allep = sorted(set().union(*got.values())) if got else []
            if allep:
                eps[nm] = {"n": len(allep), "runs": _ep_runs(allep), "eps": allep}
    return jsonify(folders=names, exists=True, eps=eps)


def _norm_title(n):
    import re
    n = re.sub(r"[\(\[]?\b(19|20)\d{2}\b[\)\]]?", " ", n.lower())
    return re.sub(r"[^a-z0-9]+", "", n.replace("&", "and"))


@app.get("/api/find_show")
def api_find_show():
    """Which of this library's drives already has a folder for this show, and its season folders."""
    library, name = request.args.get("library"), request.args.get("name") or ""
    if library not in CFG["libraries"]:
        abort(400, "Unknown library")
    want = _norm_title(name)
    if not want:
        return jsonify(matches=[])
    out = []
    for folder in CFG["libraries"][library]["paths"]:
        base = real_path(folder)
        try:
            entries = [e for e in os.scandir(base) if e.is_dir()]
        except OSError:
            continue
        for e in entries:
            have = _norm_title(e.name)
            if have == want or (len(want) >= 6 and have.startswith(want)):
                try:
                    seasons = sorted((x.name for x in os.scandir(e.path) if x.is_dir()), key=str.lower)
                except OSError:
                    seasons = []
                out.append({"folder": folder, "show": e.name, "seasons": seasons, "exact": have == want})
    out.sort(key=lambda m: not m["exact"])
    return jsonify(matches=out)


# Plex PC search: a small cached index of every library drive's top-level folders,
# so typing a name finds where a show or movie already lives, even split across drives.
PLEX_INDEX = {}            # path -> {"t": time, "names": [...]} ; names None = drive offline
PLEX_INDEX_LOCK = threading.Lock()
PLEX_INDEX_TTL = 300
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts", ".webm", ".mpg", ".mpeg",
             ".mp3", ".m4a", ".m4b", ".flac", ".aac", ".ogg", ".opus", ".epub", ".pdf"}


def _scan_top(path):
    """Top-level entries of one library folder: [(name, is_dir)]."""
    base = real_path(path)
    out = []
    with os.scandir(base) as it:
        for e in it:
            if e.name.startswith((".", "$")) or e.name.lower() in ("system volume information", "recycler"):
                continue
            try:
                out.append((e.name, e.is_dir()))
            except OSError:
                pass
    return out


def plex_index(refresh=False):
    """{folder path: [(name, is_dir)] or None if offline}. Scans drives in parallel and gives up
    on a drive after a few seconds, so a sleeping or disconnected drive never stalls the search."""
    from concurrent.futures import ThreadPoolExecutor, wait
    paths = []
    for lib in CFG["libraries"].values():
        for p in lib["paths"]:
            if p not in paths:
                paths.append(p)
    now = time.time()
    with PLEX_INDEX_LOCK:
        todo = [p for p in paths if refresh or p not in PLEX_INDEX or now - PLEX_INDEX[p]["t"] > PLEX_INDEX_TTL]
    if todo:
        pool = ThreadPoolExecutor(max_workers=min(8, len(todo)))
        futs = {pool.submit(_scan_top, p): p for p in todo}
        wait(futs, timeout=6)
        with PLEX_INDEX_LOCK:
            for f, p in futs.items():
                names = None
                if f.done() and not f.exception():
                    names = f.result()
                # offline drives are retried sooner than the normal cache time
                PLEX_INDEX[p] = {"t": now if names is not None else now - PLEX_INDEX_TTL + 30, "names": names}
        pool.shutdown(wait=False)
    with PLEX_INDEX_LOCK:
        return {p: (PLEX_INDEX.get(p) or {}).get("names") for p in paths}


def _words(s):
    import re
    return re.findall(r"[a-z0-9]+", s.lower().replace("&", " and ").replace("'", ""))


def _media_count(path):
    n = 0
    try:
        for root, dirs, files in os.walk(path):
            n += sum(1 for f in files if os.path.splitext(f)[1].lower() in VIDEO_EXT)
            if n > 2000:
                break
    except OSError:
        pass
    return n


@app.get("/api/plex_search")
def api_plex_search():
    """Find folders (shows, movies, artists...) on every Plex library drive whose name matches."""
    q = (request.args.get("q") or "").strip()
    index = plex_index(refresh=request.args.get("refresh") == "1")
    offline = [p for p, names in index.items() if names is None]
    qw = _words(q)
    if not qw:
        return jsonify(groups=[], offline=offline)
    qs = "".join(qw)
    hits = []
    for libname, lib in CFG["libraries"].items():
        tv = any(k in libname.lower() for k in ("tv", "show", "anime", "series"))
        for folder in lib["paths"]:
            for name, is_dir in index.get(folder) or []:
                nw = _words(name)
                ns = "".join(nw)
                if not (qs in ns or all(any(w.startswith(x) for w in nw) for x in qw)):
                    continue
                score = 0 if _norm_title(name) == _norm_title(q) else 1 if ns.startswith(qs) else 2
                hits.append({"library": libname, "folder": folder, "name": name, "dir": is_dir,
                             "tv": tv, "score": score})
    hits.sort(key=lambda h: (h["score"], _norm_title(h["name"]), h["name"].lower()))
    # group the same title together, so a show split over several drives reads as one entry
    groups, order = {}, []
    for h in hits:
        key = (h["library"], _norm_title(h["name"]) or h["name"].lower())
        if key not in groups:
            if len(order) >= 25:
                continue
            groups[key] = {"title": h["name"], "library": h["library"], "tv": h["tv"], "places": []}
            order.append(key)
        groups[key]["places"].append(h)
    out = []
    for key in order:
        g = groups[key]
        detail = len(out) < 12  # look inside only the best matches, to stay quick on network drives
        places = []
        for h in g["places"]:
            p = {"folder": h["folder"], "name": h["name"], "dir": h["dir"], "subs": []}
            if h["dir"] and detail:
                full = os.path.join(real_path(h["folder"]), h["name"])
                try:
                    subs = sorted((e.name for e in os.scandir(full) if e.is_dir()), key=str.lower)
                except OSError:
                    subs = []
                if g["tv"]:
                    p["subs"] = [{"name": s, "files": _media_count(os.path.join(full, s))} for s in subs]
                    loose = 0
                    try:
                        loose = sum(1 for e in os.scandir(full) if e.is_file()
                                    and os.path.splitext(e.name)[1].lower() in VIDEO_EXT)
                    except OSError:
                        pass
                    p["files"] = loose + sum(s["files"] for s in p["subs"])
                else:
                    p["subs"] = [{"name": s} for s in subs]
                    p["files"] = _media_count(full)
            places.append(p)
        out.append({"title": g["title"], "library": g["library"], "tv": g["tv"], "places": places})
    return jsonify(groups=out, offline=offline)


@app.get("/api/check")
def api_check():
    """Before copying: which picked items already exist in the chosen destination?"""
    library = request.args.get("library")
    dest = resolve_dest(library, request.args.get("folder"), request.args.get("subfolder"))
    out = []
    for p in request.args.getlist("path"):
        p = safe_remote(p)
        target = os.path.join(dest, safe_local_name(posixpath.basename(p)))
        out.append({"path": p, "exists": os.path.exists(target), "target": target})
    return jsonify(items=out, dest=dest, free=folder_info(request.args.get("folder"))["free"])


@app.post("/api/copy")
def api_copy():
    body = request.get_json(force=True)
    library = body.get("library")
    dest = resolve_dest(library, body.get("folder"), body.get("subfolder"))
    items = [safe_remote(p) for p in body.get("paths", [])]
    if not items:
        abort(400, "Nothing picked")
    torrents, _ = rutorrent_list()
    unfinished = {t["name"] for t in (torrents or []) if not t["complete"]}
    busy = [p for p in items if posixpath.basename(p) in unfinished]
    if busy:
        abort(400, "Still downloading on the seedbox: " + ", ".join(posixpath.basename(p) for p in busy))
    job = new_job(items, library, dest)
    job["manual"] = True
    save_resume()
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return jsonify(job_id=job["id"])


@app.get("/api/jobs")
def api_jobs():
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["started"], reverse=True)[:20]
        return jsonify(jobs=jobs)


@app.post("/api/jobs/<job_id>/plex_scan")
def api_job_plex_scan(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "done":
        abort(404, "That copy isn't finished (or is gone after a restart).")
    job["plex_scan"] = {"ok": None, "msg": "Asking Plex to scan the new files..."}
    threading.Thread(target=plex_refresh, args=(job, job["library"]), daemon=True).start()
    return jsonify(ok=True)


