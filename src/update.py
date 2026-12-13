# --------------------------------------------------------------------------
# Self-update. Only replaces the app's own files; never config.json,
# autocopy.json, start.bat or the saved password.
# update_source in config.json is either "github:owner/repo" or a folder path
# (e.g. a shared folder like \\MAINPC\seedbox-picker).
# --------------------------------------------------------------------------

# The app's own files are listed in files.txt (see app_files() in seedbox_picker.py).
VERSION_PATH = os.path.join(APP_DIR, "VERSION")
RESTART_CODE = 3


def current_version():
    try:
        with open(VERSION_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return "unknown"


RUNNING_VERSION = current_version()   # the code actually running; the file on disk can be newer until a restart


def _ssl_context():
    """Verify HTTPS with Windows' own certificate store (truststore), which knows
    roots Python's bundled list misses; fall back to certifi, then the default."""
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "seedbox-picker-updater"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
        return r.read()


def update_latest():
    """Returns (latest_version, fetch_files) where fetch_files() -> {name: bytes}.
    Names are paths like "src/update.py"; the list comes from the new version's files.txt."""
    src = (CFG.get("update_source") or "").strip()
    if not src:
        return None, None
    if src.startswith("github:"):
        repo = src.split(":", 1)[1].strip("/")
        branch = CFG.get("update_branch") or "main"
        vtxt = _http_get(f"https://raw.githubusercontent.com/{repo}/{branch}/VERSION").decode().strip()

        def fetch():
            # One file at a time from raw.githubusercontent.com (same host as the version check)
            def get(n):
                return _http_get(f"https://raw.githubusercontent.com/{repo}/{branch}/{n}?v={vtxt}", 120)
            files = {MANIFEST: get(MANIFEST)}
            for n in parse_manifest(files[MANIFEST].decode("utf-8")):
                files[n] = get(n)
            return files
        return vtxt, fetch
    folder = src

    def fetch_dir():
        def get(n):
            with open(os.path.join(folder, *n.split("/")), "rb") as f:
                return f.read()
        files = {MANIFEST: get(MANIFEST)}
        for n in parse_manifest(files[MANIFEST].decode("utf-8")):
            files[n] = get(n)
        return files
    with open(os.path.join(folder, "VERSION"), "r", encoding="utf-8") as f:
        return f.read().strip(), fetch_dir


def apply_update(files):
    """Check the whole download first, then swap the files in. The old ones go to previous_version/."""
    if MANIFEST not in files:
        raise RuntimeError("Update package is incomplete; nothing was changed.")
    wanted = parse_manifest(files[MANIFEST].decode("utf-8"))
    if any(n not in files for n in wanted) or "seedbox_picker.py" not in files or "VERSION" not in files:
        raise RuntimeError("Update package is incomplete; nothing was changed.")
    for name, data in files.items():
        if name.endswith(".py"):
            compile(data, name, "exec")  # refuse a broken download
    backup = os.path.join(APP_DIR, "previous_version")
    for name, data in files.items():
        target = os.path.join(APP_DIR, *name.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.exists(target):
            old = os.path.join(backup, *name.split("/"))
            os.makedirs(os.path.dirname(old), exist_ok=True)
            shutil.copy2(target, old)
        with open(target + ".new", "wb") as f:
            f.write(data)
        os.replace(target + ".new", target)


def check_update():
    try:
        latest, fetch = update_latest()
    except Exception as ex:
        return {"configured": True, "error": str(ex), "current": current_version()}
    if latest is None:
        return {"configured": False, "current": current_version()}
    return {"configured": True, "current": current_version(), "latest": latest,
            "available": latest != current_version()}


@app.get("/api/update/check")
def api_update_check():
    return jsonify(dict(check_update(), pending=UPDATE_PENDING["version"], running=RUNNING_VERSION))


def copies_running():
    with JOBS_LOCK:
        return any(j["status"] in ("queued", "running") for j in JOBS.values())


def _install_when_idle():
    """Wait for running copies to finish (new auto-copies hold off meanwhile), then update and restart."""
    while copies_running():
        time.sleep(5)
    try:
        latest, fetch = update_latest()
        apply_update(fetch())
    except Exception as ex:
        print(f"Waiting update failed, nothing was changed: {ex}")
        UPDATE_PENDING["version"] = None
        return
    print(f"Copies finished. Updated to {latest}. Restarting...")
    time.sleep(1.5)
    restart_self()


@app.post("/api/update/apply")
def api_update_apply():
    latest, fetch = update_latest()
    if latest is None:
        abort(400, "No update_source in config.json")
    if copies_running():
        if not UPDATE_PENDING["version"]:
            UPDATE_PENDING["version"] = latest
            threading.Thread(target=_install_when_idle, daemon=True).start()
            print(f"Update {latest} will install when the current copy finishes.")
        return jsonify(ok=True, deferred=True, version=latest)
    try:
        apply_update(fetch())
    except Exception as ex:
        abort(500, f"Update failed, nothing was changed: {ex}")
    print(f"Updated to {latest}. Restarting...")
    threading.Timer(1.5, restart_self).start()
    return jsonify(ok=True, version=latest)


