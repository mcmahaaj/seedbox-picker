# --------------------------------------------------------------------------
# Settings editable from the page (search + updates), saved into config.json
# --------------------------------------------------------------------------

@app.get("/api/settings")
def api_settings_get():
    p = CFG.get("prowlarr") or {}
    guess = request.remote_addr if request.remote_addr not in ("127.0.0.1", "::1") else "MAIN-PC-IP"
    return jsonify(prowlarr_url=p.get("url") or f"http://{guess}:9696", has_key=bool(p.get("api_key")),
                   update_source=CFG.get("update_source") or "",
                   seedbox_dirs={n: l.get("seedbox_dir", "") for n, l in CFG["libraries"].items()})


@app.post("/api/settings")
def api_settings_set():
    body = request.get_json(force=True) or {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
    raw.setdefault("prowlarr", {})
    url = (body.get("prowlarr_url") or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        abort(400, "Prowlarr address must start with http://")
    if "prowlarr_url" in body:
        raw["prowlarr"]["url"] = url
    url = raw["prowlarr"].get("url", "")
    if body.get("prowlarr_api_key"):
        raw["prowlarr"]["api_key"] = body["prowlarr_api_key"].strip()
    if "update_source" in body:
        raw["update_source"] = (body.get("update_source") or "").strip()
    dirs = body.get("seedbox_dirs") or {}
    if dirs:
        remote = connect()
        try:
            for name, d in dirs.items():
                if name not in raw.get("libraries", {}):
                    continue
                d = (d or "").strip()
                if d:
                    d = "/" + d.strip("/")
                    try:
                        e = info(remote, safe_remote(d))
                        if not e["dir"]:
                            raise FileNotFoundError
                    except FileNotFoundError:
                        abort(400, f"{name}: folder {d} doesn't exist on the seedbox. Nothing was saved.")
                raw["libraries"][name]["seedbox_dir"] = d
                CFG["libraries"][name]["seedbox_dir"] = d
        finally:
            remote.close()
    shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    CFG["prowlarr"] = raw["prowlarr"]
    CFG["update_source"] = raw.get("update_source", "")
    result = {"ok": True}
    if url and raw["prowlarr"].get("api_key"):
        try:
            prowlarr_get(f"{url}/api/v1/indexer", raw["prowlarr"]["api_key"], timeout=10)
            result["prowlarr"] = "Connected to Prowlarr ✓"
        except Exception as ex:
            result["prowlarr"] = f"Saved, but couldn't reach Prowlarr yet: {ex}"
    return jsonify(result)


