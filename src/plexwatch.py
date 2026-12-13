# --------------------------------------------------------------------------
# Plex watchdog: if Plex Media Server on this PC crashes, quits or freezes,
# start it again. Windows only. On/off in ⚙ Settings (config: plex.watchdog).
# --------------------------------------------------------------------------

PLEX_EXE = "Plex Media Server.exe"
PLEXWATCH_PATH = os.path.join(APP_DIR, "plex_watchdog.json")
PLEXWATCH_EVERY = 60          # seconds between checks
PLEXWATCH_DOWN_CHECKS = 2     # Plex not running for this many checks in a row -> start it
PLEXWATCH_HUNG_CHECKS = 5     # running but not answering this many checks in a row -> restart it
PLEXWATCH_MAX_PER_HOUR = 3    # then stop trying and say so, instead of looping
PLEXWATCH = {"state": "starting", "msg": "Checking Plex...", "last_check": 0, "down": 0, "hung": 0,
             "paused_until": 0}
_PLEXWATCH_LOCK = threading.Lock()


def _plexwatch_load():
    try:
        with open(PLEXWATCH_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"events": [], "exe": ""}


def _plexwatch_save(d):
    d["events"] = d.get("events", [])[-30:]
    try:
        with open(PLEXWATCH_PATH + ".tmp", "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
        os.replace(PLEXWATCH_PATH + ".tmp", PLEXWATCH_PATH)
    except Exception as ex:
        print(f"[plex watchdog] couldn't save its log: {ex}")


def _plexwatch_event(kind, msg):
    print(f"[plex watchdog] {msg}")
    with _PLEXWATCH_LOCK:
        d = _plexwatch_load()
        d.setdefault("events", []).append({"t": time.time(), "kind": kind, "msg": msg})
        _plexwatch_save(d)


def plexwatch_enabled():
    w = (CFG.get("plex") or {}).get("watchdog")
    return True if w is None else bool(w)  # on unless switched off


def _plex_is_local():
    url = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").lower()
    host = urllib.parse.urlparse(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1", "") or host == (os.environ.get("COMPUTERNAME") or "").lower()


def _tasklist():
    """Names of running programs (lower case)."""
    r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=30,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return {line.split('","')[0].strip('"').lower() for line in r.stdout.splitlines() if line.startswith('"')}


def _plex_updating(names):
    """Plex's own updater/installer is running: leave Plex alone while it swaps versions."""
    return any(n.startswith("plexmediaserver-") or n in ("plex update service.exe", "plexupdater.exe")
               or (n.startswith("plex") and "install" in n) for n in names)


def _plex_answers():
    base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
    try:  # /identity answers without a sign-in token
        with urllib.request.urlopen(base + "/identity", timeout=15) as r:
            return r.status == 200
    except urllib.error.HTTPError as ex:
        return ex.code < 500  # it answered, just not with 200
    except Exception:
        return False


def _plex_running_path():
    """Where the running Plex Media Server.exe lives (remembered so we can start it later)."""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "(Get-Process -Name 'Plex Media Server' -ErrorAction SilentlyContinue | Select-Object -First 1).Path"],
                           capture_output=True, text=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        p = r.stdout.strip()
        return p if p.lower().endswith(".exe") and os.path.exists(p) else ""
    except Exception:
        return ""


def plex_exe_path():
    p = ((CFG.get("plex") or {}).get("exe_path") or "").strip()
    if p and os.path.exists(p):
        return p
    p = _plexwatch_load().get("exe") or ""
    if p and os.path.exists(p):
        return p
    cands = []
    try:
        import winreg
        for hive, key in ((winreg.HKEY_CURRENT_USER, r"Software\Plex, Inc.\Plex Media Server"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Plex, Inc.\Plex Media Server"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Plex, Inc.\Plex Media Server")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    cands.append(os.path.join(winreg.QueryValueEx(k, "InstallFolder")[0], PLEX_EXE))
            except OSError:
                pass
    except ImportError:
        pass
    for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        if os.environ.get(env):
            cands.append(os.path.join(os.environ[env], "Plex", "Plex Media Server", PLEX_EXE))
    return next((c for c in cands if os.path.exists(c)), "")


def plex_start(exe):
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP: outlives this app
    subprocess.Popen([exe], cwd=os.path.dirname(exe), creationflags=flags, close_fds=True)


def plex_kill():
    subprocess.run(["taskkill", "/IM", PLEX_EXE, "/T", "/F"], capture_output=True, timeout=60,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _plexwatch_restart(reason, kill_first):
    W = PLEXWATCH
    recent = [e for e in _plexwatch_load().get("events", [])
              if e.get("kind") == "restart" and e.get("t", 0) > time.time() - 3600]
    if len(recent) >= PLEXWATCH_MAX_PER_HOUR:
        W.update(state="gave_up", paused_until=time.time() + 3600,
                 msg=f"Plex keeps stopping: restarted it {len(recent)} times in the last hour. "
                     "Pausing for an hour; check Plex on the PC.")
        _plexwatch_event("gave_up", W["msg"])
        return
    exe = plex_exe_path()
    if not exe:
        W.update(state="error", msg="Plex stopped, but Plex Media Server.exe wasn't found on this PC. "
                                    "Set plex.exe_path in config.json.")
        if not any(e.get("kind") == "no_exe" for e in _plexwatch_load().get("events", [])[-3:]):
            _plexwatch_event("no_exe", W["msg"])
        return
    try:
        if kill_first:
            plex_kill()
            time.sleep(5)
        plex_start(exe)
    except Exception as ex:
        W.update(state="error", msg=f"Couldn't start Plex: {ex}")
        _plexwatch_event("error", W["msg"])
        return
    W.update(state="restarting", msg="Plex was restarted, waiting for it to come back...", down=0, hung=0)
    _plexwatch_event("restart", f"Restarted Plex ({reason}).")


_PLEXWATCH_CHECKING = threading.Lock()


def plexwatch_check():
    if not _PLEXWATCH_CHECKING.acquire(blocking=False):
        return  # a check is already running (switch flipped mid-check)
    try:
        _plexwatch_check()
    finally:
        _PLEXWATCH_CHECKING.release()


def _plexwatch_check():
    W = PLEXWATCH
    W["last_check"] = time.time()
    if not plexwatch_enabled():
        W.update(state="off", msg="Off: Plex won't be restarted automatically.", down=0, hung=0)
        return
    if W["paused_until"] > time.time():
        return
    names = _tasklist()
    running = PLEX_EXE.lower() in names
    if _plexwatch_load().get("held_off"):
        if running and _plex_answers():  # someone started Plex by hand: watch it again
            _plexwatch_set_held(False)
            _plexwatch_event("on", "Plex was started again; watching it.")
        else:
            W.update(state="stopped", msg="Plex is switched off. It won't be restarted until you switch it on.",
                     down=0, hung=0, was_down=False)
            return
    if not running and _plex_updating(names):
        W.update(state="updating", msg="Plex is installing an update; leaving it alone.", down=0, hung=0)
        return
    if running and _plex_answers():
        if W["state"] in ("restarting", "gave_up", "error") and W.get("was_down"):
            _plexwatch_event("back", "Plex is answering again.")
        W.update(state="ok", msg="Plex is running.", down=0, hung=0, was_down=False)
        with _PLEXWATCH_LOCK:
            d = _plexwatch_load()
            if not d.get("exe") or not os.path.exists(d["exe"]):
                p = _plex_running_path()
                if p:
                    d["exe"] = p
                    _plexwatch_save(d)
        return
    W["was_down"] = True
    if not running:
        W["hung"] = 0
        W["down"] += 1
        W.update(state="down", msg="Plex isn't running.")
        if W["down"] >= PLEXWATCH_DOWN_CHECKS:
            _plexwatch_restart("it had stopped", kill_first=False)
    else:
        W["down"] = 0
        W["hung"] += 1
        W.update(state="hung", msg=f"Plex is running but not answering ({W['hung']} check(s) in a row).")
        if W["hung"] >= PLEXWATCH_HUNG_CHECKS:
            _plexwatch_restart("it was frozen, not answering for ~5 minutes", kill_first=True)


def _plexwatch_set_held(on):
    with _PLEXWATCH_LOCK:
        d = _plexwatch_load()
        d["held_off"] = bool(on)
        _plexwatch_save(d)


def plex_stop_gently():
    """Ask Plex to close (like quitting it from the tray); force it only if it won't."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(["taskkill", "/IM", PLEX_EXE], capture_output=True, timeout=60, creationflags=flags)
    for _ in range(20):
        time.sleep(1)
        if PLEX_EXE.lower() not in _tasklist():
            return
    plex_kill()


_PLEX_LIVE = {"t": 0, "ok": None}


def plex_live():
    """Is Plex answering right now? (checked at most every 10 seconds)"""
    if time.time() - _PLEX_LIVE["t"] > 10:
        _PLEX_LIVE.update(t=time.time(), ok=_plex_answers())
    return _PLEX_LIVE["ok"]


def plexwatch_loop():
    time.sleep(20)  # let Windows finish starting things after boot
    while True:
        try:
            plexwatch_check()
        except Exception as ex:
            PLEXWATCH.update(state="error", msg=f"Watchdog check failed: {ex}")
            print(f"[plex watchdog] check failed: {ex}")
        time.sleep(PLEXWATCH_EVERY)


def plexwatch_start():
    if not IS_WINDOWS:
        PLEXWATCH.update(state="unsupported", msg="Only works when this app runs on Windows.")
        return
    if not _plex_is_local():
        PLEXWATCH.update(state="unsupported", msg="Plex isn't on this PC (plex.url points elsewhere).")
        return
    threading.Thread(target=plexwatch_loop, daemon=True).start()


@app.get("/api/plexwatch")
def api_plexwatch():
    W = PLEXWATCH
    d = _plexwatch_load()
    ev = d.get("events", [])[-10:][::-1]
    return jsonify(enabled=plexwatch_enabled(), state=W["state"], msg=W["msg"], last_check=W["last_check"],
                   events=ev, exe=plex_exe_path() if IS_WINDOWS else "", live=plex_live(),
                   held_off=bool(d.get("held_off")), can_power=IS_WINDOWS and _plex_is_local())


@app.post("/api/plex/power")
def api_plex_power():
    """The on/off switch on the Plex PC panel: start or stop Plex Media Server itself."""
    if not (IS_WINDOWS and _plex_is_local()):
        abort(400, "Plex can only be switched on or off when it runs on this PC.")
    on = bool((request.get_json(force=True) or {}).get("on"))
    W = PLEXWATCH
    if on:
        _plexwatch_set_held(False)
        W["paused_until"] = 0
        if PLEX_EXE.lower() not in _tasklist():
            exe = plex_exe_path()
            if not exe:
                abort(400, "Couldn't find Plex Media Server.exe on this PC. Set plex.exe_path in config.json.")
            plex_start(exe)
            _plexwatch_event("power_on", "You switched Plex on.")
        W.update(state="restarting", msg="Starting Plex...", down=0, hung=0, was_down=False)
    else:
        _plexwatch_set_held(True)  # first, so the watchdog won't bring it back
        W.update(state="stopped", msg="Stopping Plex...", down=0, hung=0)
        try:
            plex_stop_gently()
        except Exception as ex:
            abort(500, f"Couldn't stop Plex: {ex}")
        W.update(state="stopped", msg="Plex is switched off. It won't be restarted until you switch it on.")
        _plexwatch_event("power_off", "You switched Plex off.")
    _PLEX_LIVE["t"] = 0
    return api_plexwatch()


@app.post("/api/plexwatch")
def api_plexwatch_set():
    on = bool((request.get_json(force=True) or {}).get("enabled"))
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
    raw.setdefault("plex", {})["watchdog"] = on
    shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    CFG.setdefault("plex", {})["watchdog"] = on
    PLEXWATCH["paused_until"] = 0
    if on and PLEXWATCH["state"] in ("off", "gave_up"):
        PLEXWATCH.update(state="starting", msg="Checking Plex...")
    _plexwatch_event("on" if on else "off", "Auto-restart turned " + ("on." if on else "off."))
    if on and PLEXWATCH["state"] != "unsupported":
        threading.Thread(target=plexwatch_check, daemon=True).start()
    elif not on:
        PLEXWATCH.update(state="off", msg="Off: Plex won't be restarted automatically.")
    return api_plexwatch()


