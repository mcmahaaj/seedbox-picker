def load_auto():
    if os.path.exists(AUTO_PATH):
        with open(AUTO_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_auto(items):
    tmp = AUTO_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=1)
    os.replace(tmp, AUTO_PATH)


@app.post("/api/grab")
def api_grab():
    """Fetch the .torrent through Prowlarr, send it to the seedbox, and remember
    where it should be copied once it finishes."""
    base, key = prowlarr_cfg()
    body = request.get_json(force=True)
    url = body.get("url", "")
    if not url.startswith(base + "/"):
        abort(400, "Download link doesn't come from your Prowlarr")
    if not CFG["seedbox"]["watch_dir"] and not (CFG.get("rutorrent") or {}).get("url"):
        abort(400, "Set up a torrent app or a watch folder first (⚙ Settings, or redo setup).")
    library = body.get("library")
    dest = resolve_dest(library, body.get("folder"), body.get("subfolder"))
    try:
        data, _ = prowlarr_get(url, key)
    except Exception as ex:
        abort(502, f"Couldn't fetch the .torrent through Prowlarr: {ex}")
    if data.lstrip().startswith(b"magnet:"):
        return _add_and_track(None, data.decode("utf-8", "replace").strip(), body.get("title"), library, body.get("folder"), dest)
    if not looks_like_torrent(data):
        abort(502, "Prowlarr didn't return a .torrent or magnet link.")
    return _add_and_track(data, None, body.get("title"), library, body.get("folder"), dest)


def _add_and_track(data, magnet, title, library, folder, dest):
    """Send a .torrent (data) or magnet to the seedbox and queue the auto-copy to dest."""
    name = (torrent_name(data) if data else magnet_name(magnet)) or title or "download"
    try:
        if magnet:
            ok, msg = send_magnet(magnet, library)
        else:
            ok, msg = send_torrent(safe_local_name(name)[:150] + ".torrent", data, library)
    except Exception as ex:
        abort(502, f"Couldn't add the torrent through {client_name()} ({ex}). Nothing was sent.")
    if not ok:
        abort(409, msg)
    with AUTO_LOCK:
        items = load_auto()
        gid = uuid.uuid4().hex[:8]
        items.append({"id": gid, "name": name, "title": title or name,
                      "library": library, "folder": folder, "dest": dest, "status": "downloading",
                      "added": time.time(), "job": None, "note": ""})
        save_auto(items)
    print(f"Grabbed: {name} -> auto-copy to {dest} when finished")
    return jsonify(ok=True, id=gid, name=name, dest=dest)


@app.post("/api/add_own")
def api_add_own():
    """Add your own .torrent file or magnet link, and auto-copy it to the chosen Plex folder when done."""
    if not CFG["seedbox"]["watch_dir"] and not (CFG.get("rutorrent") or {}).get("url"):
        abort(400, "Set up a torrent app or a watch folder first (⚙ Settings, or redo setup).")
    library = request.form.get("library")
    dest = resolve_dest(library, request.form.get("folder"), request.form.get("subfolder"))
    magnet = (request.form.get("magnet") or "").strip()
    f = request.files.get("torrent")
    if magnet:
        if not magnet.startswith("magnet:?"):
            abort(400, "That doesn't look like a magnet link")
        return _add_and_track(None, magnet, request.form.get("title"), library, request.form.get("folder"), dest)
    if not f:
        abort(400, "Choose a .torrent file or paste a magnet link")
    data = f.read(MAX_TORRENT_BYTES + 1)
    if not looks_like_torrent(data):
        abort(400, "That doesn't look like a valid .torrent file")
    return _add_and_track(data, None, request.form.get("title") or os.path.splitext(f.filename or "")[0], library,
                          request.form.get("folder"), dest)


@app.get("/api/auto")
def api_auto():
    with AUTO_LOCK:
        items = load_auto()
    torrents, _ = rutorrent_list()
    by_name = {t["name"]: t for t in (torrents or [])}
    dirty = False
    for it in items:
        dirty |= settle_copying(it)
    if dirty:
        with AUTO_LOCK:
            current = {i["id"]: i for i in load_auto()}
            for it in items:
                if it["id"] in current and current[it["id"]]["status"] == "copying":
                    current[it["id"]] = it
            save_auto(list(current.values()))
    for it in items:
        t = by_name.get(it["name"])
        it["pct"] = t["pct"] if t else None
        it["size"] = t["size"] if t else None
        it["down_rate"] = t["down_rate"] if t else 0
        job = JOBS.get(it.get("job") or "")
        if job:
            it["copy_pct"] = round(100.0 * job["bytes_done"] / job["bytes_total"], 1) if job["bytes_total"] else 0
            it["copy_current"] = job["current"]
            it["job_status"] = job["status"]
    cutoff = time.time() - 7 * 86400
    return jsonify(items=[i for i in items if i["status"] in ("downloading", "copying") or i["added"] > cutoff][::-1])


@app.post("/api/auto/cancel")
def api_auto_cancel():
    """Stop waiting to auto-copy (doesn't touch the seedbox or the torrent)."""
    aid = (request.get_json(force=True) or {}).get("id")
    with AUTO_LOCK:
        items = load_auto()
        for it in items:
            if it["id"] == aid and it["status"] == "downloading":
                it["status"] = "cancelled"
        save_auto(items)
    return jsonify(ok=True)


@app.post("/api/auto/resolve")
def api_auto_resolve():
    """Un-stick a transfer card. action "done": mark it copied (touches no files). action "retry": copy it
    again from the seedbox; files already in the destination are skipped, never overwritten."""
    body = request.get_json(force=True) or {}
    aid, action = body.get("id"), body.get("action")
    with AUTO_LOCK:
        items = load_auto()
        it = next((i for i in items if i["id"] == aid), None)
        if not it or it["status"] not in ("copying", "error"):
            abort(400, "That transfer isn't stuck.")
        if action == "done":
            it["status"], it["note"] = "copied", "Marked done by hand."
        elif action == "retry":
            path = it.get("seedbox_path")
            if not path:
                abort(400, "Don't know where this is on the seedbox; copy it by hand from the file browser.")
            job = new_job([path], it["library"], it["dest"])
            job["manual"] = False
            log(job, "Retry: files already in the destination are skipped.")
            threading.Thread(target=run_job, args=(job,), daemon=True).start()
            it["status"], it["job"], it["note"] = "copying", job["id"], ""
        else:
            abort(400, "action must be done or retry")
        save_auto(items)
    return jsonify(ok=True)


def find_on_seedbox(remote, name, max_depth=4):
    """Look for a finished download by name under downloads_dir, including label
    folders such as files/Downloads/Movies. Breadth-first, folders only."""
    root = CFG["seedbox"]["downloads_dir"]
    level = [root]
    for _ in range(max_depth):
        nxt = []
        for d in level:
            try:
                entries = remote.list(d)
            except Exception:
                continue
            for e in entries:
                if e["name"] == name:
                    return e["path"]
                if e["dir"] and not e["name"].startswith("."):
                    nxt.append(e["path"])
        level = nxt[:400]
    return None


def settle_copying(it):
    """If a 'copying' item's copy job has ended (or is gone), mark the item copied/error. True if it changed."""
    if it["status"] != "copying":
        return False
    job = JOBS.get(it.get("job"))
    if job is not None and job["status"] not in ("done", "error"):
        return False
    it["status"] = "copied" if job and job["status"] == "done" else "error"
    it["note"] = ((job.get("plex_scan") or {}).get("msg") or job["log"][-1]) if job and job["log"] \
        else "Copy was interrupted (app restarted?). Use Retry copy; files already copied are skipped."
    return True


def auto_step(it, by_name):
    """Move one auto-copy item forward, and always say in its note what it is waiting on."""
    if it["status"] == "copying":
        settle_copying(it)
        return
    t = by_name.get(it["name"])
    if t is None:
        it["note"] = f"Not in {client_name()}'s list right now; will keep checking."
        return
    if not t["complete"]:
        it["note"] = f"Waiting for the seedbox to finish ({human(t.get('left', 0))} left)."
        return
    dest_dir = it.get("folder") or it["dest"]
    if not os.path.isdir(real_path(dest_dir)):
        it["note"] = (f"Downloaded, but this PC can't reach {dest_dir} right now. Open that drive in File "
                      f"Explorer (or cancel this and copy it by hand); it will start by itself.")
        return
    remote = connect()
    try:
        path = find_on_seedbox(remote, it["name"])
    finally:
        remote.close()
    if not path:
        it["misses"] = it.get("misses", 0) + 1
        it["note"] = f"Finished, but not found on the seedbox yet (check {it['misses']}); will keep looking."
        if it["misses"] >= 20:
            it["status"] = "error"
            it["note"] = f"Finished, but couldn't find {it['name']} under {CFG['seedbox']['downloads_dir']}. Copy it by hand."
        return
    it["seedbox_path"] = path
    job = new_job([path], it["library"], it["dest"])
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    it["status"], it["job"], it["note"] = "copying", job["id"], ""
    print(f"Auto-copy started: {it['name']} -> {it['dest']}")


def auto_copy_loop():
    """Every 30s: if a grabbed torrent has finished, copy just that item to its destination."""
    while True:
        time.sleep(AUTO_INTERVAL)
        try:
            with AUTO_LOCK:
                items = load_auto()
            waiting = [i for i in items if i["status"] in ("downloading", "copying")]
            changed = False
            for it in waiting:  # finished copies move on even if the torrent app or an update is in the way
                changed |= settle_copying(it)
            waiting = [i for i in waiting if i["status"] == "downloading"]
            if waiting and not UPDATE_PENDING["version"]:  # with an update waiting, start new copies after the restart
                torrents, err = rutorrent_list()
                by_name = {t["name"]: t for t in (torrents or [])} if torrents is not None else None
            else:
                by_name = None
            if by_name is None:
                waiting = []
            for it in waiting:
                before = (it["status"], it.get("note"))
                try:
                    auto_step(it, by_name)
                except Exception as ex:
                    it["note"] = f"Will retry: {ex}"
                    print(f"[auto-copy] {it['name']}: {ex}")
                changed |= before != (it["status"], it.get("note"))
            if changed:
                with AUTO_LOCK:
                    current = {i["id"]: i for i in load_auto()}
                    for it in items:
                        if it["id"] in current and current[it["id"]]["status"] != "cancelled":
                            current[it["id"]] = it
                    save_auto(list(current.values()))
        except Exception as ex:
            print(f"[auto-copy] {ex}")


