BROWSE_CATS = {  # Newznab category numbers, which Prowlarr maps for every tracker
    "movies": ["2000"], "tv": ["5000"], "anime": ["5070"], "music": ["3000"],
    "audiobooks": ["3030"], "books": ["7000"], "games": ["1000", "4050"], "apps": ["4000"],
}
_BROWSE_CACHE = {}


def _prowlarr_results(raw):
    out = []
    for r in json.loads(raw):
        if r.get("protocol") not in (None, "torrent") or not r.get("downloadUrl"):
            continue
        out.append({
            "title": r.get("title", ""),
            "indexer": r.get("indexer", ""),
            "size": r.get("size") or 0,
            "seeders": r.get("seeders") or 0,
            "leechers": r.get("leechers") or 0,
            "grabs": r.get("grabs") or 0,
            "date": r.get("publishDate", ""),
            "cats": [c.get("name", "") for c in (r.get("categories") or [])][:2],
            "url": r["downloadUrl"],
            "info": r.get("infoUrl") or "",
            "guid": r.get("guid") or r["downloadUrl"],
        })
    return out


def _age_days(iso):
    try:
        t = calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
        return max(0.0, (time.time() - t) / 86400)  # some trackers' clocks run a few hours ahead
    except Exception:
        return None


class _BrowseError(Exception):
    pass


BROWSE_CACHE_PATH = os.path.join(APP_DIR, "browse_cache.json")
_BROWSE_BUSY = set()
_BROWSE_LOCK = threading.Lock()


def _browse_fetch(cat, days):
    """Newest uploads in a category from every indexer, via Prowlarr. Slow (several pages per tracker)."""
    base, key = prowlarr_cfg()
    pages = 6 if days <= 1 else 10 if days <= 3 else 15 if days <= 7 else 20
    seen, items, note = set(), [], ""
    for page in range(pages):
        params = [("query", ""), ("type", "search"), ("limit", "100"), ("offset", str(page * 100))]
        params += [("categories", c) for c in BROWSE_CATS[cat]]
        try:
            raw, _ = prowlarr_get(f"{base}/api/v1/search?{urllib.parse.urlencode(params)}", key, timeout=90)
        except urllib.error.HTTPError as ex:
            if items:
                break
            raise _BrowseError(f"Prowlarr said {ex.code} {ex.reason}" + (" (check api_key)" if ex.code == 401 else ""))
        except Exception as ex:
            if items:
                break
            raise _BrowseError(f"Could not reach Prowlarr at {base} ({ex}). Is it running on your main PC?")
        new = [r for r in _prowlarr_results(raw) if r["guid"] not in seen]
        if not new:
            break
        for r in new:
            seen.add(r["guid"])
        items += new
        ages = [a for a in (_age_days(r["date"]) for r in new) if a is not None]
        if ages and min(ages) > days:
            break  # this page is already older than the window
    ages = [a for a in (_age_days(r["date"]) for r in items) if a is not None]
    if ages and max(ages) < days * 0.8:
        note = f"Your trackers' feeds only reached back {max(ages):.0f} day(s), so this shows that much."
        if max(ages) < 1:
            note = f"Your trackers' feeds only reached back {max(ages) * 24:.0f} hours, so this shows that much."
    _BROWSE_CACHE[(cat, days)] = (time.time(), items, note)
    _save_browse_cache()
    return items, note


def _save_browse_cache():
    """Keep the last results on disk so Discover shows something instantly after a restart or update."""
    try:
        data = [[c, d, t, items, note] for (c, d), (t, items, note) in list(_BROWSE_CACHE.items())]
        tmp = BROWSE_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, BROWSE_CACHE_PATH)
    except Exception as ex:
        print(f"[discover] couldn't save cache: {ex}")


def _load_browse_cache():
    try:
        with open(BROWSE_CACHE_PATH, "r", encoding="utf-8") as f:
            for c, d, t, items, note in json.load(f):
                _BROWSE_CACHE.setdefault((c, float(d)), (t, items, note))
    except Exception:
        pass


def _browse_refresh_bg(cat, days):
    with _BROWSE_LOCK:
        if (cat, days) in _BROWSE_BUSY:
            return
        _BROWSE_BUSY.add((cat, days))

    def run():
        try:
            _browse_fetch(cat, days)
        except Exception as ex:
            print(f"[discover] background refresh failed: {ex}")
        finally:
            with _BROWSE_LOCK:
                _BROWSE_BUSY.discard((cat, days))
    threading.Thread(target=run, daemon=True).start()


@app.get("/api/browse")
def api_browse():
    """What's new on your trackers in a category, ranked. Shows the last results straight away
    (even from before a restart) and refreshes them in the background when they're over 10 minutes old."""
    prowlarr_cfg()
    cat = request.args.get("cat", "movies")
    if cat not in BROWSE_CATS:
        abort(400, "Unknown category")
    days = max(0.5, min(float(request.args.get("days") or 1), 30))
    ck = (cat, days)
    if not _BROWSE_CACHE:
        _load_browse_cache()
    hit = _BROWSE_CACHE.get(ck)
    updating = False
    if hit:
        items, note = hit[1], hit[2]
        if time.time() - hit[0] >= 600 or request.args.get("refresh"):
            _browse_refresh_bg(cat, days)
            updating = True
        elif (cat, days) in _BROWSE_BUSY:
            updating = True
    else:
        try:
            items, note = _browse_fetch(cat, days)
        except _BrowseError as ex:
            abort(502, str(ex))
    win = [r for r in items if (_age_days(r["date"]) or 0) <= days]
    sort = request.args.get("sort", "seeders")
    keyf = {"seeders": lambda r: (r["seeders"], r["grabs"]), "grabs": lambda r: (r["grabs"], r["seeders"]),
            "new": lambda r: r["date"]}.get(sort, lambda r: r["seeders"])
    win.sort(key=keyf, reverse=True)
    return jsonify(results=win[:60], total=len(win), note=note, updating=updating,
                   age=int(time.time() - _BROWSE_CACHE.get(ck, (time.time(),))[0]))


