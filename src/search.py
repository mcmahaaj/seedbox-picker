# --------------------------------------------------------------------------
# Indexer search through Prowlarr (on this PC or another one on your network),
# and "Get": send to seedbox + auto-copy to Plex when finished.
# --------------------------------------------------------------------------

AUTO_PATH = os.path.join(APP_DIR, "autocopy.json")
AUTO_LOCK = threading.Lock()
AUTO_INTERVAL = 30


def bdecode(data, i=0):
    """Minimal bencode decoder (enough to read a .torrent's name)."""
    c = data[i:i + 1]
    if c == b"i":
        e = data.index(b"e", i)
        return int(data[i + 1:e]), e + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = bdecode(data, i)
            v, i = bdecode(data, i)
            out[k] = v
        return out, i + 1
    colon = data.index(b":", i)
    n = int(data[i:colon])
    return data[colon + 1:colon + 1 + n], colon + 1 + n


def torrent_name(data):
    try:
        meta, _ = bdecode(data)
        info = meta[b"info"]
        return (info.get(b"name.utf-8") or info[b"name"]).decode("utf-8", "replace")
    except Exception:
        return None


def looks_like_torrent(data):
    return data.startswith(b"d") and b"4:info" in data and len(data) <= MAX_TORRENT_BYTES


def rutorrent_auth_header():
    rt = CFG.get("rutorrent") or {}
    user = rt.get("username") or CFG["seedbox"]["username"]
    pw = RUTORRENT_PASSWORD or PASSWORD
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()


LIB_KEYWORDS = {"movie": ["movie", "film"], "tv": ["tv", "show", "series"], "anime": ["anime"],
                "audio": ["audiobook", "audio", "book"], "music": ["music"]}


def library_kind(name):
    n = name.lower()
    for kind in ("anime", "audio", "music", "tv", "movie"):
        if any(k in n for k in LIB_KEYWORDS[kind]):
            return kind
    return None


def auto_map_seedbox_dirs():
    """For libraries with no seedbox folder yet, pick the matching existing folder
    (e.g. /files/Downloads/Movies), up to two levels under seedbox_base or the
    downloads folder. Never creates folders."""
    base = (CFG["seedbox"].get("seedbox_base") or CFG["seedbox"].get("downloads_dir") or "").strip()
    todo = [n for n, l in CFG["libraries"].items() if not l.get("seedbox_dir")]
    if not base or not todo:
        return {}

    def plain_dir(e):
        return e["dir"] and len(e["name"]) <= 24 and "." not in e["name"] and not any(c.isdigit() for c in e["name"])

    remote = connect()
    try:
        subs = [e for e in remote.list(safe_remote(base)) if e["dir"]]
        for e in [e for e in subs if plain_dir(e)][:20]:
            try:
                subs += [c for c in remote.list(e["path"]) if c["dir"]]
            except Exception:
                pass
    finally:
        remote.close()
    found = {}
    for n in todo:
        kind = library_kind(n)
        if not kind:
            continue
        exact = [e for e in subs if e["name"].lower() == n.lower()]
        # only plain folder names like "Movies" or "TV-Shows", never a download such as Some.Movie.2024.1080p
        plain = [e for e in subs if plain_dir(e)]
        match = exact or [e for e in plain if library_kind(e["name"]) == kind]
        if len(match) >= 1:
            found[n] = match[0]["path"]
    if found:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for n, p in found.items():
            raw["libraries"][n]["seedbox_dir"] = p
            CFG["libraries"][n]["seedbox_dir"] = p
        with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2)
        os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    return found


@app.get("/api/seedbox_target")
def api_seedbox_target():
    """Where Get will save on the seedbox for a library, in the same order send_torrent uses."""
    lib = CFG["libraries"].get(request.args.get("library", "")) or {}
    sdir = (lib.get("seedbox_dir") or "").strip()
    has_app = bool((CFG.get("rutorrent") or {}).get("url"))
    watch = (CFG["seedbox"].get("watch_dir") or "").strip()
    if sdir and has_app and CFG["seedbox"].get("home"):
        return jsonify(where=sdir, kind="folder")
    if has_app and not watch:
        d = _client_default_dir()
        home = (CFG["seedbox"].get("home") or "").rstrip("/")
        if d and home and d.startswith(home + "/"):
            d = d[len(home):]
        return jsonify(where=d, kind="default")
    return jsonify(where=watch, kind="watch")


@app.get("/api/seedbox_folders")
def api_seedbox_folders():
    base = CFG["seedbox"].get("seedbox_base") or CFG["seedbox"]["downloads_dir"]
    remote = connect()
    try:
        subs = sorted(e["path"] for e in remote.list(safe_remote(base)) if e["dir"])
    finally:
        remote.close()
    return jsonify(base=base, folders=subs)


def label_for(library):
    """ruTorrent label for a library: only what the user set (Settings / setup), else none."""
    lib = CFG["libraries"].get(library or "") or {}
    return (lib.get("label") or "").strip()


def add_via_rutorrent(filename, data, ftp_dir, label):
    """Add a torrent through the seedbox's torrent app so it saves into a chosen folder.
    ftp_dir is the folder as seen over FTP (e.g. /files/Downloads/Movies)."""
    rt = CFG.get("rutorrent") or {}
    home = (CFG["seedbox"].get("home") or "").rstrip("/")
    abs_dir = home + "/" + ftp_dir.strip("/")
    t = client_type()
    _TORRENT_CACHE.update(at=0)
    if t == "qbittorrent":
        boundary = "----seedboxpicker" + uuid.uuid4().hex
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                 for k, v in ((("savepath", abs_dir),) if ftp_dir else ())]
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="{filename}"\r\n'
                     f'Content-Type: application/x-bittorrent\r\n\r\n'.encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        body = _qbit("/api/v2/torrents/add", b"".join(parts), {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        if b"fail" in body.lower():
            raise RuntimeError("qBittorrent refused the torrent (already added?)")
        return abs_dir
    if t == "deluge":
        _deluge("core.add_torrent_file", filename, base64.b64encode(data).decode(),
                {"download_location": abs_dir} if ftp_dir else {})
        return abs_dir
    if t == "transmission":
        args = {"metainfo": base64.b64encode(data).decode()}
        if ftp_dir:
            args["download-dir"] = abs_dir
        _transmission("torrent-add", args)
        return abs_dir
    boundary = "----seedboxpicker" + uuid.uuid4().hex
    parts = []
    fields = (("dir_edit", abs_dir), ("label", label or "")) if ftp_dir else (("label", label or ""),)
    for k, v in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="torrent_file"; filename="{filename}"\r\n'
                 f'Content-Type: application/x-bittorrent\r\n\r\n'.encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(rt["url"].rstrip("/") + "/php/addtorrent.php?json=1", data=b"".join(parts), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                          "Authorization": rutorrent_auth_header()})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode("utf-8", "replace").lower()
    if "fail" in body or "error" in body:
        raise RuntimeError("ruTorrent refused the torrent")
    return abs_dir


def send_torrent(filename, data, library=None):
    """Send a .torrent to the seedbox. If the library has a seedbox download folder
    and ruTorrent is set up, add it there via ruTorrent; otherwise use the watch folder."""
    lib = CFG["libraries"].get(library or "") or {}
    sdir = (lib.get("seedbox_dir") or "").strip()
    if sdir and (CFG.get("rutorrent") or {}).get("url") and CFG["seedbox"].get("home"):
        where = add_via_rutorrent(filename, data, safe_remote(sdir), label_for(library))
        return True, f"Sent to seedbox → {sdir}"
    if not CFG["seedbox"].get("watch_dir") and (CFG.get("rutorrent") or {}).get("url"):
        add_via_rutorrent(filename, data, "", label_for(library))  # ruTorrent's own default folder
        return True, "Sent to seedbox"
    return send_torrent_to_seedbox(filename, data)


def magnet_name(magnet):
    """Display name inside a magnet link (dn=...), if any."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(magnet).query)
    return (q.get("dn") or [""])[0].strip()


def add_magnet(magnet, ftp_dir, label):
    """Add a magnet link through the torrent app (needs the app's web API; no watch-folder route)."""
    rt = CFG.get("rutorrent") or {}
    home = (CFG["seedbox"].get("home") or "").rstrip("/")
    abs_dir = home + "/" + ftp_dir.strip("/") if ftp_dir else ""
    t = client_type()
    _TORRENT_CACHE.update(at=0)
    if t == "qbittorrent":
        form = {"urls": magnet}
        if abs_dir:
            form["savepath"] = abs_dir
        body = _qbit("/api/v2/torrents/add", urllib.parse.urlencode(form).encode(),
                     {"Content-Type": "application/x-www-form-urlencoded"})
        if b"fail" in body.lower():
            raise RuntimeError("qBittorrent refused the magnet (already added?)")
    elif t == "deluge":
        _deluge("core.add_torrent_magnet", magnet, {"download_location": abs_dir} if abs_dir else {})
    elif t == "transmission":
        args = {"filename": magnet}
        if abs_dir:
            args["download-dir"] = abs_dir
        _transmission("torrent-add", args)
    else:
        form = {"url": magnet, "label": label or ""}
        if abs_dir:
            form["dir_edit"] = abs_dir
        req = urllib.request.Request(rt["url"].rstrip("/") + "/php/addtorrent.php?json=1",
                                     data=urllib.parse.urlencode(form).encode(), method="POST",
                                     headers={"Authorization": rutorrent_auth_header()})
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read().decode("utf-8", "replace").lower()
        if "fail" in body or "error" in body:
            raise RuntimeError("ruTorrent refused the magnet")


def send_magnet(magnet, library=None):
    if not (CFG.get("rutorrent") or {}).get("url"):
        return False, "Magnet links need a torrent app set up (⚙ Settings); a watch folder can't take them"
    lib = CFG["libraries"].get(library or "") or {}
    sdir = (lib.get("seedbox_dir") or "").strip()
    if sdir and CFG["seedbox"].get("home"):
        add_magnet(magnet, safe_remote(sdir), label_for(library))
        return True, f"Sent to seedbox → {sdir}"
    add_magnet(magnet, "", label_for(library))
    return True, "Sent to seedbox"


def send_torrent_to_seedbox(filename, data):
    """Upload one .torrent into the watch folder. Never replaces an existing file."""
    if not CFG["seedbox"].get("watch_dir"):
        return False, "No watch folder or seedbox download folder set (see ⚙ Settings)"
    watch = safe_remote(CFG["seedbox"]["watch_dir"])
    remote = connect()
    try:
        existing = {e["name"] for e in remote.list(watch)}
        if filename in existing:
            return False, "Already waiting in the watch folder (not replaced)"
        remote.upload(data, posixpath.join(watch, filename))
        return True, "Sent to seedbox"
    finally:
        remote.close()


def prowlarr_cfg():
    p = CFG.get("prowlarr") or {}
    if not (p.get("url") and p.get("api_key")):
        abort(400, "Search isn't set up yet: add your Prowlarr url and api_key to config.json (see README).")
    return p["url"].rstrip("/"), p["api_key"]


def prowlarr_get(url, key, timeout=60):
    req = urllib.request.Request(url, headers={"X-Api-Key": key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers


@app.get("/api/search_enabled")
def api_search_enabled():
    p = CFG.get("prowlarr") or {}
    return jsonify(enabled=bool(p.get("url") and p.get("api_key")))


_SEARCH_CACHE = {}
_INDEXERS = {"at": 0, "list": None}


@app.get("/api/indexers")
def api_indexers():
    """The trackers set up in Prowlarr, so the page can ask each one at the same time."""
    base, key = prowlarr_cfg()
    if _INDEXERS["list"] is None or time.time() - _INDEXERS["at"] > 600:
        try:
            raw, _ = prowlarr_get(f"{base}/api/v1/indexer", key, timeout=20)
            _INDEXERS["list"] = [{"id": i["id"], "name": i.get("name", "")} for i in json.loads(raw)
                                 if i.get("enable") and i.get("protocol") in (None, "torrent")]
            _INDEXERS["at"] = time.time()
        except Exception as ex:
            return jsonify(indexers=[], error=str(ex))
    return jsonify(indexers=_INDEXERS["list"])


@app.get("/api/search")
def api_search():
    base, key = prowlarr_cfg()
    q = (request.args.get("q") or "").strip()
    if not q:
        abort(400, "Type something to search for")
    cat = request.args.get("cat", "")
    ix = request.args.get("indexer", "")
    ck = (q.lower(), cat, ix)
    hit = _SEARCH_CACHE.get(ck)
    if hit and time.time() - hit[0] < 300:
        return jsonify(results=hit[1], cached=True, secs=0)
    params = [("query", q), ("type", "search"), ("limit", "100")]
    for c in {"movies": ["2000"], "tv": ["5000"], "audio": ["3000", "7000"]}.get(cat, []):
        params.append(("categories", c))
    if ix.isdigit():
        params.append(("indexerIds", ix))
    url = f"{base}/api/v1/search?{urllib.parse.urlencode(params)}"
    t0 = time.time()
    try:
        raw, _ = prowlarr_get(url, key, timeout=90)
    except urllib.error.HTTPError as ex:
        abort(502, f"Prowlarr said {ex.code} {ex.reason}" + (" (check api_key)" if ex.code == 401 else ""))
    except Exception as ex:
        abort(502, f"Could not reach Prowlarr at {base} ({ex}). Is it running on your main PC?")
    secs = round(time.time() - t0, 1)
    out = _prowlarr_results(raw)
    print(f"[search] {q!r} indexer={ix or 'all'}: {len(out)} results in {secs}s")
    out.sort(key=lambda x: x["seeders"], reverse=True)
    if len(_SEARCH_CACHE) > 200:
        _SEARCH_CACHE.clear()
    _SEARCH_CACHE[ck] = (time.time(), out)
    return jsonify(results=out, secs=secs)

