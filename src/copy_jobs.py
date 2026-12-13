# --------------------------------------------------------------------------
# Copy jobs
# --------------------------------------------------------------------------

JOBS = {}
JOBS_LOCK = threading.Lock()
COPY_LOCK = threading.Lock()  # one copy at a time keeps the seedbox and disk happy
RESUME_PATH = os.path.join(APP_DIR, "resume.json")  # copies to pick up again after a restart
UPDATE_PENDING = {"version": None}


def save_resume():
    """Remember unfinished copies you started by hand, so a restart (update, reboot) picks them up again."""
    with JOBS_LOCK:
        todo = [{"items": j["items"], "library": j["library"], "dest": j["dest"]}
                for j in JOBS.values() if j.get("manual") and j["status"] in ("queued", "running")]
    try:
        tmp = RESUME_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(todo, f, indent=1)
        os.replace(tmp, RESUME_PATH)
    except Exception as ex:
        print(f"Couldn't save resume list: {ex}")


def resume_jobs():
    try:
        with open(RESUME_PATH, "r", encoding="utf-8") as f:
            todo = json.load(f)
    except Exception:
        return 0
    for t in todo:
        job = new_job(t["items"], t["library"], t["dest"])
        job["manual"] = True
        log(job, "Picking this copy up again after a restart (files already copied are skipped).")
        threading.Thread(target=run_job, args=(job,), daemon=True).start()
    save_resume()
    return len(todo)


def new_job(items, library, dest):
    job = {
        "id": uuid.uuid4().hex[:8],
        "library": library,
        "dest": dest,
        "items": items,
        "status": "queued",
        "current": "",
        "bytes_done": 0,
        "bytes_total": 0,
        "log": [],
        "started": time.time(),
        "finished": None,
    }
    with JOBS_LOCK:
        JOBS[job["id"]] = job
    return job


def log(job, msg):
    job["log"].append(time.strftime("%H:%M:%S ") + msg)
    print(f"[job {job['id']}] {msg}")


def download_file(remote, job, entry, local):
    if os.path.exists(local):
        log(job, f"SKIPPED (already exists, not overwritten): {local}")
        job["bytes_done"] += entry["size"]
        return False
    partial = local + ".partial"
    if os.path.exists(partial):
        os.remove(partial)  # leftover from an interrupted run of this tool
    job["current"] = entry["name"]
    base_done = job["bytes_done"]

    def progress(done):
        job["bytes_done"] = base_done + done

    try:
        remote.download(entry["path"], partial, progress)
    except BaseException:
        if os.path.exists(partial):
            os.remove(partial)
        raise
    if os.path.exists(local):  # something appeared while copying: keep the existing one
        os.remove(partial)
        log(job, f"SKIPPED (appeared during copy, kept existing): {local}")
        return False
    os.rename(partial, local)  # os.rename never overwrites on Windows
    log(job, f"Copied: {local}")
    return True


def download_tree(remote, job, entry, local_dir):
    target = os.path.join(local_dir, safe_local_name(entry["name"]))
    if not entry["dir"]:
        return download_file(remote, job, entry, target)
    os.makedirs(target, exist_ok=True)
    copied = False
    for e in sorted(remote.list(entry["path"]), key=lambda a: a["name"]):
        copied |= bool(download_tree(remote, job, e, target))
    return copied


def _norm_win(p):
    return (p or "").replace("/", "\\").rstrip("\\").lower()


def _path_forms(p):
    """The ways one folder can be written: as given, and for a mapped drive (Z:\\...) also its
    share address (\\\\server\\share\\...), since Plex may know the folder by either one."""
    forms = [p]
    if IS_WINDOWS and p and len(p) >= 2 and p[1] == ":":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Network\\" + p[0].upper()) as k:
                forms.append(winreg.QueryValueEx(k, "RemotePath")[0].rstrip("\\") + p[2:])
        except OSError:
            pass
    return forms


def _plex_sections(base, token):
    req = urllib.request.Request(base + "/library/sections",
                                 headers={"Accept": "application/json", "X-Plex-Token": token})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace")).get("MediaContainer", {}).get("Directory", []) or []


def plex_match_folder(sections, dest):
    """Which Plex library holds this folder, and the folder written the way Plex knows it.
    Returns (section key, library title, path for Plex) or None."""
    best = None
    for sec in sections:
        for loc in sec.get("Location") or []:
            lp = loc.get("path") or ""
            if not lp:
                continue
            for lf in _path_forms(lp):
                ln = _norm_win(lf)
                for df in _path_forms(dest):
                    dn = _norm_win(df)
                    if ln and (dn == ln or dn.startswith(ln + "\\")):
                        rest = df.replace("/", "\\").rstrip("\\")[len(ln):].lstrip("\\")
                        sep = "/" if "/" in lp and "\\" not in lp else "\\"
                        path = lp.rstrip("/\\") + (sep + rest.replace("\\", sep) if rest else "")
                        if best is None or len(ln) > best[0]:
                            best = (len(ln), str(sec.get("key") or ""), sec.get("title") or "Plex", path)
    return best[1:] if best else None


def plex_refresh(job, library):
    """Ask Plex to scan just the folder the files went into, in whichever Plex library holds it.
    The result goes on the transfer card (job["plex_scan"]) as well as the log."""
    def done(ok, msg):
        job["plex_scan"] = {"ok": ok, "msg": msg, "t": time.time()}
        log(job, msg)
        return ok

    plex = CFG.get("plex") or {}
    base = (plex.get("url") or "http://127.0.0.1:32400").rstrip("/")
    token = _plex_token()
    if not token:
        return done(False, "Plex not told about the new files: no Plex sign-in token found on this PC "
                           "(add \"token\" under \"plex\" in config.json). Scan the library by hand in Plex.")
    dest = job["dest"]
    configured = str((CFG["libraries"].get(library) or {}).get("plex_section_id") or "")
    try:
        sections = _plex_sections(base, token)
    except urllib.error.HTTPError as ex:
        return done(False, "Plex refused the scan request (" + (
            "sign-in token not accepted" if ex.code in (401, 403) else f"{ex.code} {ex.reason}") + "). Scan by hand in Plex.")
    except Exception as ex:
        return done(False, f"Couldn't reach Plex at {base} to scan ({ex}). Is Plex running? Scan by hand in Plex.")
    hit = plex_match_folder(sections, dest)
    if hit:
        section, title, path = hit
        url = f"{base}/library/sections/{section}/refresh?path=" + urllib.parse.quote(path, safe="")
        what = f"Plex is scanning {path} in its {title} library"
    elif configured and any(str(s.get("key")) == configured for s in sections):
        title = next(s.get("title") for s in sections if str(s.get("key")) == configured)
        url, what = f"{base}/library/sections/{configured}/refresh", f"Plex is rescanning its whole {title} library"
        log(job, f"{dest} isn't inside any folder Plex lists for its libraries; rescanning {title} instead.")
    else:
        return done(False, f"Plex has no library that includes {dest}. In Plex, edit the right library and add "
                           f"that folder (or its drive's folder), then the new files will show up.")
    try:
        urllib.request.urlopen(urllib.request.Request(url, headers={"X-Plex-Token": token}), timeout=15).read()
    except Exception as ex:
        return done(False, f"Plex scan request failed ({ex}). Files are copied; scan by hand in Plex.")
    return done(True, what + "; the new files should appear in a minute or two.")


def run_job(job):
    with COPY_LOCK:
        job["status"] = "running"
        dest = real_path(job["dest"])
        remote = None
        try:
            remote = connect()
            entries = [info(remote, p) for p in job["items"]]
            job["bytes_total"] = sum(walk_size(remote, e) for e in entries)
            os.makedirs(dest, exist_ok=True)
            free = shutil.disk_usage(dest).free
            if free < job["bytes_total"] + 1024 ** 3:  # keep at least 1 GB spare
                raise RuntimeError(f"Not enough free space in {dest}: need {human(job['bytes_total'])}, "
                                   f"have {human(free)} (keeping 1 GB spare). Nothing was copied.")
            log(job, f"Copying {len(entries)} item(s), {human(job['bytes_total'])}, into {dest}")
            any_copied = False
            for e in entries:
                any_copied |= bool(download_tree(remote, job, e, dest))
            job["current"] = ""
            if any_copied:
                job["plex_scan"] = {"ok": None, "msg": "Asking Plex to scan the new files..."}
                plex_refresh(job, job["library"])
            else:
                log(job, "Nothing new was copied, so Plex wasn't asked to scan.")
            job["status"] = "done"
            log(job, "Finished.")
        except Exception as ex:
            job["status"] = "error"
            log(job, f"ERROR: {ex}")
        finally:
            job["finished"] = time.time()
            if remote:
                remote.close()
            if job.get("manual"):
                save_resume()
            with PLEX_INDEX_LOCK:  # the Plex PC search should see what just landed
                for k in [k for k in PLEX_INDEX if str(job.get("dest", "")).lower().startswith(k.lower())]:
                    PLEX_INDEX.pop(k, None)
            for kind in ("tv", "eps", "movie"):  # "have" badges should see it too (rebuilt in the background)
                c = _INPLEX_CACHE.get(kind)
                if c:
                    _INPLEX_CACHE[kind] = (0, c[1])


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


