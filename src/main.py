def main():
    global CFG, PASSWORD
    if is_hidden():
        log = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
        print(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} starting in background ====")
    if not os.path.exists(CONFIG_PATH):
        return run_setup()
    CFG = load_config()
    if is_hidden():  # after a self-restart the old copy may still be letting go of the port
        for _ in range(20):
            if not port_in_use(CFG["listen_port"]):
                break
            time.sleep(1)
    if port_in_use(CFG["listen_port"]):
        print(f"Seedbox Picker is already running. Open http://localhost:{CFG['listen_port']}")
        if not is_hidden() and "--console" not in sys.argv:
            print("(To restart it, run stop.bat first.)")
        return
    print(f"Seedbox Picker version {current_version()}")
    startup_update()
    PASSWORD = get_password(CFG, reset="--reset-password" in sys.argv)
    print("Testing seedbox connection...")
    try:
        r = connect()
        r.list(CFG["seedbox"]["remote_root"])
        r.close()
    except ftplib.error_perm as ex:
        sys.exit(f"Seedbox refused the login ({ex}). If the password changed, run again with --reset-password.")
    except Exception as ex:
        sd = CFG["seedbox"]
        port = sd.get("port") or (22 if sd.get("protocol") == "sftp" else 21)
        sys.exit(f"Could not reach the seedbox at {sd['host']} port {port} ({sd.get('protocol', 'ftps')}): {ex}\n"
                 "Check that the port in config.json matches the Port box in FileZilla's Site Manager.")
    print("Connected OK.")
    try:
        mapped = auto_map_seedbox_dirs()
        for n, p in mapped.items():
            print(f"{n} torrents will download to {p} on the seedbox.")
    except Exception as ex:
        print(f"Couldn't match seedbox download folders ({ex}); set them in Settings.")
    rt = CFG.get("rutorrent") or {}
    if rt.get("url"):
        global RUTORRENT_PASSWORD
        if rt.get("separate_login"):
            acct = f"{rt.get('username') or CFG['seedbox']['username']}@{rt['url']}"
            RUTORRENT_PASSWORD = get_password(CFG, reset="--reset-password" in sys.argv, account=acct, label="ruTorrent")
        torrents, err = rutorrent_list()
        if err:
            print(f"Note: download progress won't show ({err}). Everything else works.")
            print('      If ruTorrent uses a different password, set "separate_login": true under "rutorrent" in config.json.')
        else:
            print(f"{client_name()} OK ({len(torrents)} torrents).")
    threading.Thread(target=auto_copy_loop, daemon=True).start()
    threading.Thread(target=pins_loop, daemon=True).start()
    with AUTO_LOCK:
        allx = load_auto()
        for i in allx:  # older versions gave up when a download sat in a subfolder: retry those
            if i["status"] == "error" and "not found" in (i.get("note") or ""):
                i["status"], i["note"], i["misses"] = "downloading", "Retrying: looking in subfolders now", 0
        save_auto(allx)
        pending = [i for i in load_auto() if i["status"] in ("downloading", "copying")]
        for i in pending:
            if i["status"] == "copying":
                i["status"] = "downloading"  # app restarted mid-copy: try again (existing files are skipped)
        if pending:
            allitems = {i["id"]: i for i in load_auto()}
            allitems.update({i["id"]: i for i in pending})
            save_auto(list(allitems.values()))
    if pending:
        print(f"{len(pending)} grabbed download(s) waiting to auto-copy.")
    port = CFG["listen_port"]
    if IS_WINDOWS and not is_hidden() and "--console" not in sys.argv:
        try:
            path = install_autostart()
            launch_background()
            print("\n✓ Seedbox Picker is now running in the background, and will start by itself with Windows.")
            print(f"  Open http://localhost:{port} here, or http://<this-PC's-IP>:{port} from your other PC.")
            print("  You can close this window. To stop it, run stop.bat. Log: app.log")
            return
        except Exception as ex:
            print(f"Couldn't switch to background mode ({ex}); running in this window instead.")
    print(f"\nOpen http://localhost:{port} on this PC, or http://<this-PC's-IP>:{port} from your other computer.")
    print("Close this window to stop the app.\n")
    n = resume_jobs()
    if n:
        print(f"Picking up {n} copy job(s) that a restart interrupted.")
    p = CFG.get("prowlarr") or {}
    if p.get("url") and p.get("api_key"):  # warm up Discover so the first look is instant
        _load_browse_cache()
        _browse_refresh_bg("movies", 1.0)
        for c in ("movies", "tv"):
            _have_index("movie" if c == "movies" else "tv")
        _have_index("eps")
    plexwatch_start()  # restarts Plex Media Server if it crashes or stops (⚙ Settings to turn off)
    from waitress import serve  # production-grade server that works well on Windows

    serve(app, host=CFG["listen_host"], port=port, threads=8)

