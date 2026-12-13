# --------------------------------------------------------------------------
# Adding torrents and watching their progress
# --------------------------------------------------------------------------

MAX_TORRENT_BYTES = 10 * 1024 * 1024


@app.post("/api/add_torrent")
def api_add_torrent():
    """Send dropped .torrent files to the seedbox (into the chosen library's seedbox
    folder via ruTorrent if set, otherwise the watch folder). Never overwrites."""
    files = request.files.getlist("torrents")
    if not files:
        abort(400, "No files received")
    library = request.form.get("library")
    results = []
    for f in files:
        name = safe_local_name(os.path.basename(f.filename or ""))
        data = f.read(MAX_TORRENT_BYTES + 1)
        if not name.lower().endswith(".torrent"):
            results.append({"name": name, "ok": False, "msg": "Not a .torrent file"})
        elif not looks_like_torrent(data):
            results.append({"name": name, "ok": False, "msg": "Doesn't look like a valid .torrent"})
        else:
            try:
                ok, msg = send_torrent(name, data, library)
            except Exception as ex:
                ok, msg = False, f"{client_name()} didn't take it: {ex}"
            results.append({"name": name, "ok": ok, "msg": msg})
            if ok:
                print(f"Added torrent to seedbox: {name} ({msg})")
    return jsonify(results=results)


_TORRENT_CACHE = {"at": 0, "data": None}


CLIENT_NAMES = {"rutorrent": "ruTorrent", "qbittorrent": "qBittorrent", "deluge": "Deluge", "transmission": "Transmission"}


def client_type():
    return ((CFG.get("rutorrent") or {}).get("type") or "rutorrent").lower()


def client_name():
    return CLIENT_NAMES.get(client_type(), "torrent app")


def _client_login():
    rt = CFG.get("rutorrent") or {}
    return rt.get("username") or CFG["seedbox"]["username"], RUTORRENT_PASSWORD or PASSWORD


_CLIENT_SESSION = {"opener": None, "key": None, "tsid": ""}


def _client_opener():
    import http.cookiejar
    key = ((CFG.get("rutorrent") or {}).get("url"), client_type(), RUTORRENT_PASSWORD or PASSWORD)
    if _CLIENT_SESSION["key"] != key:
        _CLIENT_SESSION.update(key=key, tsid="", logged=False,
                               opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())))
    return _CLIENT_SESSION["opener"]


def _client_http(path, data=None, headers=None, timeout=20):
    base = (CFG.get("rutorrent") or {})["url"].rstrip("/")
    req = urllib.request.Request(base + path, data=data, method="POST" if data is not None else "GET",
                                 headers=dict(headers or {}))
    with _client_opener().open(req, timeout=timeout) as r:
        return r.read(), r.headers


def _qbit_login(force=False):
    if _CLIENT_SESSION.get("logged") and not force:
        return
    user, pw = _client_login()
    body, _ = _client_http("/api/v2/auth/login", urllib.parse.urlencode({"username": user, "password": pw}).encode(),
                           {"Content-Type": "application/x-www-form-urlencoded", "Referer": CFG["rutorrent"]["url"]})
    if not body.strip().lower().startswith(b"ok"):
        raise PermissionError("qBittorrent didn't accept the username/password")
    _CLIENT_SESSION["logged"] = True


def _qbit(path, data=None, headers=None):
    _qbit_login()
    try:
        return _client_http(path, data, headers)[0]
    except urllib.error.HTTPError as ex:
        if ex.code != 403:
            raise
        _qbit_login(force=True)
        return _client_http(path, data, headers)[0]


def _deluge(method, *params):
    def call(m, *p):
        body, _ = _client_http("/json", json.dumps({"method": m, "params": list(p), "id": 1}).encode(),
                               {"Content-Type": "application/json"})
        d = json.loads(body.decode("utf-8", "replace"))
        if d.get("error"):
            raise RuntimeError(f"Deluge: {d['error'].get('message')}")
        return d.get("result")
    if not _CLIENT_SESSION.get("logged"):
        if not call("auth.login", _client_login()[1]):
            raise PermissionError("Deluge didn't accept the password")
        if not call("web.connected"):
            hosts = call("web.get_hosts") or []
            if hosts:
                call("web.connect", hosts[0][0])
        _CLIENT_SESSION["logged"] = True
    try:
        return call(method, *params)
    except RuntimeError as ex:
        if "not authenticated" not in str(ex).lower():
            raise
        _CLIENT_SESSION["logged"] = False
        return _deluge(method, *params)


def _transmission(method, args):
    user, pw = _client_login()
    hdr = {"Content-Type": "application/json", "Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}
    path = urllib.parse.urlparse(CFG["rutorrent"]["url"]).path.rstrip("/")
    rpc = "" if path.endswith("/rpc") else "/transmission/rpc" if not path.endswith("/transmission") else "/rpc"
    payload = json.dumps({"method": method, "arguments": args}).encode()
    for _ in range(2):
        try:
            body, _h = _client_http(rpc, payload, dict(hdr, **{"X-Transmission-Session-Id": _CLIENT_SESSION["tsid"]}))
            d = json.loads(body.decode("utf-8", "replace"))
            if d.get("result") != "success":
                raise RuntimeError(f"Transmission: {d.get('result')}")
            return d.get("arguments") or {}
        except urllib.error.HTTPError as ex:
            if ex.code == 409:
                _CLIENT_SESSION["tsid"] = ex.headers.get("X-Transmission-Session-Id", "")
                continue
            raise
    raise RuntimeError("Transmission didn't accept the session")


def _norm(h, name, size, left, rate, active=True, done_flag=None, path="", added=0):
    left = max(int(left or 0), 0)
    size = int(size or 0)
    return {"hash": h, "name": name, "size": size, "done": size - left,
            "pct": round(100.0 * (size - left) / size, 1) if size else 0,
            "complete": bool(done_flag) if done_flag is not None else (size > 0 and left == 0),
            "left": left, "active": active, "down_rate": int(rate or 0), "path": path or "", "added": int(added or 0)}


def _other_client_list():
    t = client_type()
    if t == "qbittorrent":
        return [_norm(x["hash"], x["name"], x.get("size") or x.get("total_size"), x.get("amount_left"), x.get("dlspeed"),
                      not str(x.get("state", "")).startswith("paused"),
                      x.get("amount_left", 1) == 0 and (x.get("size") or 0) > 0, x.get("content_path") or x.get("save_path"),
                      x.get("added_on"))
                for x in json.loads(_qbit("/api/v2/torrents/info").decode("utf-8", "replace"))]
    if t == "deluge":
        res = _deluge("core.get_torrents_status", {}, ["name", "total_wanted", "total_done", "download_payload_rate",
                                                         "is_finished", "state", "save_path", "time_added"]) or {}
        return [_norm(h, x["name"], x.get("total_wanted"), (x.get("total_wanted") or 0) - (x.get("total_done") or 0),
                      x.get("download_payload_rate"), x.get("state") != "Paused", x.get("is_finished"),
                      (x.get("save_path") or "").rstrip("/") + "/" + x["name"], x.get("time_added"))
                for h, x in res.items()]
    if t == "transmission":
        res = _transmission("torrent-get", {"fields": ["hashString", "name", "sizeWhenDone", "leftUntilDone",
                                                       "rateDownload", "status", "percentDone", "downloadDir", "addedDate"]})
        return [_norm(x["hashString"], x["name"], x.get("sizeWhenDone"), x.get("leftUntilDone"), x.get("rateDownload"),
                      x.get("status") != 0, x.get("percentDone") == 1 and (x.get("sizeWhenDone") or 0) > 0,
                      (x.get("downloadDir") or "").rstrip("/") + "/" + x["name"], x.get("addedDate"))
                for x in res.get("torrents", [])]
    raise RuntimeError(f"Unknown torrent app type {t!r}")


def rutorrent_list():
    """Ask the seedbox's torrent app for its torrent list. Returns (torrents, error)."""
    rt = CFG.get("rutorrent") or {}
    if not rt.get("url"):
        return None, "No torrent app set up"
    if time.time() - _TORRENT_CACHE["at"] < 3 and _TORRENT_CACHE["data"] is not None:
        return _TORRENT_CACHE["data"], None
    if client_type() != "rutorrent":
        try:
            out = _other_client_list()
        except PermissionError as ex:
            return None, f"{ex} (login not accepted)"
        except urllib.error.HTTPError as ex:
            return None, f"{client_name()} said {ex.code} {ex.reason}" + (" (login not accepted)" if ex.code in (401, 403) else "")
        except Exception as ex:
            return None, f"Could not reach {client_name()}: {ex}"
        out.sort(key=lambda t: (t["complete"], t["name"].lower()))
        _TORRENT_CACHE.update(at=time.time(), data=out)
        return out, None
    user = rt.get("username") or CFG["seedbox"]["username"]
    pw = RUTORRENT_PASSWORD or PASSWORD
    url = rt["url"].rstrip("/") + "/plugins/httprpc/action.php"
    req = urllib.request.Request(url, data=b"mode=list", method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode(),
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as ex:
        return None, f"ruTorrent said {ex.code} {ex.reason}" + (" (login not accepted)" if ex.code in (401, 403) else "")
    except Exception as ex:
        return None, f"Could not reach ruTorrent: {ex}"
    out = []
    items = (raw.get("t") or {}) if isinstance(raw, dict) else {}
    for h, f in items.items():
        try:
            size, done = int(f[5]), int(f[8])
            left = int(f[19]) if len(f) > 19 and str(f[19]).isdigit() else max(size - done, 0)
            chunks_done = int(f[6]) if str(f[6]).isdigit() else -1
            chunks_all = int(f[7]) if str(f[7]).isdigit() else -2
            out.append({
                "hash": h, "name": f[4], "size": size, "done": size - left,
                "pct": round(100.0 * (size - left) / size, 1) if size else 0,
                "complete": size > 0 and (left == 0 or (chunks_all > 0 and chunks_done == chunks_all)),
                "left": left,
                "active": f[3] == "1",
                "down_rate": int(f[12]) if str(f[12]).isdigit() else 0,
                "path": f[25] if len(f) > 25 and isinstance(f[25], str) else "",
                "added": next((int(f[i]) for i in (35, 26, 21) if len(f) > i and str(f[i]).isdigit() and int(f[i]) > 0), 0),
            })
        except (IndexError, ValueError, TypeError):
            continue
    out.sort(key=lambda t: (t["complete"], t["name"].lower()))
    _TORRENT_CACHE.update(at=time.time(), data=out)
    return out, None


@app.get("/api/torrents")
def api_torrents():
    torrents, err = rutorrent_list()
    waiting = []
    watch = CFG["seedbox"]["watch_dir"]
    if watch:
        try:
            remote = connect()
            try:
                waiting = [e["name"] for e in remote.list(safe_remote(watch))
                           if e["name"].lower().endswith(".torrent")]
            finally:
                remote.close()
        except Exception:
            pass
    own = _own_dirs()
    mine_names = {(a.get("name") or "").lower() for a in load_auto()}
    out = []
    for t in torrents or []:
        t = dict(t)
        p = "/" + (t.get("path") or "").replace("\\", "/").strip("/") + "/"
        t["mine"] = (not own or any(d in p for d in own) or t["name"].lower() in mine_names)
        out.append(t)
    try:
        _label_others(out)
    except Exception as ex:
        print(f"[seedbox feed] couldn't label other downloads: {ex}")
    return jsonify(available=torrents is not None, error=err, torrents=out, waiting=waiting, own_known=bool(own))


def _label_others(tors):
    """On a shared seedbox, say whose folder each other download is in ("GR" for GRdownloads) and where
    to find it over FTP, so it can be opened in the Seedbox panel."""
    sb = CFG["seedbox"]
    base = "/" + (sb.get("seedbox_base") or "").replace("\\", "/").strip("/")
    me = base.rstrip("/").rsplit("/", 1)[-1] if base != "/" else ""
    parent = posixpath.dirname(base.rstrip("/")) or "/"
    # Find the folder that holds everyone's folders, as the torrent app names it (e.g. "files").
    holder = None
    if me:
        for t in tors:
            segs = [x for x in (t.get("path") or "").replace("\\", "/").split("/") if x]
            if me in segs and segs.index(me) > 0:
                holder = segs[segs.index(me) - 1]
                break
    for t in tors:
        segs = [x for x in (t.get("path") or "").replace("\\", "/").split("/") if x]
        who, ftp, item = "", "", ""
        if holder and holder in segs and segs.index(holder) + 1 < len(segs):
            i = segs.index(holder) + 1
            who = segs[i]
            ftp = posixpath.join(parent, *segs[i:-1]) if len(segs) > i + 1 else posixpath.join(parent, who)
            item = posixpath.join(parent, *segs[i:]) if len(segs) > i + 1 else ""
        elif len(segs) >= 2:
            who = segs[-2]
        if not t.get("mine"):
            t["who"] = _re.sub(r"(?i)[-_ ]?downloads?$", "", who) or who
        t["ftp_dir"] = ftp
        t["ftp_path"] = item


def _own_dirs():
    """Folders on the seedbox that are yours: your library download folders (and their parent if it's
    specific to you). Used to tell your downloads apart from other people's on a shared seedbox."""
    sb = CFG["seedbox"]
    shared = {"/" + (sb.get(k) or "").strip("/") for k in ("downloads_dir", "remote_root")} | {"/"}
    # The seedbox shows paths differently over FTP and in the torrent app (/files/X vs /home/you/files/X),
    # so compare the end of the path: the last two folders of a library folder, the last one of the base.
    dirs = [(l.get("seedbox_dir"), 2) for l in CFG["libraries"].values() if l.get("seedbox_dir")]
    dirs.append(((sb.get("seedbox_base") or "").strip(), 1))
    out = []
    for d, keep in dirs:
        d = "/" + (d or "").replace("\\", "/").strip("/")
        if d in shared:
            continue
        segs = [x for x in d.split("/") if x]
        out.append("/" + "/".join(segs[-keep:]) + "/")
    return list(dict.fromkeys(out))


