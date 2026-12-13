# ---- Missing episodes: compare every show you have against its full aired episode list (TVmaze) ----
TVMAZE = "https://api.tvmaze.com"
MISSING_CACHE_PATH = os.path.join(APP_DIR, "missing_cache.json")    # TVmaze answers, so a re-check is quick
MISSING_RESULT_PATH = os.path.join(APP_DIR, "missing_result.json")  # the last check, shown again on open
MISSING_HIDE_PATH = os.path.join(APP_DIR, "missing_hidden.json")    # shows you told it to stop listing
_MISS = {"running": False, "done": 0, "total": 0, "show": "", "error": ""}
_MISS_LOCK = threading.Lock()
_TVM_LOCK = threading.Lock()
_TVM_LAST = [0.0]


def _json_load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _json_save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _tvmaze_get(path):
    """GET from TVmaze (free, no key). Stays under its limit of 20 calls per 10 seconds; None on 404."""
    for attempt in range(4):
        with _TVM_LOCK:
            wait_s = _TVM_LAST[0] + 0.55 - time.time()
            if wait_s > 0:
                time.sleep(wait_s)
            _TVM_LAST[0] = time.time()
        req = urllib.request.Request(TVMAZE + path, headers={"User-Agent": "seedbox-picker", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                return None
            if ex.code == 429 and attempt < 3:
                time.sleep(4 + attempt * 3)
                continue
            raise
    return None


def _library_shows():
    """Every show you have: Plex's own list (with TVDB/IMDb ids for an exact match) plus any
    TV/anime folder on the drives that Plex doesn't list. [{title, year, key, tvdb, imdb}]"""
    shows = {}
    try:
        base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
        tok = _plex_token()

        def get(path):
            req = urllib.request.Request(base + path, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode("utf-8", "replace"))

        for sec in get("/library/sections").get("MediaContainer", {}).get("Directory", []):
            if sec.get("type") != "show":
                continue
            for it in get(f"/library/sections/{sec['key']}/all?includeGuids=1").get("MediaContainer", {}).get("Metadata", []) or []:
                t = it.get("title") or ""
                k = _show_key(t)
                if not k:
                    continue
                ids = {}
                for g in it.get("Guid") or []:
                    gid = g.get("id") or ""
                    if gid.startswith("tvdb://"):
                        ids["tvdb"] = gid[7:]
                    elif gid.startswith("imdb://"):
                        ids["imdb"] = gid[7:]
                shows.setdefault(k, {"title": t, "year": it.get("year"), "key": k, **ids})
    except Exception as ex:
        print(f"[missing] Plex's show list not available ({ex}); using the folders only")
    for name, lib in CFG["libraries"].items():
        if library_kind(name) not in ("tv", "anime"):
            continue
        for folder in lib["paths"]:
            try:
                entries = [e for e in os.scandir(real_path(folder)) if e.is_dir()]
            except OSError:
                continue
            for e in entries:
                if e.name.startswith((".", "$")) or e.name.lower() in ("system volume information", "recycler"):
                    continue
                k = _show_key(e.name)
                if k and k not in shows:
                    t, y = _title_year(e.name)
                    shows[k] = {"title": t.replace(".", " ").replace("_", " ").strip() or e.name, "year": y, "key": k}
    return sorted(shows.values(), key=lambda s: s["title"].lower())


def _tvmaze_show(sh, cache):
    """The TVmaze show (with its episode list) for one of your shows, or None if it can't be matched."""
    ent = cache.setdefault("shows", {}).get(sh["key"]) or {}
    tid = ent.get("id")
    if not tid and "id" in ent and time.time() - ent.get("t", 0) < 3 * 86400:
        return None  # looked for it recently and TVmaze doesn't have it
    if not tid:
        found = None
        if sh.get("tvdb"):
            found = _tvmaze_get(f"/lookup/shows?thetvdb={urllib.parse.quote(str(sh['tvdb']))}")
        if not found and sh.get("imdb"):
            found = _tvmaze_get(f"/lookup/shows?imdb={urllib.parse.quote(str(sh['imdb']))}")
        if not found:
            hits = _tvmaze_get("/search/shows?q=" + urllib.parse.quote(sh["title"])) or []
            best = None
            for h in hits:
                s = h.get("show") or {}
                if _show_key(s.get("name") or "") != sh["key"]:
                    continue
                py = (s.get("premiered") or "")[:4]
                if sh.get("year") and py.isdigit() and abs(int(py) - int(sh["year"])) <= 1:
                    best = s
                    break
                best = best or s
            found = best or (hits[0]["show"] if hits and (hits[0].get("score") or 0) >= 0.7 else None)
        if not found:
            cache["shows"][sh["key"]] = {"id": None, "t": time.time()}
            return None
        tid = found["id"]
    if ent.get("id") == tid and ent.get("data") and time.time() - ent.get("t", 0) < (7 * 86400 if ent["data"].get("status") == "Ended" else 12 * 3600):
        return ent["data"]
    full = _tvmaze_get(f"/shows/{tid}?embed=episodes")
    if not full:
        return None
    data = {"id": tid, "name": full.get("name"), "status": full.get("status"), "url": full.get("url"),
            "premiered": full.get("premiered"),
            "eps": [[e.get("season"), e.get("number"), e.get("name") or "", e.get("airdate") or ""]
                    for e in (full.get("_embedded") or {}).get("episodes") or []
                    if isinstance(e.get("season"), int) and isinstance(e.get("number"), int)]}
    cache["shows"][sh["key"]] = {"id": tid, "t": time.time(), "data": data}
    return data


def _missing_for(sh, tv, have, today):
    """Compare one show's aired episodes with the ones you have. Returns a result row."""
    aired = [e for e in tv["eps"] if e[0] >= 1 and e[3] and e[3] <= today]
    upcoming = sorted((e for e in tv["eps"] if e[0] >= 1 and (not e[3] or e[3] > today)), key=lambda e: (e[3] or "9999", e[0], e[1]))
    have = {s: set(v) for s, v in (have or {}).items()}
    absolute = have.pop(-1, set())
    if absolute:  # anime numbered 1..N across the whole run: map to the Nth aired episode
        order = sorted(aired, key=lambda e: (e[0], e[1]))
        for i, e in enumerate(order, 1):
            if i in absolute:
                have.setdefault(e[0], set()).add(e[1])
    seasons = []
    for s in sorted({e[0] for e in aired}):
        eps = sorted((e for e in aired if e[0] == s), key=lambda e: e[1])
        got = have.get(s, set())
        miss = [{"e": e[1], "name": e[2], "date": e[3]} for e in eps if e[1] not in got]
        seasons.append({"s": s, "total": len(eps), "have": len(eps) - len(miss), "missing": miss})
    row = {"title": sh["title"], "year": sh.get("year"), "key": sh["key"], "status": tv.get("status") or "",
           "url": tv.get("url") or "", "seasons": seasons,
           "missing": sum(len(x["missing"]) for x in seasons), "aired": len(aired),
           "have": sum(x["have"] for x in seasons)}
    if upcoming and upcoming[0][3]:
        n = upcoming[0]
        row["next"] = {"s": n[0], "e": n[1], "name": n[2], "date": n[3]}
    return row


def _missing_check(only=None):
    """Go through every show (or just `only`), build the report and keep it on disk."""
    today = time.strftime("%Y-%m-%d")
    cache = _json_load(MISSING_CACHE_PATH, {})
    try:
        shows = _library_shows()
        if only:
            ok = _show_key(only)
            shows = [s for s in shows if s["key"] == ok] or [{"title": only, "year": None, "key": ok}]
        c = _INPLEX_CACHE.get("eps")
        epi = c[1] if only and c and c[1] and time.time() - c[0] < 600 else _scan_ep_index()
        if not only:
            _INPLEX_CACHE["eps"] = (time.time(), epi)
            with _MISS_LOCK:
                _MISS.update(total=len(shows), done=0)
        rows, unmatched, unreadable = [], [], []
        for i, sh in enumerate(shows):
            if not only:
                with _MISS_LOCK:
                    _MISS.update(done=i, show=sh["title"])
            try:
                tv = _tvmaze_show(sh, cache)
            except Exception as ex:
                print(f"[missing] {sh['title']}: {ex}")
                tv = None
            if not tv:
                unmatched.append(sh["title"])
                continue
            have = epi.get(sh["key"]) or epi.get(_show_key(tv.get("name") or ""))
            if not have:  # no episode numbers found in its file names, so we can't tell what's missing
                unreadable.append(sh["title"])
                continue
            rows.append(_missing_for(sh, tv, have, today))
            if i % 20 == 19:
                _json_save(MISSING_CACHE_PATH, cache)
        _json_save(MISSING_CACHE_PATH, cache)
        res = {"at": time.time(), "shows": rows, "unmatched": unmatched, "unreadable": unreadable, "only": only or ""}
        if not only:
            _json_save(MISSING_RESULT_PATH, res)
        return res
    finally:
        if not only:
            with _MISS_LOCK:
                _MISS.update(done=_MISS["total"], show="")


def _missing_bg():
    try:
        _missing_check()
        with _MISS_LOCK:
            _MISS["error"] = ""
    except Exception as ex:
        print(f"[missing] check failed: {ex}")
        with _MISS_LOCK:
            _MISS["error"] = str(ex)
    finally:
        with _MISS_LOCK:
            _MISS["running"] = False


@app.get("/api/missing")
def api_missing():
    with _MISS_LOCK:
        st = dict(_MISS)
    return jsonify(status=st, result=_json_load(MISSING_RESULT_PATH, None), hidden=_json_load(MISSING_HIDE_PATH, []))


@app.post("/api/missing/run")
def api_missing_run():
    with _MISS_LOCK:
        if not _MISS["running"]:
            _MISS.update(running=True, done=0, total=0, show="Reading your library", error="")
            threading.Thread(target=_missing_bg, daemon=True).start()
    return api_missing()


@app.get("/api/missing/show")
def api_missing_show():
    """Check just one show right now (from the Plex PC search)."""
    name = (request.args.get("name") or "").strip()
    if not name:
        abort(400, "Which show?")
    try:
        res = _missing_check(only=name)
    except urllib.error.URLError as ex:
        abort(502, f"Couldn't reach TVmaze for the episode list ({ex.reason}).")
    return jsonify(result=res)


@app.get("/api/missing/shows")
def api_missing_shows():
    """Names of every show you have, for the pick-a-show box."""
    return jsonify(shows=[s["title"] for s in _library_shows()])


@app.post("/api/missing/hide")
def api_missing_hide():
    b = request.get_json(force=True) or {}
    k = b.get("key") or ""
    hidden = [h for h in _json_load(MISSING_HIDE_PATH, []) if h != k]
    if k and not b.get("unhide"):
        hidden.append(k)
    _json_save(MISSING_HIDE_PATH, hidden)
    return jsonify(hidden=hidden)


