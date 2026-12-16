# --------------------------------------------------------------------------
# Settings editable from the page (search + updates), saved into config.json
# --------------------------------------------------------------------------

@app.get("/api/settings")
def api_settings_get():
    p = CFG.get("prowlarr") or {}
    guess = request.remote_addr if client_kind() == "home" else "127.0.0.1"
    return jsonify(prowlarr_url=p.get("url") or f"http://{guess}:9696", has_key=bool(p.get("api_key")),
                   has_pin=bool(CFG.get("access_pin")), client=client_kind(),
                   update_source=CFG.get("update_source") or "",
                   seedbox_dirs={n: l.get("seedbox_dir", "") for n, l in CFG["libraries"].items()},
                   seedbox_labels={n: label_for(n) for n in CFG["libraries"]})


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
    key = (body.get("prowlarr_api_key") or "").strip()
    if key:
        # A browser can autofill a saved password (e.g. the access PIN) into this box. Only save a key
        # Prowlarr accepts, so a wrong one can't silently break search.
        if key == CFG.get("access_pin") or key == (body.get("access_pin") or "").strip():
            abort(400, "That's your access PIN, not a Prowlarr API key. Nothing was saved.")
        if url:
            try:
                prowlarr_get(f"{url}/api/v1/indexer", key, timeout=10)
            except urllib.error.HTTPError as ex:
                if ex.code == 401:
                    abort(400, "Prowlarr didn't accept that API key (Prowlarr → Settings → General → API Key). Nothing was saved.")
            except Exception:
                pass  # Prowlarr unreachable right now: save it, the result line below says so
        raw["prowlarr"]["api_key"] = key
    new_pin = None
    if body.get("access_pin") is not None and str(body.get("access_pin")).strip() != "":
        new_pin = str(body["access_pin"]).strip()
        if len(new_pin) < 6 or len(new_pin) > 64:
            abort(400, "The access PIN needs at least 6 characters. Nothing was saved.")
        raw["access_pin"] = new_pin
    elif body.get("clear_pin"):
        new_pin = ""
        raw["access_pin"] = ""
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
    for name, lab in (body.get("seedbox_labels") or {}).items():
        if name in raw.get("libraries", {}):
            lab = (lab or "").strip()[:60]
            raw["libraries"][name]["label"] = lab
            CFG["libraries"][name]["label"] = lab
    shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    CFG["prowlarr"] = raw["prowlarr"]
    CFG["update_source"] = raw.get("update_source", "")
    if new_pin is not None:
        CFG["access_pin"] = new_pin
    result = {"ok": True}
    if url and raw["prowlarr"].get("api_key"):
        try:
            prowlarr_get(f"{url}/api/v1/indexer", raw["prowlarr"]["api_key"], timeout=10)
            result["prowlarr"] = "Connected to Prowlarr ✓"
        except Exception as ex:
            result["prowlarr"] = f"Saved, but couldn't reach Prowlarr yet: {ex}"
    resp = jsonify(result)
    if new_pin:  # keep this device logged in with the new PIN
        resp.set_cookie("auth", _pin_token(new_pin), httponly=True, samesite="Strict", max_age=60 * 60 * 24 * 30)
    return resp


