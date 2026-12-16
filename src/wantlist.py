# --------------------------------------------------------------------------
# Want list: compare a Letterboxd / IMDb list (or a pasted list or CSV export)
# against what's already in your Plex folders. Read-only.
# --------------------------------------------------------------------------

import re as _re
import html as _html
import csv as _csv
import difflib

_YEAR_RE = _re.compile(r"^(.*?)[\s._(\[-]+((?:19|20)\d{2})(?:[\s._)\]-]|$)")
_JUNK_RE = _re.compile(r"\b(2160p|1080p|720p|480p|bluray|blu-ray|web-?dl|webrip|remux|x26[45]|h\.?26[45]|hdr|uhd)\b", _re.I)


def _title_year(name):
    """'Dune Part Two (2024)' or 'Dune.Part.Two.2024.2160p...' -> ('dune part two', 2024)."""
    n = _re.sub(r"\.(mkv|mp4|avi|m4v|ts)$", "", name, flags=_re.I)
    m = _YEAR_RE.match(n)
    if m and m.group(1).strip():
        return m.group(1), int(m.group(2))
    j = _JUNK_RE.search(n)
    return (n[:j.start()] if j else n), None


def _key(title):
    import unicodedata
    t = unicodedata.normalize("NFKD", _html.unescape(title)).encode("ascii", "ignore").decode().lower().replace("&", "and")
    t = _re.sub(r"^(the|a|an)\s+", "", t.strip())
    t = t.replace("’", "'")
    return _re.sub(r"[^a-z0-9]+", "", t)


_LAST_HTTP = {}


def _http_text(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9", "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
        body = r.read().decode("utf-8", "replace")
        _LAST_HTTP.update(url=url, status=r.status, size=len(body))
        print(f"[want list] GET {url} -> {r.status}, {len(body)} bytes")
        return body


def _lb_slug_title(slug):
    """Fallback when a page only has film slugs: 'spirited-away' -> 'spirited away', 'dune-2021' -> ('dune', 2021)."""
    slug = slug.strip("/").split("/")[-1]
    ym = _re.match(r"^(.*)-((?:19|20)\d{2})$", slug)
    t, y = (ym.group(1), int(ym.group(2))) if ym else (slug, None)
    return t.replace("-", " ").title(), y


def _lb_parse(html_):
    """Pull (title, year) pairs out of any Letterboxd page that shows film posters."""
    for pat in (r'data-item-full-display-name="([^"]+)"', r'data-item-name="([^"]+)"',
                r'data-film-name="([^"]+)"', r'alt="Poster for ([^"]+)"'):
        found = _re.findall(pat, html_)
        if found:
            out = []
            for raw in found:
                name = _html.unescape(raw)
                ym = _re.match(r"^(.*)\s\(((?:19|20)\d{2})\)$", name)
                out.append((ym.group(1), int(ym.group(2))) if ym else (name, None))
            return out
    for pat in (r'data-(?:item|film)-slug="([^"]+)"', r'data-target-link="/film/([^/"]+)/"'):
        found = _re.findall(pat, html_)
        if found:
            return [_lb_slug_title(x) for x in found]
    return []


_LB_DIAG = {}


def _letterboxd_items(url):
    _LB_DIAG.clear()
    m = _re.match(r"https?://(?:www\.)?letterboxd\.com/([^?#]+)", url.strip())
    if not m:
        abort(400, "That doesn't look like a Letterboxd address.")
    path = _re.sub(r"(?:^|/)page/\d+/?$", "", m.group(1).strip("/")).strip("/")
    lm = _re.match(r"^([^/]+)/(list|watchlist)(?:/([^/]+))?", path)
    if lm:   # a member's list or watchlist
        path = f"{lm.group(1)}/{lm.group(2)}" + (f"/{lm.group(3)}" if lm.group(2) == "list" and lm.group(3) else "")
    elif path.startswith("film/"):
        abort(400, "That's a single film page. Paste a list, a watchlist, or a studio, director or actor page.")
    # Everything else (studio/, director/, actor/, films/..., etc.) is a page of film posters too.
    bases = [f"https://letterboxd.com/{path}/"]
    items, seen = [], set()
    tried_ajax = False
    while bases:
        base = bases.pop(0)
        for page in range(1, 61):
            try:
                html_ = _http_text(base + (f"page/{page}/" if page > 1 else ""))
            except urllib.error.HTTPError as ex:
                if page > 1 and ex.code == 404:
                    break
                if tried_ajax:
                    break
                abort(502, f"Letterboxd said {ex.code}. If the page is private or Letterboxd blocks the request, "
                           "open it in your browser, press Ctrl+A then Ctrl+C, and use \"or paste a list\" instead.")
            new = 0
            for t, y in _lb_parse(html_):
                if (_key(t), y) in seen:
                    continue
                seen.add((_key(t), y))
                items.append({"title": t, "year": y})
                new += 1
            if page == 1 and not new and not tried_ajax:
                # Some Letterboxd pages load their poster grid separately; follow that link.
                tried_ajax = True
                _LB_DIAG.update(first=f"{len(html_)} bytes, title: " + (_re.search(r"<title>(.*?)</title>", html_, _re.S) or [None, "?"])[1].strip()[:80])
                for u in list(dict.fromkeys(_re.findall(r'["\'](/(?:films/)?ajax/[^"\'\s<>]+)["\']', html_)))[:3]:
                    if "/poster/" in u:
                        continue
                    bases.append("https://letterboxd.com" + _html.unescape(u).rstrip("/") + "/")
                if not lm:   # known places Letterboxd serves the poster grid for browse pages
                    bases += [f"https://letterboxd.com/films/ajax/{path}/", f"https://letterboxd.com/{path}/films/"]
                break
            if not new or f"/page/{page + 1}/" not in html_:
                break
        if items:
            break
    if not items:
        abort(502, "Couldn't read any films from that Letterboxd page (it may have changed, or blocked the request). "
                   "Open it in your browser, press Ctrl+A then Ctrl+C, and use \"or paste a list\" instead. "
                   f"[details: {_LB_DIAG.get('first', 'no page')}]")
    return items


IMDB_PASTE_TIP = ("IMDb blocks apps from reading lists directly. Easy workaround: open the list in your browser, "
                  "press Ctrl+A then Ctrl+C, click \"or paste a list\" below and paste it with Ctrl+V.")


def _imdb_items(url):
    m = _re.search(r"imdb\.com/(?:[a-z]{2}/)?list/(ls\d+)", url)
    if not m:
        abort(400, "For IMDb, use a list address like https://www.imdb.com/list/ls012345678/ (or paste its CSV export).")
    items, seen = [], set()

    def walk(o, found):
        """Find title entries anywhere in IMDb's page data: {id: tt..., titleText: {text}, releaseYear: {year}}."""
        if isinstance(o, dict):
            tid, tt = o.get("id"), o.get("titleText")
            if isinstance(tid, str) and tid.startswith("tt") and isinstance(tt, dict) and tt.get("text"):
                ry = o.get("releaseYear") or {}
                found.append((tid, tt["text"], ry.get("year") if isinstance(ry, dict) else None))
            for v in o.values():
                walk(v, found)
        elif isinstance(o, list):
            for v in o:
                walk(v, found)

    host = "https://www.imdb.com"
    for page in range(1, 41):
        try:
            html_ = _http_text(f"{host}/list/{m.group(1)}/" + (f"?page={page}" if page > 1 else ""))
            if page == 1 and "__NEXT_DATA__" not in html_ and "ld+json" not in html_:
                host = "https://m.imdb.com"  # the phone site sometimes answers when the main one won't
                html_ = _http_text(f"{host}/list/{m.group(1)}/")
        except urllib.error.HTTPError as ex:
            print(f"[want list] IMDb answered {ex.code} for {ex.url}")
            if items:
                break
            abort(502, f"IMDb refused the request ({ex.code}). {IMDB_PASTE_TIP}")
        found = []
        nd = _re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html_, _re.S)
        if nd:
            try:
                walk(json.loads(nd.group(1)), found)
            except ValueError:
                pass
        if not found:  # older layout: schema.org list (titles only)
            for block in _re.findall(r'<script type="application/ld\+json">(.*?)</script>', html_, _re.S):
                try:
                    data = json.loads(block)
                except ValueError:
                    continue
                for el in (data.get("itemListElement") or []) if isinstance(data, dict) else []:
                    it = el.get("item") or {}
                    tid = _re.search(r"tt\d+", it.get("url") or "")
                    if it.get("name"):
                        found.append((tid.group(0) if tid else it["name"], _html.unescape(it["name"]), None))
        new = 0
        for tid, title, year in found:
            if tid in seen:
                continue
            seen.add(tid)
            items.append({"title": _html.unescape(title), "year": year if isinstance(year, int) else None})
            new += 1
        if not new:
            break
    if not items:
        st = _LAST_HTTP.get("status")
        why = "IMDb sent a robot check instead of the list" if st == 202 else f"IMDb's page had no list in it (status {st})"
        print(f"[want list] IMDb: {why}; {_LAST_HTTP}")
        abort(502, f"{why}. {IMDB_PASTE_TIP}")
    return items


def _text_items(text):
    """A pasted list: Letterboxd/IMDb CSV exports, or one 'Title (Year)' per line."""
    lines = [l for l in text.replace("\r", "").split("\n")]
    for i, l in enumerate(lines[:20]):
        cols = [c.strip().lower() for c in next(_csv.reader([l]), [])]
        tcol = next((cols.index(c) for c in ("title", "name") if c in cols), None)
        if tcol is not None and "year" in cols:
            ycol, items = cols.index("year"), []
            for row in _csv.reader(lines[i + 1:]):
                if len(row) > max(tcol, ycol) and row[tcol].strip():
                    y = row[ycol].strip()
                    items.append({"title": row[tcol].strip(), "year": int(y) if y.isdigit() else None})
            return items
    # a whole IMDb list page copied from the browser: numbered titles "12. Title", with the year
    # on the same line or one of the next few lines (layout differs between IMDb's list views)
    clean = [l.strip().replace("\t", " ") for l in lines if l.strip()]
    imdb, expect = [], 1
    for i, l in enumerate(clean):
        m = _re.match(r"^(\d{1,4})\.\s*(.+)$", l)
        if not m or int(m.group(1)) != expect:
            continue
        title, year = m.group(2).strip(), None
        inline = _re.match(r"^(.*?)\s*((?:19|20)\d{2})(?:[–-](?:(?:19|20)\d{2})?)?\s+\d+h", title)
        if inline:
            title, year = inline.group(1).strip(), int(inline.group(2))
        else:
            for nxt in clean[i + 1:i + 4]:
                y = _re.match(r"^((?:19|20)\d{2})(?:[–-]|\b)", nxt)
                if y:
                    year = int(y.group(1))
                    break
                if _re.match(r"^\d{1,4}\.\s", nxt):
                    break
        imdb.append({"title": title, "year": year})
        expect += 1
    if len(imdb) >= 3:
        return imdb
    items = []
    for l in lines:
        l = _re.sub(r"^\s*\d+[.)]\s+", "", l).strip()
        if not l:
            continue
        ym = _re.match(r"^(.*?)\s*[(\[]?((?:19|20)\d{2})[)\]]?$", l)
        items.append({"title": ym.group(1).strip(" -–,"), "year": int(ym.group(2))} if ym and ym.group(1).strip()
                     else {"title": l, "year": None})
    return items


_WANT_PATH = {}  # library key -> where the file/folder lives, to verify "Have it"
_WANT_DISP = {}  # library key -> a readable name, for "closest match" hints
_WANT_WHERE = {}  # library key -> where it lives when it isn't a normal movie (e.g. "Anime · Specials")
WANTHAVE_PATH = os.path.join(APP_DIR, "wanthave.json")


def _load_marks():
    try:
        with open(WANTHAVE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _mark_key(title, year):
    return f"{_key(title)}|{year or ''}"


def _library_index(kinds):
    """Everything in the Plex folders of the given library kinds: {key: [years]}."""
    idx = {}
    count = 0
    for name, lib in CFG["libraries"].items():
        if library_kind(name) not in kinds:
            continue
        for folder in lib["paths"]:
            base = real_path(folder)
            try:
                entries = list(os.scandir(base))
            except OSError:
                continue
            todo = [(e, 0) for e in entries]
            while todo:
                e, depth = todo.pop()
                t, y = _title_year(e.name)
                k = _key(t.replace(".", " ").replace("_", " "))
                if k:
                    idx.setdefault(k, set()).add(y)
                    _WANT_DISP.setdefault(k, e.name)
                    _WANT_PATH.setdefault(k, e.path)
                    count += 1
                # a plain folder without a year (e.g. "A-C" or "Collections") may hold movies inside
                if depth < 2 and y is None and e.is_dir() and not e.name.lower().startswith("season"):
                    try:
                        todo += [(c, depth + 1) for c in os.scandir(e.path) if c.is_dir() or c.name.lower().endswith((".mkv", ".mp4", ".avi", ".m4v"))]
                    except OSError:
                        pass
    return idx, count


def _plex_token():
    tok = ((CFG or {}).get("plex") or {}).get("token") or ""
    if tok or not IS_WINDOWS:
        return tok
    try:  # Plex Media Server on this PC keeps its own sign-in token here
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Plex, Inc.\Plex Media Server") as k:
            return winreg.QueryValueEx(k, "PlexOnlineToken")[0] or ""
    except OSError:
        return ""


def _plex_index(kind):
    """Titles and years straight from Plex Media Server on this PC (what Plex itself shows)."""
    base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
    tok = _plex_token()

    def get(path):
        req = urllib.request.Request(base + path, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    try:
        secs = get("/library/sections").get("MediaContainer", {}).get("Directory", [])
    except Exception as ex:
        print(f"[want list] Plex not reachable ({ex}); using folder scan only")
        return None, 0
    want_type = "movie" if kind == "movie" else "show"
    idx, count = {}, 0
    for sec in secs:
        if sec.get("type") != want_type:
            continue
        try:
            items = get(f"/library/sections/{sec['key']}/all?includeGuids=1").get("MediaContainer", {}).get("Metadata", [])
        except Exception as ex:
            print(f"[want list] Plex section {sec.get('title')}: {ex}")
            continue
        for it in items:
            for t in {it.get("title"), it.get("originalTitle"), it.get("titleSort")} - {None, ""}:
                k = _key(t)
                idx.setdefault(k, set()).add(it.get("year"))
                _WANT_DISP.setdefault(k, f"{it.get('title')} ({it.get('year')})")
                _f = next((pt.get("file") for md in it.get("Media") or [] for pt in md.get("Part") or [] if pt.get("file")), None)
                if _f:
                    _WANT_PATH.setdefault(k, f"{sec.get('title')}: {_f}")
            # also the file and folder names, in case Plex matched a file to the wrong movie
            for m in it.get("Media") or []:
                for part in m.get("Part") or []:
                    f = (part.get("file") or "").replace("\\", "/")
                    for nm in f.split("/")[-2:]:
                        t, y = _title_year(nm)
                        k = _key(t.replace(".", " ").replace("_", " "))
                        if len(k) >= 3:
                            idx.setdefault(k, set()).add(y)
                            _WANT_DISP.setdefault(k, nm)
                            _WANT_PATH.setdefault(k, f"{sec.get('title')}: {f}")
            count += 1
    if kind == "movie":  # films kept as a special of a show (e.g. The End of Evangelion under the anime series)
        for sec in secs:
            if sec.get("type") != "show":
                continue
            try:
                eps = get(f"/library/sections/{sec['key']}/all?type=4").get("MediaContainer", {}).get("Metadata", [])
            except Exception as ex:
                print(f"[want list] Plex specials in {sec.get('title')}: {ex}")
                continue
            for ep in eps:
                if ep.get("parentIndex") not in (0, "0"):
                    continue
                y = ep.get("year") or (int(ep["originallyAvailableAt"][:4]) if (ep.get("originallyAvailableAt") or "")[:4].isdigit() else None)
                where = f"{sec.get('title')} · {ep.get('grandparentTitle') or ''} specials".replace(" ·  specials", " · specials")
                names = [ep.get("title")]
                for m in ep.get("Media") or []:
                    for part in m.get("Part") or []:
                        names.append(_title_year((part.get("file") or "").replace("\\", "/").split("/")[-1])[0].replace(".", " ").replace("_", " "))
                for t in names:
                    k = _key(t or "")
                    if len(k) >= 4:
                        idx.setdefault(k, set()).add(y)
                        _WANT_DISP.setdefault(k, f"{t} ({where})")
                        _WANT_PATH.setdefault(k, where)
                        _WANT_WHERE.setdefault(k, where)
                count += 1
    return idx, count


@app.post("/api/wantlist")
def api_wantlist():
    b = request.get_json(force=True) or {}
    url, text = (b.get("url") or "").strip(), b.get("text") or ""
    kind = b.get("kind") or "movie"
    if url:
        items = _letterboxd_items(url) if "letterboxd.com" in url else _imdb_items(url) if "imdb.com" in url else None
        if items is None:
            abort(400, "Paste a Letterboxd or IMDb address (list, watchlist, studio, director, actor), or the list itself.")
    elif text.strip():
        items = _text_items(text)
    else:
        abort(400, "Paste a list address or a list first.")
    idx, scanned = _library_index({"movie"} if kind == "movie" else {"tv", "anime"})
    pidx, pcount = _plex_index(kind)
    for k, ys in (pidx or {}).items():
        idx.setdefault(k, set()).update(ys)
    marks = _load_marks()
    keys = list(idx)
    by_len = sorted(keys)

    def year_ok(y, years):
        return y is None or None in years or any(abs(y - x) <= 1 for x in years if x)

    have = 0
    for it in items:
        k = _key(it["title"])
        years = idx.get(k)
        ok = bool(years) and year_ok(it["year"], years)
        if not ok and ":" in it["title"]:  # "Neon Genesis Evangelion: The End of Evangelion" -> "The End of Evangelion"
            k2 = _key(it["title"].split(":", 1)[1])
            if len(k2) >= 6 and k2 in idx and year_ok(it["year"], idx[k2]):
                ok, k = True, k2
        if ok and k in _WANT_WHERE:
            it["where"] = _WANT_WHERE[k]
        if not ok and len(k) >= 6:  # "Hundreds of Beavers Extended Cut", "Title 2022 1080p ..." and the like
            for lk in keys:
                if lk != k and (lk.startswith(k) or (len(lk) >= 6 and k.startswith(lk))) and year_ok(it["year"], idx[lk]):
                    ok = True
                    break
        mk = marks.get(_mark_key(it["title"], it["year"]))
        if mk is not None:
            it["manual"] = True
            ok = bool(mk)
        it["have"] = ok
        have += ok
        if not ok and k:
            close = difflib.get_close_matches(k, by_len, n=1, cutoff=0.82)
            if close:
                it["close"] = _WANT_DISP.get(close[0], close[0])
    return jsonify(items=items, have=have, total=len(items), scanned=scanned, plex=pcount if pidx is not None else None)


@app.post("/api/wantlist/mark")
def api_wantlist_mark():
    """Remember "I have this" (or "I don't") for a list title the automatic check got wrong."""
    b = request.get_json(force=True) or {}
    title = (b.get("title") or "").strip()
    if not title:
        abort(400, "No title")
    year = b.get("year")
    marks = _load_marks()
    k = _mark_key(title, year)
    if b.get("have") is None:
        marks.pop(k, None)
    else:
        marks[k] = bool(b.get("have"))
    tmp = WANTHAVE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(marks, f, indent=1)
    os.replace(tmp, WANTHAVE_PATH)
    return jsonify(ok=True)


