# ---- Missing movies: a series, franchise, director or actor's films vs. your movie library (Wikidata, free, no key) ----
WD_SPARQL = "https://query.wikidata.org/sparql"
WD_API = "https://www.wikidata.org/w/api.php"
WD_UA = "seedbox-picker/1.0 (https://github.com/mcmahaaj/seedbox-picker)"
MMISS_CACHE_PATH = os.path.join(APP_DIR, "movie_missing_cache.json")    # Wikidata answers, so a re-check is quick
MMISS_RESULT_PATH = os.path.join(APP_DIR, "movie_missing_result.json")  # the last collection check, shown again on open
MMISS_HIDE_PATH = os.path.join(APP_DIR, "movie_missing_hidden.json")    # collections you told it to stop listing
_MMISS = {"running": False, "done": 0, "total": 0, "step": "", "error": ""}
_MMISS_LOCK = threading.Lock()
_WD_LOCK = threading.Lock()
_WD_LAST = [0.0]
_WD_CACHE = {}
_WD_CACHE_LOCK = threading.Lock()
_FILM_ROLES = ("series", "franchise", "director", "actor")


def _wd_fetch(url, data=None, timeout=60):
    """GET/POST to Wikidata, one call at a time with a short gap, as Wikidata asks of tools."""
    for attempt in range(4):
        with _WD_LOCK:
            wait_s = _WD_LAST[0] + 0.4 - time.time()
            if wait_s > 0:
                time.sleep(wait_s)
            _WD_LAST[0] = time.time()
        req = urllib.request.Request(url, data=data, headers={
            "User-Agent": WD_UA, "Accept": "application/sparql-results+json, application/json",
            **({"Content-Type": "application/x-www-form-urlencoded"} if data else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as ex:
            if ex.code in (429, 500, 502, 503, 504) and attempt < 3:
                try:
                    pause = min(int(ex.headers.get("Retry-After") or 0), 30)
                except ValueError:
                    pause = 0
                time.sleep(pause or 3 + attempt * 4)
                continue
            raise
    return None


def _wd_cache_get(k, max_age):
    with _WD_CACHE_LOCK:
        if not _WD_CACHE:
            _WD_CACHE.update(_json_load(MMISS_CACHE_PATH, {}))
        hit = _WD_CACHE.get(k)
    return hit["v"] if hit and time.time() - hit["t"] < max_age else None


def _wd_cache_put(k, v):
    with _WD_CACHE_LOCK:
        _WD_CACHE[k] = {"t": time.time(), "v": v}
        if len(_WD_CACHE) > 600:  # keep the file small: drop the oldest answers
            for old in sorted(_WD_CACHE, key=lambda x: _WD_CACHE[x]["t"])[:len(_WD_CACHE) - 500]:
                _WD_CACHE.pop(old, None)
        try:
            _json_save(MMISS_CACHE_PATH, _WD_CACHE)
        except OSError:
            pass


def _sparql(q, max_age=3 * 86400):
    """Run a Wikidata query; answers are kept for a few days."""
    import hashlib
    k = "q:" + hashlib.sha1(q.encode("utf-8")).hexdigest()
    got = _wd_cache_get(k, max_age)
    if got is not None:
        return got
    d = _wd_fetch(WD_SPARQL, urllib.parse.urlencode({"query": q, "format": "json"}).encode("utf-8"), timeout=70)
    rows = [{n: (v.get("value") or "") for n, v in b.items()} for b in ((d or {}).get("results") or {}).get("bindings") or []]
    _wd_cache_put(k, rows)
    return rows


def _qid(uri):
    return (uri or "").rsplit("/", 1)[-1]


# a real feature film: some kind of film, not a short / TV film / documentary, and notable enough to have a few Wikipedia pages
# (this drops fan parodies, TV specials and stubs)
_WD_FILM = ("?film wdt:P31/wdt:P279* wd:Q11424 . ?film wikibase:sitelinks ?sl . FILTER(?sl >= 3) "
            "MINUS { ?film wdt:P31 ?bad . VALUES ?bad { wd:Q24862 wd:Q506240 wd:Q93204 } }")


def _wd_film_pattern(role, qid):
    if role == "series":
        return (f"{{ ?film p:P179 ?st . ?st ps:P179 wd:{qid} . OPTIONAL {{ ?st pq:P1545 ?ord }} }}"
                f" UNION {{ ?film wdt:P179/wdt:P179 wd:{qid} }}")
    if role == "franchise":
        return (f"{{ ?film wdt:P8345 wd:{qid} }} UNION {{ ?film wdt:P179/wdt:P8345 wd:{qid} }}"
                f" UNION {{ ?film wdt:P179 wd:{qid} }} UNION {{ ?film wdt:P179/wdt:P179 wd:{qid} }}")
    if role == "director":
        return f"?film wdt:P57 wd:{qid} ."
    return f"?film wdt:P161 wd:{qid} ."


def _wd_films(rows):
    """SPARQL rows -> one entry per film (earliest release date, first ids seen)."""
    films = {}
    for r in rows:
        q = _qid(r.get("film"))
        if not q:
            continue
        f = films.setdefault(q, {"qid": q, "title": r.get("filmLabel") or q, "date": "", "imdb": "", "tmdb": "", "ord": ""})
        d = (r.get("date") or "")[:10]
        if d and (not f["date"] or d < f["date"]):
            f["date"] = d
        for k in ("imdb", "tmdb", "ord"):
            if r.get(k) and not f[k]:
                f[k] = r[k]
    for f in films.values():
        f["year"] = int(f["date"][:4]) if f["date"][:4].isdigit() else None
        if f["title"] == f["qid"]:  # no English name on Wikidata
            f["title"] = ""
    return [f for f in films.values() if f["title"] and f["date"]]  # no release date: not a real release


_FILM_SELECT = ("?film wdt:P577 ?date . OPTIONAL { ?film wdt:P345 ?imdb } OPTIONAL { ?film wdt:P4947 ?tmdb }"
                " SERVICE wikibase:label { bd:serviceParam wikibase:language \"en,mul\". }")


def _library_movies():
    """Every movie Plex lists, with the IMDb / TMDB ids Plex matched it to. [{title, year, imdb, tmdb}]"""
    out = []
    base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
    tok = _plex_token()

    def get(path):
        req = urllib.request.Request(base + path, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    try:
        for sec in get("/library/sections").get("MediaContainer", {}).get("Directory", []):
            if sec.get("type") != "movie":
                continue
            for it in get(f"/library/sections/{sec['key']}/all?includeGuids=1").get("MediaContainer", {}).get("Metadata", []) or []:
                m = {"title": it.get("title") or "", "year": it.get("year"), "imdb": "", "tmdb": ""}
                for gid in [g.get("id") or "" for g in it.get("Guid") or []] + [it.get("guid") or ""]:
                    im = _re.search(r"(?:imdb://)(tt\d+)", gid)
                    tm = _re.search(r"(?:tmdb://|themoviedb://)(\d+)", gid)
                    if im and not m["imdb"]:
                        m["imdb"] = im.group(1)
                    if tm and not m["tmdb"]:
                        m["tmdb"] = tm.group(1)
                out.append(m)
    except Exception as ex:
        print(f"[missing movies] Plex's movie list not available ({ex}); matching by folder names only")
    return out


def _movie_have():
    """What you have, for matching: Plex's ids plus every title/year from Plex and the movie folders."""
    mine = _library_movies()
    idx = _have_index("movie")
    if idx is None:
        idx = _scan_have_index("movie")
    return {"imdb": {m["imdb"] for m in mine if m["imdb"]}, "tmdb": {m["tmdb"] for m in mine if m["tmdb"]},
            "idx": idx or {}, "movies": mine}


def _film_have(f, have):
    if f.get("imdb") and f["imdb"] in have["imdb"]:
        return True
    if f.get("tmdb") and f["tmdb"] in have["tmdb"]:
        return True
    ys = have["idx"].get(_key(f["title"]))
    if ys is None:
        ys = have["idx"].get(_key(_re.sub(r"\s*\(.*?\)\s*$", "", f["title"])))
    if ys is None:
        return False
    y = f.get("year")
    return not y or any(v is None or abs(v - y) <= 1 for v in ys)


def _film_rows(films, have, today):
    out = []
    for f in films:
        st = "have" if _film_have(f, have) else ("soon" if f["date"] and f["date"] > today else "missing")
        out.append({"qid": f["qid"], "title": f["title"], "year": f["year"], "date": f["date"], "imdb": f["imdb"],
                    "ord": f.get("ord") or "", "state": st})
    return out


def _ord_key(f):
    try:
        o = float(f.get("ord") or "x")
    except ValueError:
        o = 9999.0
    return (o, f.get("date") or "9999", f["title"].lower())


def _wd_search(text, role):
    """People, series and franchises on Wikidata matching the text, with how many films each has per role."""
    d = _wd_fetch(WD_API + "?" + urllib.parse.urlencode({"action": "wbsearchentities", "search": text, "language": "en",
                                                         "uselang": "en", "type": "item", "limit": 15, "format": "json"}), timeout=25)
    cands = [{"qid": s.get("id"), "name": s.get("label") or s.get("id"), "desc": s.get("description") or ""}
             for s in (d or {}).get("search") or [] if s.get("id")]
    if not cands:
        return []
    vals = " ".join("wd:" + c["qid"] for c in cands)
    # light count: only the asked-for role, and direct film types (no subclass walking), so Wikidata doesn't time out
    pats = {"director": '?film wdt:P57 ?c .', "actor": '?film wdt:P161 ?c .',
            "series": '{ ?film wdt:P179 ?c } UNION { ?film wdt:P179/wdt:P179 ?c }',
            "franchise": '{ ?film wdt:P8345 ?c } UNION { ?film wdt:P179/wdt:P8345 ?c } UNION { ?film wdt:P179 ?c }'}
    counts = {}
    for k in ([role] if role in pats else list(pats)):
        q = f"""SELECT ?c (COUNT(DISTINCT ?film) AS ?n) WHERE {{
  VALUES ?c {{ {vals} }}
  {pats[k]}
  ?film wdt:P31 ?ft . VALUES ?ft {{ wd:Q11424 wd:Q202866 wd:Q226730 }}
  ?film wikibase:sitelinks ?sl . FILTER(?sl >= 3)
}} GROUP BY ?c"""
        for r in _sparql(q, max_age=7 * 86400):
            counts.setdefault(_qid(r["c"]), {})[k] = int(r.get("n") or 0)
    out = []
    for c in cands:
        n = counts.get(c["qid"]) or {}
        if n.get("series") and not n.get("franchise"):
            n["franchise"] = n["series"]  # a film series is also fine to look at as a franchise
        if role in _FILM_ROLES and not n.get(role):
            continue
        if not any(n.values()):
            continue
        c["counts"] = n
        out.append(c)
    return out


def _wd_list(qid, role):
    q = f"""SELECT ?film ?filmLabel ?date ?imdb ?tmdb ?ord WHERE {{
  {_wd_film_pattern(role, qid)}
  {_WD_FILM}
  {_FILM_SELECT}
}}"""
    films = _wd_films(_sparql(q))
    films.sort(key=_ord_key if role == "series" else (lambda f: (f["date"] or "9999", f["title"].lower())))
    return films


def _batches(xs, n):
    xs = list(xs)
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def _movie_missing_check():
    """For every movie you have: the film series it's part of and its direct sequel / prequel,
    then which of those films you don't have yet."""
    today = time.strftime("%Y-%m-%d")

    def step(s, done=None, total=None):
        with _MMISS_LOCK:
            _MMISS["step"] = s
            if done is not None:
                _MMISS["done"] = done
            if total is not None:
                _MMISS["total"] = total

    step("Reading your movie library")
    have = _movie_have()
    ids = [("P345", m["imdb"]) for m in have["movies"] if m["imdb"]] + [("P4947", m["tmdb"]) for m in have["movies"] if m["tmdb"] and not m["imdb"]]
    groups, links, owned_q = {}, [], {}
    chunks = _batches(ids, 120)
    for i, chunk in enumerate(chunks):
        step(f"Finding the series your movies belong to ({i + 1} of {len(chunks)})", i, len(chunks) * 2)
        imdb = " ".join(f'"{v}"' for p, v in chunk if p == "P345" and _re.fullmatch(r"tt\d+", v))
        tmdb = " ".join(f'"{v}"' for p, v in chunk if p == "P4947" and _re.fullmatch(r"\d+", v))
        q = f"""SELECT DISTINCT ?mine ?mineLabel ?rel ?grp ?grpLabel WHERE {{
  {{ VALUES ?imdb {{ {imdb} }} ?mine wdt:P345 ?imdb . }} UNION {{ VALUES ?tmdb {{ {tmdb} }} ?mine wdt:P4947 ?tmdb . }}
  {{ ?mine wdt:P179 ?grp . BIND("series" AS ?rel) }} UNION {{ ?mine wdt:P155 ?grp . BIND("prequel" AS ?rel) }}
  UNION {{ ?mine wdt:P156 ?grp . BIND("sequel" AS ?rel) }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,mul". }}
}}"""
        for r in _sparql(q):
            m, g = _qid(r["mine"]), _qid(r["grp"])
            owned_q[m] = r.get("mineLabel") or m
            if r["rel"] == "series":
                groups.setdefault(g, {"qid": g, "title": r.get("grpLabel") or g})
            else:
                links.append({"from": m, "rel": r["rel"], "film": g})
    # every film in those series, many series per query
    films_by_group = {}
    gchunks = _batches(groups, 40)
    for i, chunk in enumerate(gchunks):
        step(f"Reading the films in {len(groups)} series ({i + 1} of {len(gchunks)})", len(chunks) + i, len(chunks) + len(gchunks) + 1)
        q = f"""SELECT ?grp ?film ?filmLabel ?date ?imdb ?tmdb ?ord WHERE {{
  VALUES ?grp {{ {" ".join("wd:" + g for g in chunk)} }}
  ?film p:P179 ?st . ?st ps:P179 ?grp . OPTIONAL {{ ?st pq:P1545 ?ord }}
  {_WD_FILM}
  {_FILM_SELECT}
}}"""
        rows = _sparql(q)
        for g in chunk:
            films_by_group[g] = _wd_films([r for r in rows if _qid(r["grp"]) == g])
    # sequels / prequels that aren't in any of those series
    in_groups = {f["qid"] for fs in films_by_group.values() for f in fs}
    loose = sorted({l["film"] for l in links if l["film"] not in in_groups and l["film"] not in owned_q})
    loose_films = {}
    for chunk in _batches(loose, 150):
        step("Looking up sequels and prequels", None, None)
        q = f"""SELECT ?film ?filmLabel ?date ?imdb ?tmdb WHERE {{
  VALUES ?film {{ {" ".join("wd:" + x for x in chunk)} }}
  {_WD_FILM}
  {_FILM_SELECT}
}}"""
        for f in _wd_films(_sparql(q)):
            loose_films[f["qid"]] = f
    cols = []
    for g, info in groups.items():
        rows = _film_rows(sorted(films_by_group.get(g) or [], key=_ord_key), have, today)
        for r in rows:
            if r["qid"] in owned_q:
                r["state"] = "have"
        n_have = sum(r["state"] == "have" for r in rows)
        if len(rows) < 2 or not n_have:
            continue
        cols.append({"key": g, "title": info["title"], "films": rows, "have": n_have,
                     "missing": sum(r["state"] == "missing" for r in rows), "total": len(rows)})
    # drop a series that's the same list as a bigger one (e.g. "trilogy" vs "film series")
    cols.sort(key=lambda c: -c["total"])
    seen, keep = [], []
    for c in cols:
        s = {r["qid"] for r in c["films"]}
        if any(s <= t for t in seen):
            continue
        seen.append(s)
        keep.append(c)
    seq = []
    shown = set()
    for l in links:
        f = loose_films.get(l["film"])
        if not f or f["qid"] in shown:
            continue
        r = _film_rows([f], have, today)[0]
        if r["state"] == "have":
            continue
        shown.add(f["qid"])
        seq.append({"rel": l["rel"], "of": owned_q.get(l["from"], ""), "film": r})
    seq.sort(key=lambda s: s["of"].lower())
    return {"at": time.time(), "collections": keep, "sequels": seq, "checked": len(ids),
            "movies": len(have["movies"]), "unmatched": len(have["movies"]) - len(ids)}


def _movie_missing_bg():
    try:
        res = _movie_missing_check()
        _json_save(MMISS_RESULT_PATH, res)
        with _MMISS_LOCK:
            _MMISS["error"] = ""
    except Exception as ex:
        print(f"[missing movies] check failed: {ex}")
        with _MMISS_LOCK:
            _MMISS["error"] = str(getattr(ex, "reason", "") or ex)
    finally:
        with _MMISS_LOCK:
            _MMISS.update(running=False, step="")


@app.get("/api/mmissing")
def api_mmissing():
    with _MMISS_LOCK:
        st = dict(_MMISS)
    return jsonify(status=st, result=_json_load(MMISS_RESULT_PATH, None), hidden=_json_load(MMISS_HIDE_PATH, []))


@app.post("/api/mmissing/run")
def api_mmissing_run():
    with _MMISS_LOCK:
        if not _MMISS["running"]:
            _MMISS.update(running=True, done=0, total=0, step="Reading your movie library", error="")
            threading.Thread(target=_movie_missing_bg, daemon=True).start()
    return api_mmissing()


_MM_JOBS = {}  # key -> {"t", "done", "val", "err"}; slow Wikidata lookups run here so the phone's connection never sits idle


def _mm_async(key, fn, wait=12):
    """Run fn in the background. Returns (done, value, error); not done yet means 'ask again'."""
    with _WD_CACHE_LOCK:
        for k in [k for k, j in _MM_JOBS.items() if time.time() - j["t"] > 600]:
            _MM_JOBS.pop(k, None)
        job = _MM_JOBS.get(key)
        if job is None or (job["done"] and job["err"]):
            job = _MM_JOBS[key] = {"t": time.time(), "done": False, "val": None, "err": ""}

            def run(job=job):
                try:
                    job["val"] = fn()
                except urllib.error.URLError as ex:
                    job["err"] = f"Couldn't reach Wikidata, where the film lists come from ({getattr(ex, 'reason', ex)})."
                except Exception as ex:
                    job["err"] = f"Wikidata lookup failed ({ex})."
                job["done"] = True
            threading.Thread(target=run, daemon=True).start()
    end = time.time() + wait
    while not job["done"] and time.time() < end:
        time.sleep(0.3)
    return job["done"], job["val"], job["err"]


@app.get("/api/mmissing/search")
def api_mmissing_search():
    """Who / what matches the text: directors, actors, film series and franchises."""
    text = (request.args.get("q") or "").strip()
    role = request.args.get("role") or ""
    if not text:
        abort(400, "Type a name to look for.")
    done, val, err = _mm_async(("s", text.lower(), role), lambda: _wd_search(text, role))
    if err:
        abort(502, err)
    return jsonify(pending=True) if not done else jsonify(results=val)


@app.get("/api/mmissing/list")
def api_mmissing_list():
    """Every film of one series / franchise / director / actor, and which of them you have."""
    qid = request.args.get("qid") or ""
    role = request.args.get("role") or ""
    if not _re.fullmatch(r"Q\d+", qid) or role not in _FILM_ROLES:
        abort(400, "Pick a result first.")
    today = time.strftime("%Y-%m-%d")

    def work():
        rows = _film_rows(_wd_list(qid, role), _movie_have(), today)
        return dict(films=rows, have=sum(r["state"] == "have" for r in rows),
                    missing=sum(r["state"] == "missing" for r in rows), soon=sum(r["state"] == "soon" for r in rows))
    done, val, err = _mm_async(("l", qid, role, today), work)
    if err:
        abort(502, err)
    return jsonify(pending=True) if not done else jsonify(val)


@app.post("/api/mmissing/hide")
def api_mmissing_hide():
    b = request.get_json(force=True) or {}
    k = b.get("key") or ""
    hidden = [h for h in _json_load(MMISS_HIDE_PATH, []) if h != k]
    if k and not b.get("unhide"):
        hidden.append(k)
    _json_save(MMISS_HIDE_PATH, hidden)
    return jsonify(hidden=hidden)

