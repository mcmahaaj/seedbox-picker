_INPLEX_CACHE = {}


_INPLEX_BUILDING = set()
_INPLEX_LOCK = threading.Lock()


def _have_index(kind):
    """Library folders + Plex's own list for this kind. Built in the background (scanning big drives
    can take a while) and refreshed every 10 minutes; returns None until the first build is done."""
    c = _INPLEX_CACHE.get(kind)
    fresh = c and time.time() - c[0] < 600
    if not fresh:
        with _INPLEX_LOCK:
            start = kind not in _INPLEX_BUILDING
            _INPLEX_BUILDING.add(kind)
        if start:
            threading.Thread(target=_build_have_index, args=(kind,), daemon=True).start()
    return c[1] if c else None


def _build_have_index(kind):
    try:
        _INPLEX_CACHE[kind] = (time.time(), _scan_have_index(kind))
    except Exception as ex:
        print(f"[in plex] couldn't read the {kind} library: {ex}")
        _INPLEX_CACHE[kind] = (time.time() - 480, {})  # try again in ~2 minutes
    finally:
        with _INPLEX_LOCK:
            _INPLEX_BUILDING.discard(kind)


_SXE_RE = _re.compile(r"(?<![a-z0-9])S(\d{1,2})[\s._-]?E(\d{1,3})(?![0-9])((?:[\s._]?-?[\s._]?E\d{1,3}(?![0-9p])|-\d{1,3}(?![0-9p]))*)", _re.I)
_NXN_RE = _re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![0-9])", _re.I)
_SEASON_ONLY_RE = _re.compile(r"(?<![a-z0-9])(?:S(\d{1,2})(?![\s._-]?E\d)(?![0-9])|Season[\s._-]?(\d{1,2})(?![0-9]))", _re.I)
_LONE_EP_RE = _re.compile(r"(?:(?<![a-z0-9])E(?:p(?:isode)?)?[\s._-]?(\d{1,3})(?![0-9])|\s-\s(\d{1,3})(?:v\d)?(?=[\s.\[(]|$))", _re.I)
_ABS_RE = _re.compile(r"^\[[^\]]+\]\s*.+?\s-\s(\d{1,4})(?:v\d)?(?=[\s.\[(]|$)")


def _episodes_of(name, season_hint=None):
    """'Show.S02E05E06.1080p.mkv' -> (2, [5, 6]); 'Show S02 1080p' -> (2, []) (a season pack);
    '[Grp] Show - 07 [1080p]' -> (-1, [7]) (anime absolute numbering); nothing recognisable -> None."""
    m = _SXE_RE.search(name)
    if m:
        s, first = int(m.group(1)), int(m.group(2))
        eps = [first] + [int(x) for x in _re.findall(r"\d{1,3}", m.group(3) or "")]
        if len(eps) == 2 and m.group(3) and "-" in m.group(3) and eps[1] > eps[0]:
            eps = list(range(eps[0], eps[1] + 1))  # S01E01-E04 / S01E01-04
        return s, sorted(set(e for e in eps if e < 1000))
    m = _NXN_RE.search(name)
    if m:
        return int(m.group(1)), [int(m.group(2))]
    m = _ABS_RE.match(name)
    if m and season_hint is None:
        return -1, [int(m.group(1))]
    m = _SEASON_ONLY_RE.search(name)
    if m:
        return int(m.group(1) or m.group(2)), []
    if season_hint is not None:
        m = _LONE_EP_RE.search(name)
        if m:
            return season_hint, [int(m.group(1) or m.group(2))]
    return None


def _season_of_folder(n):
    m = _re.match(r"^(?:season|series|staffel|saison|s)[\s._-]*0*(\d{1,2})\s*$", n.strip(), _re.I)
    return int(m.group(1)) if m else (0 if n.strip().lower() in ("specials", "special") else None)


def _show_key(name):
    k = _key(name.replace(".", " ").replace("_", " "))
    return _re.sub(r"(19|20)\d{2}$", "", k) or k


def _scan_show_folder(path, add, depth=0, season=None):
    """Every episode file under one show folder, by (season, episode)."""
    try:
        entries = list(os.scandir(path))
    except OSError:
        return
    for e in entries:
        if e.is_dir():
            if depth < 3:
                sf = _season_of_folder(e.name)
                _scan_show_folder(e.path, add, depth + 1, sf if sf is not None else season)
        elif os.path.splitext(e.name)[1].lower() in (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv", ".webm"):
            got = _episodes_of(e.name, season)
            if got and got[1]:
                for ep in got[1]:
                    add(got[0], ep)


def _scan_ep_index():
    """{show key: {season: {episodes}}} from the TV/anime folders on disk, plus Plex's own episode list."""
    idx = {}

    def adder(k):
        return lambda s, e: idx.setdefault(k, {}).setdefault(s, set()).add(e)

    for name, lib in CFG["libraries"].items():
        if library_kind(name) not in ("tv", "anime"):
            continue
        for folder in lib["paths"]:
            try:
                shows = [e for e in os.scandir(real_path(folder)) if e.is_dir()]
            except OSError:
                continue
            for e in shows:
                k = _show_key(e.name)
                if k:
                    _scan_show_folder(e.path, adder(k), 0, None)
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
            for ep in get(f"/library/sections/{sec['key']}/all?type=4").get("MediaContainer", {}).get("Metadata", []) or []:
                s, n, t = ep.get("parentIndex"), ep.get("index"), ep.get("grandparentTitle")
                if t and isinstance(s, int) and isinstance(n, int):
                    adder(_show_key(t))(s, n)
    except Exception as ex:
        print(f"[in plex] episode list from Plex not available ({ex}); using the folders only")
    return idx


def _ep_runs(eps):
    """[1,2,3,5,7,8] -> 'E01–E03, E05, E07–E08'."""
    eps, out, i = sorted(eps), [], 0
    while i < len(eps):
        j = i
        while j + 1 < len(eps) and eps[j + 1] == eps[j] + 1:
            j += 1
        out.append(f"E{eps[i]:02d}" + (f"–E{eps[j]:02d}" if j > i else ""))
        i = j + 1
    return ", ".join(out)


def _scan_have_index(kind):
    if kind == "eps":
        return _scan_ep_index()
    idx, _ = _library_index({"movie"} if kind == "movie" else {"tv", "anime"})
    try:
        pidx, _ = _plex_index(kind)
    except Exception:
        pidx = None
    for k, ys in (pidx or {}).items():
        idx.setdefault(k, set()).update(ys)
    return idx


_TV_RE = _re.compile(r"^(.*?)[\s._-]+(?:S\d{1,2}(?:-?E\d{1,3})*|Season[\s._-]?\d{1,2}|\d{1,2}x\d{2})\b", _re.I)


_ANIME_RE = _re.compile(r"^\[[^\]]+\]\s*(.+?)\s*(?:[\[(](?:19|20)\d{2}[\])])?\s*(?:-\s*)?(?:E|EP|#)?\d{1,4}(?:v\d)?\b", _re.I)


_AUDIO_RE = _re.compile(r"\b(flac|mp3|aac|alac|ogg|opus|wav|24bit|16bit|discography|album|soundtrack|ost|lossless|v0|320\s?kbps)\b", _re.I)


@app.post("/api/inplex")
def api_inplex():
    """Which of these seedbox names are already in Plex? Movies by title+year; TV by show name."""
    names = (request.get_json(force=True) or {}).get("names") or []
    out, eps_out, where = {}, {}, {}
    mv, tvi, epi = _have_index("movie"), _have_index("tv"), _have_index("eps")
    if mv is None or tvi is None or epi is None:
        return jsonify(have={}, pending=True)
    for n in names[:400]:
        tv = _TV_RE.match(n) or _ANIME_RE.match(n)
        if tv:
            idx = tvi
            k = _key(tv.group(1).replace(".", " ").replace("_", " "))
            k = _re.sub(r"(19|20)\d{2}$", "", k) if k not in idx else k
            have_show = bool(k and (k in idx or _show_key(tv.group(1)) in epi))
            out[n] = "show" if have_show else ""
            got = _episodes_of(n) if have_show else None
            seasons = epi.get(_show_key(tv.group(1))) or epi.get(k) or {}
            if got:
                s, want = got
                had = sorted(seasons.get(s, ()))
                if s == -1 and not had:  # anime by absolute number: look across every season
                    had = sorted(set().union(*seasons.values())) if seasons else []
                info = {"s": s, "e": want, "have": len(had), "runs": _ep_runs(had)}
                if want:
                    missing = [e for e in want if e not in had]
                    info["missing"] = missing
                    if not missing:
                        out[n] = "ep"
                elif had:
                    out[n] = "season"
                eps_out[n] = info
            continue
        if _AUDIO_RE.search(n):  # music is never in a video library
            out[n] = ""
            continue
        t, y = _title_year(n)
        k = _key(t.replace(".", " ").replace("_", " "))
        if not k:
            out[n] = ""
            continue
        idx = mv
        ys = idx.get(k)
        ok = bool(ys) and (y is None or None in ys or any(abs(y - x) <= 1 for x in ys if x))
        hit = k if ok else None
        if not ok and len(k) >= 6:
            hit = next((lk for lk in idx if lk != k and (lk.startswith(k) or (len(lk) >= 6 and k.startswith(lk))) and
                        (y is None or None in idx[lk] or any(abs(y - x) <= 1 for x in idx[lk] if x))), None)
            ok = hit is not None
        out[n] = "movie" if ok else ""
        if ok:
            where[n] = _WANT_DISP.get(hit, hit)
    return jsonify(have=out, eps=eps_out, where=where)


