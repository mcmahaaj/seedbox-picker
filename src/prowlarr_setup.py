# --------------------------------------------------------------------------
# One-click Prowlarr: find it on this PC (and read its API key), or install it
# --------------------------------------------------------------------------

PROWLARR_SETUP = {"running": False, "step": "", "error": "", "done": False}


def _prowlarr_local():
    """(api_key, port) from a Prowlarr installed on this PC, or (None, None)."""
    dirs = [os.environ.get("ProgramData") or r"C:\ProgramData", os.environ.get("LOCALAPPDATA") or "",
            os.path.join(os.path.expanduser("~"), ".config")]
    for d in dirs:
        path = os.path.join(d, "Prowlarr", "config.xml")
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                xml = f.read()
        except OSError:
            continue
        k = _re.search(r"<ApiKey>\s*([A-Za-z0-9]+)\s*</ApiKey>", xml)
        pt = _re.search(r"<Port>\s*(\d+)\s*</Port>", xml)
        if k:
            return k.group(1), int(pt.group(1)) if pt else 9696
    return None, None


def _prowlarr_alive(url, key):
    """True if Prowlarr answers with this key, 401 if it answers but rejects the key, else False."""
    try:
        prowlarr_get(f"{url}/api/v1/system/status", key, timeout=5)
        return True
    except urllib.error.HTTPError as ex:
        return 401 if ex.code == 401 else False
    except Exception:
        return False


def _prowlarr_running(port=9696):
    """True if something answers like Prowlarr on this PC (its /ping needs no key)."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=4) as r:
            return b"ok" in r.read(200).lower()
    except Exception:
        return False


def _save_prowlarr(url, key):
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
    raw["prowlarr"] = dict(raw.get("prowlarr") or {}, url=url, api_key=key)
    shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    CFG["prowlarr"] = raw["prowlarr"]
    _INDEXERS["list"] = None


def _prowlarr_install():
    st = PROWLARR_SETUP
    try:
        st["step"] = "Looking for Prowlarr on this PC..."
        key, port = _prowlarr_local()
        if not key and _prowlarr_running():
            raise RuntimeError("Prowlarr is already running on this PC, but its API key couldn't be read. "
                               "Enter http://127.0.0.1:9696 as the Prowlarr address below, paste the key from "
                               "Prowlarr → Settings → General → API Key, and click Save.")
        if not key:
            if not IS_WINDOWS:
                raise RuntimeError("Automatic install only works on Windows. Install Prowlarr from prowlarr.com, then click this again.")
            st["step"] = "Finding the latest Prowlarr release..."
            rel = json.loads(_http_get("https://api.github.com/repos/Prowlarr/Prowlarr/releases/latest", 30))
            asset = next((a for a in rel.get("assets", []) if a["name"].endswith("windows-core-x64-installer.exe")), None)
            if not asset or not asset["browser_download_url"].startswith("https://github.com/Prowlarr/Prowlarr/releases/download/"):
                raise RuntimeError("Couldn't find the Windows installer in Prowlarr's latest release.")
            st["step"] = f"Downloading Prowlarr {rel.get('tag_name', '')} from its official GitHub page..."
            data = _http_get(asset["browser_download_url"], 600)
            exe = os.path.join(tempfile.gettempdir(), asset["name"])
            with open(exe, "wb") as f:
                f.write(data)
            st["step"] = ("Installing Prowlarr. Windows will ask on the Plex PC's screen whether to allow it: "
                          "click Yes there. (Waiting up to 5 minutes.)")
            ps = (f"Start-Process -FilePath '{exe}' -ArgumentList '/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/SP-' "
                  f"-Verb RunAs -Wait")
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=330,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode != 0:
                raise RuntimeError("The install didn't run (was the Windows prompt declined?). "
                                   + (r.stderr or "").strip()[:200])
            st["step"] = "Starting Prowlarr for the first time..."
            for _ in range(45):
                key, port = _prowlarr_local()
                if key:
                    break
                time.sleep(2)
            if not key:
                raise RuntimeError("Prowlarr installed but hasn't started yet. Restart the PC, then click this again.")
        url = f"http://127.0.0.1:{port}"
        st["step"] = "Connecting to Prowlarr..."
        for i in range(30):
            ok = _prowlarr_alive(url, key)
            if ok is True:
                break
            if ok == 401:  # the key file may have just changed (e.g. a restored backup): read it again once
                key2, port2 = _prowlarr_local()
                if key2 and key2 != key:
                    key, port, url = key2, port2, f"http://127.0.0.1:{port2}"
                    continue
                raise RuntimeError("Prowlarr on this PC rejected the API key in its settings file. Restart Prowlarr, "
                                   "or paste the key from Prowlarr → Settings → General → API Key below and click Save.")
            st["step"] = f"Connecting to Prowlarr... (waiting for it to answer, {60 - i * 2}s left)"
            time.sleep(2)
        else:
            raise RuntimeError(f"Found Prowlarr on this PC but it isn't answering at {url}. Make sure it's running, then click again.")
        if os.path.exists(CONFIG_PATH):
            _save_prowlarr(url, key)
        st["url"] = url
        st["step"], st["done"] = "Prowlarr is connected ✓", True
    except Exception as ex:
        st["error"] = str(ex)
    finally:
        st["running"] = False


@app.get("/api/prowlarr/setup")
def api_prowlarr_setup_status():
    key, port = _prowlarr_local()
    p = CFG.get("prowlarr") or {}
    return jsonify(dict(PROWLARR_SETUP, found=bool(key), windows=IS_WINDOWS,
                        connected=bool(p.get("url") and p.get("api_key")), url=p.get("url") or ""))


@app.post("/api/prowlarr/setup")
def api_prowlarr_setup():
    if PROWLARR_SETUP["running"]:
        return jsonify(ok=True)
    PROWLARR_SETUP.update(running=True, step="Starting...", error="", done=False)
    threading.Thread(target=_prowlarr_install, daemon=True).start()
    return jsonify(ok=True)

