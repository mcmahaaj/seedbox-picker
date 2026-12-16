# --------------------------------------------------------------------------
# First-run setup: when there's no config.json yet, serve a setup page on this
# PC only (127.0.0.1), test each connection, then write config.json and the
# saved passwords. An existing config.json is never touched by this.
# --------------------------------------------------------------------------

setup_app = Flask("seedbox_picker_setup")
SETUP_PORTS = {"ftps": 21, "ftp": 21, "sftp": 22}


def _setup_cfg(b, proto=None, port=None):
    """Build a config dict from the setup form (no passwords in it)."""
    proto = (proto or b.get("protocol") or "ftps").lower()
    if proto not in SETUP_PORTS:
        abort(400, "Connection type must be FTPS, SFTP or FTP")
    host = (b.get("host") or "").strip()
    host = host.split("://")[-1].split("@")[-1].strip("/").split("/")[0]
    if ":" in host:
        host = host.split(":")[0]
    if not host or " " in host:
        abort(400, "Enter your seedbox's server address, e.g. yourname.seedbox.example")
    try:
        port = int(port or b.get("port") or SETUP_PORTS[proto])
    except ValueError:
        abort(400, "The port must be a number")
    user = (b.get("username") or "").strip()
    if not user:
        abort(400, "Enter your seedbox username")
    return {"seedbox": {"protocol": proto, "host": host, "port": port, "username": user, "remote_root": "/",
                        "allow_untrusted_certificate": bool(b.get("untrusted")),
                        "downloads_dir": (b.get("downloads_dir") or "").strip() or "/",
                        "watch_dir": (b.get("watch_dir") or "").strip(),
                        "home": (b.get("home") or "").strip(),
                        "seedbox_base": (b.get("seedbox_base") or "").strip()},
            "libraries": {}, "rutorrent": {}, "prowlarr": {}}


def _try_connect(b, proto, port):
    global CFG, PASSWORD
    CFG = _setup_cfg(b, proto, port)
    PASSWORD = b.get("password") or ""
    return connect()


def _friendly_conn_error(ex, host, proto, port):
    t = str(ex)
    if t.startswith("530") or "Login incorrect" in t or "Authentication failed" in t or type(ex).__name__ == "AuthenticationException":
        return "login", "The seedbox said the username or password isn't right. Check them (they're case-sensitive)."
    if "CERTIFICATE_VERIFY_FAILED" in t or "certificate" in t.lower():
        return "cert", ("Connected, but the seedbox uses its own security certificate (common for seedboxes). "
                        "Tick “Trust my seedbox’s own security certificate” below if this is your seedbox.")
    if "timed out" in t or "getaddrinfo" in t or "Name or service" in t or "refused" in t.lower():
        return "reach", f"Couldn't reach {host} on port {port} ({proto.upper()}). Check the address and port."
    return "other", f"{proto.upper()} on port {port}: {t}"


def _setup_connect(b):
    """Connect with what the form says; with protocol "auto", try FTPS, SFTP and FTP in turn."""
    if not (b.get("password") or ""):
        abort(400, "Enter your seedbox password")
    proto = (b.get("protocol") or "auto").lower()
    tries = [(proto, b.get("port"))] if proto != "auto" else (
        [("ftps", b.get("port") or 21), ("sftp", b.get("port") or 22), ("ftp", b.get("port") or 21)]
        if b.get("port") else [("ftps", 21), ("sftp", 22), ("ftp", 21)])
    errors = []
    for pr, pt in tries:
        try:
            r = _try_connect(b, pr, pt)
            r.list("/")
            return r
        except Exception as ex:
            kind, msg = _friendly_conn_error(ex, CFG["seedbox"]["host"] if CFG else "", pr, CFG["seedbox"]["port"] if CFG else pt)
            if kind in ("login", "cert"):
                abort(400, json.dumps({"kind": kind, "msg": msg}))
            errors.append(msg)
    abort(400, json.dumps({"kind": "reach", "msg": errors[0] if len(errors) == 1 else
                           "Couldn't connect with FTPS, SFTP or FTP. Check the server address (and the port, if your provider gave one)."}))


def _seedbox_folders(r, depth2=40):
    top = [e for e in r.list("/") if e["dir"] and not e["name"].startswith(".")]
    folders = [e["path"] for e in top]
    for e in top[:30]:
        try:
            folders += [c["path"] for c in r.list(e["path"]) if c["dir"] and not c["name"].startswith(".")][:depth2]
        except Exception:
            pass
    return sorted(folders, key=str.lower)


@setup_app.errorhandler(Exception)
def setup_error(ex):
    from werkzeug.exceptions import HTTPException
    if isinstance(ex, HTTPException):
        return jsonify(error=ex.description), ex.code
    print(f"[setup] {ex!r}")
    return jsonify(error=f"Something went wrong: {ex}"), 500


@setup_app.get("/pix.svg")
def setup_pix():
    return Response(PIX_SVG, mimetype="image/svg+xml")


@setup_app.get("/icon.svg")
def setup_icon():
    return Response(ICON_SVG, mimetype="image/svg+xml")


@setup_app.get("/")
def setup_page():
    return Response(SETUP_PAGE, mimetype="text/html")


def _lan_ip():
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; this just picks the LAN interface
            return s.getsockname()[0]
    except OSError:
        return ""


def _plex_libraries():
    """Plex Media Server on this PC: its libraries and their folders."""
    tok = _plex_token()
    req = urllib.request.Request("http://127.0.0.1:32400/library/sections",
                                 headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            secs = json.loads(r.read().decode("utf-8", "replace")).get("MediaContainer", {}).get("Directory", [])
    except Exception:
        return None
    out = []
    for s_ in secs:
        paths = [loc.get("path") for loc in s_.get("Location") or [] if loc.get("path")]
        if paths and s_.get("type") in ("movie", "show", "artist"):
            out.append({"name": s_.get("title") or "Library", "type": s_.get("type"), "paths": paths,
                        "section": str(s_.get("key") or ""), "ok": [os.path.isdir(real_path(p)) for p in paths]})
    return out


@setup_app.get("/api/setup/detect")
def setup_detect():
    key, port = _prowlarr_local()
    plex = _plex_libraries()
    return jsonify(windows=IS_WINDOWS, lan_ip=_lan_ip(), plex=plex,
                   prowlarr={"found": bool(key), "url": f"http://127.0.0.1:{port}" if key else ""})


@setup_app.post("/api/setup/seedbox")
def setup_seedbox():
    r = _setup_connect(request.get_json(force=True) or {})
    try:
        folders = _seedbox_folders(r)
    finally:
        r.close()
    sd = CFG["seedbox"]
    low = {f.lower(): f for f in folders}
    downloads = next((low[k] for k in ("/files", "/downloads", "/data", "/torrents") if k in low), "/")
    watch = next((f for f in folders if posixpath.basename(f).lower() in ("watch", "torrents_blackhole", "blackhole", "autoadd")), "")
    return jsonify(ok=True, protocol=sd["protocol"], port=sd["port"], host=sd["host"], folders=folders,
                   downloads_dir=downloads, watch_dir=watch)


def _guess_home(default_dir, folders):
    """The torrent app saves to e.g. /home/bob/files/Movies; over FTP that's /files/Movies, so home is /home/bob."""
    d = (default_dir or "").rstrip("/")
    for f in sorted(folders, key=len, reverse=True):
        if f != "/" and d.endswith(f.rstrip("/")):
            return d[: len(d) - len(f.rstrip("/"))] or "/"
    return ""


def _client_default_dir():
    t = client_type()
    try:
        if t == "qbittorrent":
            return _qbit("/api/v2/app/defaultSavePath").decode().strip()
        if t == "deluge":
            return (_deluge("core.get_config_value", "download_location") or "").strip()
        if t == "transmission":
            return (_transmission("session-get", {}).get("download-dir") or "").strip()
    except Exception:
        pass
    return ""


def _pick_scheme(host_path):
    """'myseedbox.example/rutorrent' -> https:// if that answers, else http://."""
    for scheme in ("https://", "http://"):
        try:
            urllib.request.urlopen(urllib.request.Request(scheme + host_path, method="HEAD"), timeout=6).close()
            return scheme + host_path
        except urllib.error.HTTPError:
            return scheme + host_path  # it answered (maybe asking for a login): right scheme
        except Exception:
            continue
    return "https://" + host_path


def _detect_client_type(url):
    """Work out which torrent app lives at this address."""
    u = url.lower()
    if "rutorrent" in u:
        return "rutorrent"
    for t, path in (("qbittorrent", "/api/v2/app/webapiVersion"), ("transmission", "/transmission/rpc"),
                    ("deluge", "/json"), ("rutorrent", "/plugins/httprpc/action.php")):
        try:
            req = urllib.request.Request(url.rstrip("/") + path, method="POST" if t in ("deluge", "rutorrent") else "GET",
                                         data=b"{}" if t == "deluge" else (b"mode=list" if t == "rutorrent" else None))
            with urllib.request.urlopen(req, timeout=6) as r:
                body = r.read(400)
            if t == "deluge" and b'"id"' not in body:
                continue
            return t
        except urllib.error.HTTPError as ex:
            if t == "transmission" and ex.code == 409:
                return t
            if t == "qbittorrent" and ex.code == 403:
                return t
            if t == "rutorrent" and ex.code == 401:
                return t
        except Exception:
            continue
    return ""


@setup_app.post("/api/setup/client")
def setup_client():
    global RUTORRENT_PASSWORD
    b = request.get_json(force=True) or {}
    t = (b.get("client_type") or "").lower()
    url = (b.get("rt_url") or "").strip().rstrip("/")
    if t == "none" or not url:
        return jsonify(ok=True, msg="Skipped", type="none")
    if not url.startswith(("http://", "https://")):
        url = _pick_scheme(url)
    r = _setup_connect(b)
    try:
        folders = _seedbox_folders(r)
    finally:
        r.close()
    if t in ("", "auto"):
        t = _detect_client_type(url)
        if not t:
            abort(400, json.dumps({"kind": "detect", "msg": "Couldn't tell which torrent app that is. Pick it from the list."}))
    if t not in CLIENT_NAMES:
        abort(400, "Unknown torrent app")
    CFG["rutorrent"] = {"type": t, "url": url, "username": (b.get("rt_user") or "").strip()}
    RUTORRENT_PASSWORD = b.get("rt_password") or None
    _CLIENT_SESSION.update(key=None)
    _TORRENT_CACHE.update(at=0, data=None)
    torrents, err = rutorrent_list()
    if err:
        abort(400, json.dumps({"kind": "client", "msg": err + (". If it uses a different login than the seedbox, tick that box."
                                                                   if "login" in err or "401" in err or "403" in err else "")}))
    home = ""
    for d in [_client_default_dir()] + [posixpath.dirname(x.get("path") or "") for x in torrents[:50]]:
        home = _guess_home(d, folders)
        if home:
            break
    return jsonify(ok=True, type=t, name=CLIENT_NAMES[t], url=url, count=len(torrents), home=home,
                   msg=f"Connected to {CLIENT_NAMES[t]} ✓ {len(torrents)} torrent{'s' if len(torrents) != 1 else ''} on your seedbox")


@setup_app.get("/api/setup/browse")
def setup_browse():
    """Folders on this PC, for picking Plex library folders."""
    path = request.args.get("path") or ""
    if not path:
        if IS_WINDOWS:
            roots = [f"{c}:\\" for c in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.isdir(f"{c}:\\")]
        else:
            roots = ["/"]
        return jsonify(path="", parent=None, folders=roots)
    if not os.path.isdir(path):
        abort(400, f"Folder not found: {path}")
    try:
        names = sorted((e.name for e in os.scandir(path) if e.is_dir() and not e.name.startswith(("$", "."))),
                       key=str.lower)
    except OSError as ex:
        abort(400, f"Can't open {path}: {ex}")
    parent = os.path.dirname(path.rstrip("\\/")) if path.rstrip("\\/") not in ("", "/") and not (
        IS_WINDOWS and len(path.rstrip("\\")) == 2) else ""
    if parent and IS_WINDOWS and len(parent) == 2:
        parent += "\\"
    return jsonify(path=path, parent=parent, folders=[os.path.join(path, n) for n in names])


@setup_app.get("/api/setup/prowlarr")
def setup_prowlarr_status():
    key, port = _prowlarr_local()
    return jsonify(dict(PROWLARR_SETUP, found=bool(key), windows=IS_WINDOWS, url=f"http://127.0.0.1:{port}" if key else ""))


@setup_app.post("/api/setup/prowlarr")
def setup_prowlarr_install():
    if not PROWLARR_SETUP["running"]:
        PROWLARR_SETUP.update(running=True, step="Starting...", error="", done=False)
        threading.Thread(target=_prowlarr_install, daemon=True).start()
    return jsonify(ok=True)


@setup_app.post("/api/setup/prowlarr/test")
def setup_prowlarr_test():
    b = request.get_json(force=True) or {}
    url = (b.get("prowlarr_url") or "").strip().rstrip("/")
    key = (b.get("prowlarr_key") or "").strip()
    if not url.startswith(("http://", "https://")):
        abort(400, "The address should look like http://192.168.1.20:9696")
    try:
        raw, _ = prowlarr_get(f"{url}/api/v1/indexer", key, timeout=8)
        n = len([i for i in json.loads(raw) if i.get("enable")])
    except urllib.error.HTTPError as ex:
        abort(400, "Prowlarr didn't accept that API key." if ex.code == 401 else f"Prowlarr said {ex.code} {ex.reason}")
    except Exception as ex:
        abort(400, f"Couldn't reach Prowlarr at {url} ({ex}). Is it running, and is that the right address?")
    return jsonify(ok=True, msg=f"Connected to Prowlarr ✓ {n} tracker{'s' if n != 1 else ''} set up")


@setup_app.post("/api/setup/save")
def setup_save():
    b = request.get_json(force=True) or {}
    if os.path.exists(CONFIG_PATH):
        abort(409, "Setup was already finished (config.json exists); not overwriting it.")
    r = _setup_connect(b)
    r.close()
    cfg = CFG
    libs = {}
    for lib in b.get("libraries") or []:
        name = (lib.get("name") or "").strip()
        paths = [p.strip() for p in lib.get("paths") or [] if p.strip()]
        if not name or not paths or lib.get("off"):
            continue
        for p in paths:
            if not os.path.isdir(real_path(p)):
                abort(400, f"{name}: this PC can't open {p} right now. Plug in or open that drive, or remove the folder.")
        libs[name] = {"paths": paths, "plex_section_id": str(lib.get("section") or ""),
                      "seedbox_dir": (lib.get("seedbox_dir") or "").strip(),
                      "label": (lib.get("label") or "").strip()[:60]}
    if not libs:
        abort(400, "Add at least one Plex library with a folder.")
    cfg["libraries"] = libs
    t = (b.get("client_type") or "none").lower()
    url = (b.get("rt_url") or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    if t not in CLIENT_NAMES or not url:
        cfg["rutorrent"] = {}
    else:
        cfg["rutorrent"] = {"type": t, "url": url, "separate_login": bool(b.get("rt_password")),
                            "username": (b.get("rt_user") or "").strip()}
    mode = b.get("prowlarr_mode") or "skip"
    if mode == "local":
        key, port = _prowlarr_local()
        cfg["prowlarr"] = {"url": f"http://127.0.0.1:{port}", "api_key": key} if key else {}
    elif mode == "remote":
        purl = (b.get("prowlarr_url") or "").strip().rstrip("/")
        cfg["prowlarr"] = {"url": purl, "api_key": (b.get("prowlarr_key") or "").strip()} if purl else {}
    else:
        cfg["prowlarr"] = {}
    cfg["plex"] = {"url": "http://127.0.0.1:32400", "token": ""}
    cfg.update(listen_host="0.0.0.0", listen_port=8765, access_pin="",
               update_source=DEFAULT_UPDATE_SOURCE if b.get("auto_update", True) else "")
    try:
        import keyring
        sd = cfg["seedbox"]
        keyring.set_password(KEYRING_SERVICE, f"{sd['username']}@{sd['host']}", PASSWORD)
        if cfg["rutorrent"].get("separate_login"):
            keyring.set_password(KEYRING_SERVICE, f"{cfg['rutorrent']['username'] or sd['username']}@{url}",
                                 b["rt_password"])
    except Exception as ex:
        abort(500, f"Couldn't save the password in Windows Credential Manager: {ex}")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    print("Setup saved. Starting Seedbox Picker...")
    threading.Timer(1.0, lambda: os._exit(RESTART_CODE)).start()
    return jsonify(ok=True, lan_ip=_lan_ip(), port=8765)


def run_setup():
    if is_hidden():
        print("No config.json yet: run start.bat to set things up.")
        return
    port = 8765
    if port_in_use(port):
        sys.exit(f"Something else is using port {port}. Run stop.bat, then start.bat again.")
    url = f"http://localhost:{port}/"
    print("\n=== First-time setup ===")
    print(f"Your browser should open the setup page. If not, open {url}")
    print("Keep this window open until setup says it's done.\n")
    try:
        import webbrowser
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    except Exception:
        pass
    from waitress import serve
    serve(setup_app, host="127.0.0.1", port=port, threads=4)


SETUP_PAGE = web_text("setup.html")  # the first-run setup page (HTML, CSS and script in one file)
