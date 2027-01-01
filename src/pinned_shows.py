# Pinned shows: follow a TV show, see which seasons/episodes Plex has, and flag
# episodes that aired but are not in Plex yet (TVmaze, free). Re-checked in the background.
# "Offseason" hides a pin (pin["offseason"] = the day it was set) until a later episode airs.
PINS_PATH = os.path.join(APP_DIR, "pinned_shows.json")
PIN_NEW_DAYS = 14          # an unfetched episode counts as "new" for this long after it airs
PIN_CHECK_EVERY = 6 * 3600
_PIN_LOCK = threading.Lock()
_PIN_STATE = {"at": 0.0, "error": ""}


def _pins_load():
    d = _json_load(PINS_PATH, [])
    return d if isinstance(d, list) else []


def _pin_back(pin, tv, today):
    """True once an episode has aired after the day this show was put on offseason."""
    return any(e[0] >= 1 and e[3] and pin["offseason"] < e[3] <= today for e in tv["eps"])


def _pin_offseason(key, day):
    """Set (day) or clear (None) the offseason mark, re-reading the file so a slow check can't undo other changes."""
    with _PIN_LOCK:
        pins = _pins_load()
        for p in pins:
            if p["key"] == key:
                p.pop("offseason", None)
                if day:
                    p["offseason"] = day
        _json_save(PINS_PATH, pins)


def _pin_row(pin, tv, epi, today):
    have = epi.get(pin["key"]) or epi.get(_show_key(tv.get("name") or "")) or {}
    row = _missing_for(pin, tv, have, today)
    cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - PIN_NEW_DAYS * 86400))
    gone = set(pin.get("dismissed") or [])
    new = [{"s": s["s"], "e": m["e"], "name": m["name"], "date": m["date"]}
           for s in row["seasons"] for m in s["missing"]
           if m["date"] >= cut and f"{s['s']}x{m['e']}" not in gone]
    row["new"] = new
    newk = {(n["s"], n["e"]) for n in new}
    miss = {(x["s"], m["e"]) for x in row["seasons"] for m in x["missing"]}
    sq = {}
    for e in sorted(tv["eps"], key=lambda e: (e[0], e[1])):
        if e[0] < 1:
            continue
        st = "up" if (not e[3] or e[3] > today) else "new" if (e[0], e[1]) in newk else "miss" if (e[0], e[1]) in miss else "have"
        sq.setdefault(e[0], []).append({"e": e[1], "n": e[2], "d": e[3], "st": st})
    row["squares"] = [{"s": s, "eps": v} for s, v in sorted(sq.items())]
    row["pinned"] = pin.get("added", "")
    return row


def _pins_report(refresh=False):
    pins = _pins_load()
    if not pins:
        return []
    cache = _json_load(MISSING_CACHE_PATH, {})
    c = _INPLEX_CACHE.get("eps")
    if refresh or not (c and c[1] and time.time() - c[0] < 45):
        _INPLEX_CACHE["eps"] = (time.time(), _scan_ep_index())
    epi = _INPLEX_CACHE["eps"][1] or {}
    today = time.strftime("%Y-%m-%d")
    out = []
    for pin in pins:
        try:
            tv = _tvmaze_show(pin, cache)
        except Exception as ex:
            print(f"[pins] {pin['title']}: {ex}")
            tv = None
        if pin.get("offseason"):
            if not (tv and _pin_back(pin, tv, today)):
                continue
            _pin_offseason(pin["key"], None)
        if not tv:
            out.append({"title": pin["title"], "key": pin["key"], "year": pin.get("year"), "error": "Couldn't find this show on TVmaze", "seasons": [], "new": []})
            continue
        out.append(_pin_row(pin, tv, epi, today))
    _json_save(MISSING_CACHE_PATH, cache)
    return out


@app.get("/api/pins")
def api_pins():
    refresh = request.args.get("refresh") == "1"
    try:
        rows = _pins_report(refresh)
    except urllib.error.URLError as ex:
        abort(502, f"Couldn't reach TVmaze ({ex.reason}).")
    with _PIN_LOCK:
        _PIN_STATE["at"] = time.time()
    off = [{"key": p["key"], "title": p["title"]} for p in _pins_load() if p.get("offseason")]
    return jsonify(pins=rows, offseason=off, new=sum(len(r["new"]) for r in rows))


@app.post("/api/pins/add")
def api_pins_add():
    name = ((request.get_json(force=True) or {}).get("name") or "").strip()
    if not name:
        abort(400, "Which show?")
    k = _show_key(name)
    sh = next((s for s in _library_shows() if s["key"] == k), None) or {"title": name, "year": None, "key": k}
    pins = _pins_load()
    if any(p["key"] == sh["key"] for p in pins):
        _pin_offseason(sh["key"], None)
        return jsonify(ok=True, dup=True)
    cache = _json_load(MISSING_CACHE_PATH, {})
    tv = _tvmaze_show(sh, cache)
    if not tv:
        abort(404, "Couldn't find that show on TVmaze.")
    _json_save(MISSING_CACHE_PATH, cache)
    pins.append({**sh, "title": tv.get("name") or sh["title"],
                 "added": time.strftime("%Y-%m-%d"), "dismissed": []})
    _json_save(PINS_PATH, pins)
    return jsonify(ok=True)


@app.post("/api/pins/remove")
def api_pins_remove():
    k = (request.get_json(force=True) or {}).get("key") or ""
    _json_save(PINS_PATH, [p for p in _pins_load() if p["key"] != k])
    return jsonify(ok=True)


@app.post("/api/pins/offseason")
def api_pins_offseason():
    b = request.get_json(force=True) or {}
    _pin_offseason(b.get("key") or "", time.strftime("%Y-%m-%d") if b.get("on") else None)
    return jsonify(ok=True)


@app.post("/api/pins/dismiss")
def api_pins_dismiss():
    b = request.get_json(force=True) or {}
    pins = _pins_load()
    for p in pins:
        if p["key"] == b.get("key"):
            p.setdefault("dismissed", []).append(f"{int(b.get('s'))}x{int(b.get('e'))}")
    _json_save(PINS_PATH, pins)
    return jsonify(ok=True)


def pins_loop():
    """Re-check pinned shows every few hours so new episodes get flagged without anyone clicking."""
    time.sleep(90)
    while True:
        try:
            if _pins_load():
                _pins_report(refresh=True)
                with _PIN_LOCK:
                    _PIN_STATE.update(at=time.time(), error="")
        except Exception as ex:
            print(f"[pins] check failed: {ex}")
            with _PIN_LOCK:
                _PIN_STATE["error"] = str(ex)
        time.sleep(PIN_CHECK_EVERY)
