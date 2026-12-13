"""
Seedbox Picker
--------------
A small web app that runs on the Plex PC. Open it from any browser on your home
network, browse your seedbox over FTPS (or SFTP), tick the files or folders you want, pick
a Plex library, and it copies ONLY those items into that library folder.

Safety rules built in:
  * It never deletes or changes anything on the seedbox (it only lists folders and downloads).
  * It never overwrites or deletes anything on the Plex PC. If the destination
    already exists, that item is skipped and reported.
  * Downloads go to a ".partial" file first and are renamed only when complete,
    so Plex never sees half-copied files.
"""

import json
import os
import posixpath
import shutil
import stat
import sys
import threading
import time
import uuid
import getpass
import io
import zipfile
import subprocess
import tempfile
import base64
import urllib.parse
import urllib.request
import urllib.error

import calendar
import ftplib
import ssl

from flask import Flask, jsonify, request, Response, abort

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
DEFAULT_UPDATE_SOURCE = "github:mcmahaaj/seedbox-picker"
KEYRING_SERVICE = "seedbox-picker"

# --------------------------------------------------------------------------
# Config and password
# --------------------------------------------------------------------------


def load_config():
    if not os.path.exists(CONFIG_PATH):
        sys.exit(
            f"config.json not found next to this script ({CONFIG_PATH}).\n"
            "Copy config.example.json to config.json and fill it in."
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    s = cfg["seedbox"]
    s["remote_root"] = posixpath.normpath(s.get("remote_root") or "/") or "/"
    cfg.setdefault("listen_host", "0.0.0.0")
    cfg.setdefault("listen_port", 8765)
    cfg.setdefault("access_pin", "")
    cfg.setdefault("plex", {})
    s.setdefault("downloads_dir", s["remote_root"])
    s.setdefault("watch_dir", "")
    cfg.setdefault("rutorrent", {})
    cfg.setdefault("prowlarr", {})
    cfg.setdefault("update_source", DEFAULT_UPDATE_SOURCE)
    s.setdefault("home", "/home/user")
    s.setdefault("seedbox_base", "")
    if not cfg.get("libraries"):
        sys.exit("config.json needs at least one entry under \"libraries\".")
    if not s["seedbox_base"]:  # the folder that holds the per-library download folders, if they're set
        dirs = [l.get("seedbox_dir") for l in cfg["libraries"].values() if l.get("seedbox_dir")]
        if dirs:
            s["seedbox_base"] = posixpath.dirname(dirs[0].rstrip("/")) or "/"
    for name, lib in cfg["libraries"].items():
        if "path" in lib and "paths" not in lib:
            lib["paths"] = [lib["path"]]
        if not lib.get("paths"):
            sys.exit(f"Library {name!r} in config.json has no folders listed under \"paths\".")
        for p in lib["paths"]:
            if not os.path.isdir(p):
                print(f"WARNING: {name} folder not found right now (drive missing?): {p}")
    return cfg


def get_password(cfg, reset=False, account=None, label="Seedbox"):
    """Password is kept in Windows Credential Manager (via keyring), never in config."""
    if account is None:
        account = f"{cfg['seedbox']['username']}@{cfg['seedbox']['host']}"
    try:
        import keyring
    except ImportError:
        keyring = None
    if keyring and not reset:
        pw = keyring.get_password(KEYRING_SERVICE, account)
        if pw:
            return pw
    if is_hidden():
        print(f"No saved {label} password; run start.bat once to enter it.")
        sys.exit(1)
    pw = getpass.getpass(f"{label} password for {account} (input hidden): ")
    if keyring:
        keyring.set_password(KEYRING_SERVICE, account, pw)
        print("Saved in Windows Credential Manager. Run with --reset-password to change it.")
    return pw


CFG = None
PASSWORD = None
RUTORRENT_PASSWORD = None

# --------------------------------------------------------------------------
# Seedbox connection (read-only: list folders and download files)
# Supports "ftps" (FTP over explicit TLS, the most common seedbox option)
# and "sftp".
# --------------------------------------------------------------------------


class _ReusingFTP_TLS(ftplib.FTP_TLS):
    """Many seedbox FTP servers require the data connection to reuse the
    control connection's TLS session. Python's ftplib doesn't do that by default."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


class FTPSRemote:
    def __init__(self):
        s = CFG["seedbox"]
        ctx = ssl.create_default_context()
        if s.get("allow_untrusted_certificate"):
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        plain = (s.get("protocol") or "").lower() == "ftp"
        self.ftp = ftplib.FTP(timeout=60) if plain else _ReusingFTP_TLS(context=ctx, timeout=60)
        self.ftp.connect(s["host"], int(s.get("port") or 21))
        self.ftp.login(s["username"], PASSWORD)
        if not plain:
            self.ftp.prot_p()
        self._mlsd = True

    def list(self, path):
        out = []
        if self._mlsd:
            try:
                for name, facts in self.ftp.mlsd(path, facts=["type", "size", "modify"]):
                    t = facts.get("type", "")
                    if t in ("cdir", "pdir") or name in (".", ".."):
                        continue
                    mtime = None
                    if facts.get("modify"):
                        try:
                            mtime = calendar.timegm(time.strptime(facts["modify"][:14], "%Y%m%d%H%M%S"))
                        except ValueError:
                            pass
                    out.append(dict(name=name, path=posixpath.join(path, name), dir=(t == "dir"),
                                    size=int(facts.get("size") or 0), mtime=mtime))
                return out
            except ftplib.error_perm as ex:
                if not str(ex).startswith("500"):
                    raise
                self._mlsd = False
        # Fallback: parse a Unix-style LIST
        lines = []
        self.ftp.retrlines("LIST -a " + path, lines.append)
        for line in lines:
            parts = line.split(None, 8)
            if len(parts) < 9 or parts[8] in (".", ".."):
                continue
            out.append(dict(name=parts[8], path=posixpath.join(path, parts[8]), dir=line.startswith("d"),
                            size=int(parts[4]) if parts[4].isdigit() else 0, mtime=None))
        return out

    def download(self, remote, local, callback):
        done = [0]
        with open(local, "wb") as f:
            def write(chunk):
                f.write(chunk)
                done[0] += len(chunk)
                callback(done[0])
            self.ftp.retrbinary("RETR " + remote, write, blocksize=1024 * 1024)

    def upload(self, data, remote):
        self.ftp.storbinary("STOR " + remote, io.BytesIO(data))

    def close(self):
        try:
            self.ftp.quit()
        except Exception:
            try:
                self.ftp.close()
            except Exception:
                pass


class SFTPRemote:
    def __init__(self):
        import paramiko
        s = CFG["seedbox"]
        self.t = paramiko.Transport((s["host"], int(s.get("port") or 22)))
        self.t.set_keepalive(30)
        self.t.connect(username=s["username"], password=PASSWORD)
        self.sftp = paramiko.SFTPClient.from_transport(self.t)

    def list(self, path):
        return [dict(name=e.filename, path=posixpath.join(path, e.filename), dir=stat.S_ISDIR(e.st_mode),
                     size=e.st_size or 0, mtime=e.st_mtime)
                for e in self.sftp.listdir_attr(path) if e.filename not in (".", "..")]

    def download(self, remote, local, callback):
        self.sftp.get(remote, local, callback=lambda d, _t: callback(d))

    def upload(self, data, remote):
        self.sftp.putfo(io.BytesIO(data), remote)

    def close(self):
        self.t.close()


def connect():
    proto = CFG["seedbox"].get("protocol", "ftps").lower()
    return SFTPRemote() if proto == "sftp" else FTPSRemote()


def safe_remote(path):
    """Resolve a remote path and make sure it stays inside remote_root."""
    root = CFG["seedbox"]["remote_root"]
    path = path or root
    if not path.startswith("/"):
        path = posixpath.join(root, path)
    p = posixpath.normpath(path)
    if p != root and not p.startswith(root.rstrip("/") + "/"):
        abort(400, "Path is outside the seedbox folder set in config.json")
    return p


def safe_local_name(name):
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if c in bad or ord(c) < 32 else c for c in name).strip().rstrip(".")
    if cleaned in ("", ".", ".."):
        abort(400, f"Unsafe name: {name!r}")
    return cleaned


def info(remote, path):
    """Look up one item by listing its parent folder."""
    parent, name = posixpath.split(path)
    for e in remote.list(parent):
        if e["name"] == name:
            return e
    raise FileNotFoundError(f"Not found on seedbox: {path}")


def walk_size(remote, entry):
    if not entry["dir"]:
        return entry["size"]
    return sum(walk_size(remote, e) for e in remote.list(entry["path"]))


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


# --------------------------------------------------------------------------
# Web app
# --------------------------------------------------------------------------

app = Flask(__name__)


@app.before_request
def check_pin():
    pin = CFG.get("access_pin")
    if not pin:
        return
    if request.cookies.get("pin") == pin or request.headers.get("X-Pin") == pin:
        return
    if request.path == "/" or request.path.startswith("/api/"):
        if request.path == "/api/login":
            return
        if request.path.startswith("/api/"):
            abort(401)


@app.post("/api/login")
def login():
    pin = (request.get_json(silent=True) or {}).get("pin", "")
    if not CFG.get("access_pin") or pin == CFG["access_pin"]:
        resp = jsonify(ok=True)
        resp.set_cookie("pin", pin, httponly=True, samesite="Strict", max_age=60 * 60 * 24 * 30)
        return resp
    return jsonify(ok=False), 401


@app.get("/api/config")
def api_config():
    return jsonify(
        root=CFG["seedbox"]["remote_root"],
        start=CFG["seedbox"]["downloads_dir"],
        can_add=bool(CFG["seedbox"]["watch_dir"] or (CFG.get("rutorrent") or {}).get("url")),
        libraries=[{"name": n, "folders": [folder_info(p) for p in lib["paths"]]}
                   for n, lib in CFG["libraries"].items()],
        pin_required=bool(CFG.get("access_pin")),
    )


@app.get("/api/list")
def api_list():
    path = safe_remote(request.args.get("path", ""))
    remote = connect()
    try:
        entries = [e for e in remote.list(path) if not e["name"].startswith(".")]
        entries.sort(key=lambda x: x["mtime"] or 0, reverse=True)
        return jsonify(path=path, entries=entries)
    finally:
        remote.close()


def real_path(p):
    """A mapped network drive (e.g. Z:) can look missing to a program started in the
    background until Explorer reconnects it. Fall back to the share's own address
    (\\\\server\\share), which Windows stores under HKCU\\Network\\<letter>."""
    if not p or os.path.isdir(p) or os.name != "nt" or len(p) < 2 or p[1] != ":":
        return p
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Network\\" + p[0].upper()) as k:
            unc = winreg.QueryValueEx(k, "RemotePath")[0]
        alt = unc.rstrip("\\") + p[2:]
        if os.path.isdir(alt) or os.path.isdir(unc):
            return alt
    except OSError:
        pass
    return p


def folder_info(p):
    try:
        u = shutil.disk_usage(real_path(p))
        return {"path": p, "ok": True, "free": u.free, "total": u.total}
    except OSError:
        return {"path": p, "ok": False, "free": 0, "total": 0}


def resolve_dest(library, folder, subfolder):
    """Destination must be one of the library's configured folders, optionally
    plus a subfolder (e.g. a show name) made only of safe names."""
    if library not in CFG["libraries"]:
        abort(400, "Unknown library")
    if folder not in CFG["libraries"][library]["paths"]:
        abort(400, "That folder is not part of this library in config.json")
    if not os.path.isdir(real_path(folder)):
        abort(400, f"Folder not available right now: {folder}")
    parts = [p for p in (subfolder or "").replace("\\", "/").split("/") if p.strip()]
    return os.path.join(folder, *[safe_local_name(p) for p in parts])


@app.get("/api/subfolders")
def api_subfolders():
    library, folder = request.args.get("library"), request.args.get("folder")
    base = real_path(resolve_dest(library, folder, request.args.get("in", "")))
    if not os.path.isdir(base):
        return jsonify(folders=[], exists=False)
    names = sorted((e.name for e in os.scandir(base) if e.is_dir()), key=str.lower)
    eps = {}
    if request.args.get("in") and library_kind(library) in ("tv", "anime"):
        for nm in names:  # which episodes each season folder already holds
            got = {}
            _scan_show_folder(os.path.join(base, nm), lambda s, e: got.setdefault(s, set()).add(e), 1, _season_of_folder(nm))
            allep = sorted(set().union(*got.values())) if got else []
            if allep:
                eps[nm] = {"n": len(allep), "runs": _ep_runs(allep), "eps": allep}
    return jsonify(folders=names, exists=True, eps=eps)


def _norm_title(n):
    import re
    n = re.sub(r"[\(\[]?\b(19|20)\d{2}\b[\)\]]?", " ", n.lower())
    return re.sub(r"[^a-z0-9]+", "", n.replace("&", "and"))


@app.get("/api/find_show")
def api_find_show():
    """Which of this library's drives already has a folder for this show, and its season folders."""
    library, name = request.args.get("library"), request.args.get("name") or ""
    if library not in CFG["libraries"]:
        abort(400, "Unknown library")
    want = _norm_title(name)
    if not want:
        return jsonify(matches=[])
    out = []
    for folder in CFG["libraries"][library]["paths"]:
        base = real_path(folder)
        try:
            entries = [e for e in os.scandir(base) if e.is_dir()]
        except OSError:
            continue
        for e in entries:
            have = _norm_title(e.name)
            if have == want or (len(want) >= 6 and have.startswith(want)):
                try:
                    seasons = sorted((x.name for x in os.scandir(e.path) if x.is_dir()), key=str.lower)
                except OSError:
                    seasons = []
                out.append({"folder": folder, "show": e.name, "seasons": seasons, "exact": have == want})
    out.sort(key=lambda m: not m["exact"])
    return jsonify(matches=out)


# Plex PC search: a small cached index of every library drive's top-level folders,
# so typing a name finds where a show or movie already lives, even split across drives.
PLEX_INDEX = {}            # path -> {"t": time, "names": [...]} ; names None = drive offline
PLEX_INDEX_LOCK = threading.Lock()
PLEX_INDEX_TTL = 300
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts", ".webm", ".mpg", ".mpeg",
             ".mp3", ".m4a", ".m4b", ".flac", ".aac", ".ogg", ".opus", ".epub", ".pdf"}


def _scan_top(path):
    """Top-level entries of one library folder: [(name, is_dir)]."""
    base = real_path(path)
    out = []
    with os.scandir(base) as it:
        for e in it:
            if e.name.startswith((".", "$")) or e.name.lower() in ("system volume information", "recycler"):
                continue
            try:
                out.append((e.name, e.is_dir()))
            except OSError:
                pass
    return out


def plex_index(refresh=False):
    """{folder path: [(name, is_dir)] or None if offline}. Scans drives in parallel and gives up
    on a drive after a few seconds, so a sleeping or disconnected drive never stalls the search."""
    from concurrent.futures import ThreadPoolExecutor, wait
    paths = []
    for lib in CFG["libraries"].values():
        for p in lib["paths"]:
            if p not in paths:
                paths.append(p)
    now = time.time()
    with PLEX_INDEX_LOCK:
        todo = [p for p in paths if refresh or p not in PLEX_INDEX or now - PLEX_INDEX[p]["t"] > PLEX_INDEX_TTL]
    if todo:
        pool = ThreadPoolExecutor(max_workers=min(8, len(todo)))
        futs = {pool.submit(_scan_top, p): p for p in todo}
        wait(futs, timeout=6)
        with PLEX_INDEX_LOCK:
            for f, p in futs.items():
                names = None
                if f.done() and not f.exception():
                    names = f.result()
                # offline drives are retried sooner than the normal cache time
                PLEX_INDEX[p] = {"t": now if names is not None else now - PLEX_INDEX_TTL + 30, "names": names}
        pool.shutdown(wait=False)
    with PLEX_INDEX_LOCK:
        return {p: (PLEX_INDEX.get(p) or {}).get("names") for p in paths}


def _words(s):
    import re
    return re.findall(r"[a-z0-9]+", s.lower().replace("&", " and ").replace("'", ""))


def _media_count(path):
    n = 0
    try:
        for root, dirs, files in os.walk(path):
            n += sum(1 for f in files if os.path.splitext(f)[1].lower() in VIDEO_EXT)
            if n > 2000:
                break
    except OSError:
        pass
    return n


@app.get("/api/plex_search")
def api_plex_search():
    """Find folders (shows, movies, artists...) on every Plex library drive whose name matches."""
    q = (request.args.get("q") or "").strip()
    index = plex_index(refresh=request.args.get("refresh") == "1")
    offline = [p for p, names in index.items() if names is None]
    qw = _words(q)
    if not qw:
        return jsonify(groups=[], offline=offline)
    qs = "".join(qw)
    hits = []
    for libname, lib in CFG["libraries"].items():
        tv = any(k in libname.lower() for k in ("tv", "show", "anime", "series"))
        for folder in lib["paths"]:
            for name, is_dir in index.get(folder) or []:
                nw = _words(name)
                ns = "".join(nw)
                if not (qs in ns or all(any(w.startswith(x) for w in nw) for x in qw)):
                    continue
                score = 0 if _norm_title(name) == _norm_title(q) else 1 if ns.startswith(qs) else 2
                hits.append({"library": libname, "folder": folder, "name": name, "dir": is_dir,
                             "tv": tv, "score": score})
    hits.sort(key=lambda h: (h["score"], _norm_title(h["name"]), h["name"].lower()))
    # group the same title together, so a show split over several drives reads as one entry
    groups, order = {}, []
    for h in hits:
        key = (h["library"], _norm_title(h["name"]) or h["name"].lower())
        if key not in groups:
            if len(order) >= 25:
                continue
            groups[key] = {"title": h["name"], "library": h["library"], "tv": h["tv"], "places": []}
            order.append(key)
        groups[key]["places"].append(h)
    out = []
    for key in order:
        g = groups[key]
        detail = len(out) < 12  # look inside only the best matches, to stay quick on network drives
        places = []
        for h in g["places"]:
            p = {"folder": h["folder"], "name": h["name"], "dir": h["dir"], "subs": []}
            if h["dir"] and detail:
                full = os.path.join(real_path(h["folder"]), h["name"])
                try:
                    subs = sorted((e.name for e in os.scandir(full) if e.is_dir()), key=str.lower)
                except OSError:
                    subs = []
                if g["tv"]:
                    p["subs"] = [{"name": s, "files": _media_count(os.path.join(full, s))} for s in subs]
                    loose = 0
                    try:
                        loose = sum(1 for e in os.scandir(full) if e.is_file()
                                    and os.path.splitext(e.name)[1].lower() in VIDEO_EXT)
                    except OSError:
                        pass
                    p["files"] = loose + sum(s["files"] for s in p["subs"])
                else:
                    p["subs"] = [{"name": s} for s in subs]
                    p["files"] = _media_count(full)
            places.append(p)
        out.append({"title": g["title"], "library": g["library"], "tv": g["tv"], "places": places})
    return jsonify(groups=out, offline=offline)


@app.get("/api/check")
def api_check():
    """Before copying: which picked items already exist in the chosen destination?"""
    library = request.args.get("library")
    dest = resolve_dest(library, request.args.get("folder"), request.args.get("subfolder"))
    out = []
    for p in request.args.getlist("path"):
        p = safe_remote(p)
        target = os.path.join(dest, safe_local_name(posixpath.basename(p)))
        out.append({"path": p, "exists": os.path.exists(target), "target": target})
    return jsonify(items=out, dest=dest, free=folder_info(request.args.get("folder"))["free"])


@app.post("/api/copy")
def api_copy():
    body = request.get_json(force=True)
    library = body.get("library")
    dest = resolve_dest(library, body.get("folder"), body.get("subfolder"))
    items = [safe_remote(p) for p in body.get("paths", [])]
    if not items:
        abort(400, "Nothing picked")
    torrents, _ = rutorrent_list()
    unfinished = {t["name"] for t in (torrents or []) if not t["complete"]}
    busy = [p for p in items if posixpath.basename(p) in unfinished]
    if busy:
        abort(400, "Still downloading on the seedbox: " + ", ".join(posixpath.basename(p) for p in busy))
    job = new_job(items, library, dest)
    job["manual"] = True
    save_resume()
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return jsonify(job_id=job["id"])


@app.get("/api/jobs")
def api_jobs():
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["started"], reverse=True)[:20]
        return jsonify(jobs=jobs)


@app.post("/api/jobs/<job_id>/plex_scan")
def api_job_plex_scan(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "done":
        abort(404, "That copy isn't finished (or is gone after a restart).")
    job["plex_scan"] = {"ok": None, "msg": "Asking Plex to scan the new files..."}
    threading.Thread(target=plex_refresh, args=(job, job["library"]), daemon=True).start()
    return jsonify(ok=True)


# --------------------------------------------------------------------------
# Adding torrents and watching their progress
# --------------------------------------------------------------------------

MAX_TORRENT_BYTES = 10 * 1024 * 1024


@app.post("/api/add_torrent")
def api_add_torrent():
    """Send dropped .torrent files to the seedbox (into the chosen library's seedbox
    folder via ruTorrent if set, otherwise the watch folder). Never overwrites."""
    files = request.files.getlist("torrents")
    if not files:
        abort(400, "No files received")
    library = request.form.get("library")
    results = []
    for f in files:
        name = safe_local_name(os.path.basename(f.filename or ""))
        data = f.read(MAX_TORRENT_BYTES + 1)
        if not name.lower().endswith(".torrent"):
            results.append({"name": name, "ok": False, "msg": "Not a .torrent file"})
        elif not looks_like_torrent(data):
            results.append({"name": name, "ok": False, "msg": "Doesn't look like a valid .torrent"})
        else:
            try:
                ok, msg = send_torrent(name, data, library)
            except Exception as ex:
                ok, msg = False, f"{client_name()} didn't take it: {ex}"
            results.append({"name": name, "ok": ok, "msg": msg})
            if ok:
                print(f"Added torrent to seedbox: {name} ({msg})")
    return jsonify(results=results)


_TORRENT_CACHE = {"at": 0, "data": None}


CLIENT_NAMES = {"rutorrent": "ruTorrent", "qbittorrent": "qBittorrent", "deluge": "Deluge", "transmission": "Transmission"}


def client_type():
    return ((CFG.get("rutorrent") or {}).get("type") or "rutorrent").lower()


def client_name():
    return CLIENT_NAMES.get(client_type(), "torrent app")


def _client_login():
    rt = CFG.get("rutorrent") or {}
    return rt.get("username") or CFG["seedbox"]["username"], RUTORRENT_PASSWORD or PASSWORD


_CLIENT_SESSION = {"opener": None, "key": None, "tsid": ""}


def _client_opener():
    import http.cookiejar
    key = ((CFG.get("rutorrent") or {}).get("url"), client_type(), RUTORRENT_PASSWORD or PASSWORD)
    if _CLIENT_SESSION["key"] != key:
        _CLIENT_SESSION.update(key=key, tsid="", logged=False,
                               opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())))
    return _CLIENT_SESSION["opener"]


def _client_http(path, data=None, headers=None, timeout=20):
    base = (CFG.get("rutorrent") or {})["url"].rstrip("/")
    req = urllib.request.Request(base + path, data=data, method="POST" if data is not None else "GET",
                                 headers=dict(headers or {}))
    with _client_opener().open(req, timeout=timeout) as r:
        return r.read(), r.headers


def _qbit_login(force=False):
    if _CLIENT_SESSION.get("logged") and not force:
        return
    user, pw = _client_login()
    body, _ = _client_http("/api/v2/auth/login", urllib.parse.urlencode({"username": user, "password": pw}).encode(),
                           {"Content-Type": "application/x-www-form-urlencoded", "Referer": CFG["rutorrent"]["url"]})
    if not body.strip().lower().startswith(b"ok"):
        raise PermissionError("qBittorrent didn't accept the username/password")
    _CLIENT_SESSION["logged"] = True


def _qbit(path, data=None, headers=None):
    _qbit_login()
    try:
        return _client_http(path, data, headers)[0]
    except urllib.error.HTTPError as ex:
        if ex.code != 403:
            raise
        _qbit_login(force=True)
        return _client_http(path, data, headers)[0]


def _deluge(method, *params):
    def call(m, *p):
        body, _ = _client_http("/json", json.dumps({"method": m, "params": list(p), "id": 1}).encode(),
                               {"Content-Type": "application/json"})
        d = json.loads(body.decode("utf-8", "replace"))
        if d.get("error"):
            raise RuntimeError(f"Deluge: {d['error'].get('message')}")
        return d.get("result")
    if not _CLIENT_SESSION.get("logged"):
        if not call("auth.login", _client_login()[1]):
            raise PermissionError("Deluge didn't accept the password")
        if not call("web.connected"):
            hosts = call("web.get_hosts") or []
            if hosts:
                call("web.connect", hosts[0][0])
        _CLIENT_SESSION["logged"] = True
    try:
        return call(method, *params)
    except RuntimeError as ex:
        if "not authenticated" not in str(ex).lower():
            raise
        _CLIENT_SESSION["logged"] = False
        return _deluge(method, *params)


def _transmission(method, args):
    user, pw = _client_login()
    hdr = {"Content-Type": "application/json", "Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}
    path = urllib.parse.urlparse(CFG["rutorrent"]["url"]).path.rstrip("/")
    rpc = "" if path.endswith("/rpc") else "/transmission/rpc" if not path.endswith("/transmission") else "/rpc"
    payload = json.dumps({"method": method, "arguments": args}).encode()
    for _ in range(2):
        try:
            body, _h = _client_http(rpc, payload, dict(hdr, **{"X-Transmission-Session-Id": _CLIENT_SESSION["tsid"]}))
            d = json.loads(body.decode("utf-8", "replace"))
            if d.get("result") != "success":
                raise RuntimeError(f"Transmission: {d.get('result')}")
            return d.get("arguments") or {}
        except urllib.error.HTTPError as ex:
            if ex.code == 409:
                _CLIENT_SESSION["tsid"] = ex.headers.get("X-Transmission-Session-Id", "")
                continue
            raise
    raise RuntimeError("Transmission didn't accept the session")


def _norm(h, name, size, left, rate, active=True, done_flag=None, path="", added=0):
    left = max(int(left or 0), 0)
    size = int(size or 0)
    return {"hash": h, "name": name, "size": size, "done": size - left,
            "pct": round(100.0 * (size - left) / size, 1) if size else 0,
            "complete": bool(done_flag) if done_flag is not None else (size > 0 and left == 0),
            "left": left, "active": active, "down_rate": int(rate or 0), "path": path or "", "added": int(added or 0)}


def _other_client_list():
    t = client_type()
    if t == "qbittorrent":
        return [_norm(x["hash"], x["name"], x.get("size") or x.get("total_size"), x.get("amount_left"), x.get("dlspeed"),
                      not str(x.get("state", "")).startswith("paused"),
                      x.get("amount_left", 1) == 0 and (x.get("size") or 0) > 0, x.get("content_path") or x.get("save_path"),
                      x.get("added_on"))
                for x in json.loads(_qbit("/api/v2/torrents/info").decode("utf-8", "replace"))]
    if t == "deluge":
        res = _deluge("core.get_torrents_status", {}, ["name", "total_wanted", "total_done", "download_payload_rate",
                                                         "is_finished", "state", "save_path", "time_added"]) or {}
        return [_norm(h, x["name"], x.get("total_wanted"), (x.get("total_wanted") or 0) - (x.get("total_done") or 0),
                      x.get("download_payload_rate"), x.get("state") != "Paused", x.get("is_finished"),
                      (x.get("save_path") or "").rstrip("/") + "/" + x["name"], x.get("time_added"))
                for h, x in res.items()]
    if t == "transmission":
        res = _transmission("torrent-get", {"fields": ["hashString", "name", "sizeWhenDone", "leftUntilDone",
                                                       "rateDownload", "status", "percentDone", "downloadDir", "addedDate"]})
        return [_norm(x["hashString"], x["name"], x.get("sizeWhenDone"), x.get("leftUntilDone"), x.get("rateDownload"),
                      x.get("status") != 0, x.get("percentDone") == 1 and (x.get("sizeWhenDone") or 0) > 0,
                      (x.get("downloadDir") or "").rstrip("/") + "/" + x["name"], x.get("addedDate"))
                for x in res.get("torrents", [])]
    raise RuntimeError(f"Unknown torrent app type {t!r}")


def rutorrent_list():
    """Ask the seedbox's torrent app for its torrent list. Returns (torrents, error)."""
    rt = CFG.get("rutorrent") or {}
    if not rt.get("url"):
        return None, "No torrent app set up"
    if time.time() - _TORRENT_CACHE["at"] < 3 and _TORRENT_CACHE["data"] is not None:
        return _TORRENT_CACHE["data"], None
    if client_type() != "rutorrent":
        try:
            out = _other_client_list()
        except PermissionError as ex:
            return None, f"{ex} (login not accepted)"
        except urllib.error.HTTPError as ex:
            return None, f"{client_name()} said {ex.code} {ex.reason}" + (" (login not accepted)" if ex.code in (401, 403) else "")
        except Exception as ex:
            return None, f"Could not reach {client_name()}: {ex}"
        out.sort(key=lambda t: (t["complete"], t["name"].lower()))
        _TORRENT_CACHE.update(at=time.time(), data=out)
        return out, None
    user = rt.get("username") or CFG["seedbox"]["username"]
    pw = RUTORRENT_PASSWORD or PASSWORD
    url = rt["url"].rstrip("/") + "/plugins/httprpc/action.php"
    req = urllib.request.Request(url, data=b"mode=list", method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode(),
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as ex:
        return None, f"ruTorrent said {ex.code} {ex.reason}" + (" (login not accepted)" if ex.code in (401, 403) else "")
    except Exception as ex:
        return None, f"Could not reach ruTorrent: {ex}"
    out = []
    items = (raw.get("t") or {}) if isinstance(raw, dict) else {}
    for h, f in items.items():
        try:
            size, done = int(f[5]), int(f[8])
            left = int(f[19]) if len(f) > 19 and str(f[19]).isdigit() else max(size - done, 0)
            chunks_done = int(f[6]) if str(f[6]).isdigit() else -1
            chunks_all = int(f[7]) if str(f[7]).isdigit() else -2
            out.append({
                "hash": h, "name": f[4], "size": size, "done": size - left,
                "pct": round(100.0 * (size - left) / size, 1) if size else 0,
                "complete": size > 0 and (left == 0 or (chunks_all > 0 and chunks_done == chunks_all)),
                "left": left,
                "active": f[3] == "1",
                "down_rate": int(f[12]) if str(f[12]).isdigit() else 0,
                "path": f[25] if len(f) > 25 and isinstance(f[25], str) else "",
                "added": next((int(f[i]) for i in (35, 26, 21) if len(f) > i and str(f[i]).isdigit() and int(f[i]) > 0), 0),
            })
        except (IndexError, ValueError, TypeError):
            continue
    out.sort(key=lambda t: (t["complete"], t["name"].lower()))
    _TORRENT_CACHE.update(at=time.time(), data=out)
    return out, None


@app.get("/api/torrents")
def api_torrents():
    torrents, err = rutorrent_list()
    waiting = []
    watch = CFG["seedbox"]["watch_dir"]
    if watch:
        try:
            remote = connect()
            try:
                waiting = [e["name"] for e in remote.list(safe_remote(watch))
                           if e["name"].lower().endswith(".torrent")]
            finally:
                remote.close()
        except Exception:
            pass
    own = _own_dirs()
    mine_names = {(a.get("name") or "").lower() for a in load_auto()}
    out = []
    for t in torrents or []:
        t = dict(t)
        p = "/" + (t.get("path") or "").replace("\\", "/").strip("/") + "/"
        t["mine"] = (not own or any(d in p for d in own) or t["name"].lower() in mine_names)
        out.append(t)
    try:
        _label_others(out)
    except Exception as ex:
        print(f"[seedbox feed] couldn't label other downloads: {ex}")
    return jsonify(available=torrents is not None, error=err, torrents=out, waiting=waiting, own_known=bool(own))


def _label_others(tors):
    """On a shared seedbox, say whose folder each other download is in ("GR" for GRdownloads) and where
    to find it over FTP, so it can be opened in the Seedbox panel."""
    sb = CFG["seedbox"]
    base = "/" + (sb.get("seedbox_base") or "").replace("\\", "/").strip("/")
    me = base.rstrip("/").rsplit("/", 1)[-1] if base != "/" else ""
    parent = posixpath.dirname(base.rstrip("/")) or "/"
    # Find the folder that holds everyone's folders, as the torrent app names it (e.g. "files").
    holder = None
    if me:
        for t in tors:
            segs = [x for x in (t.get("path") or "").replace("\\", "/").split("/") if x]
            if me in segs and segs.index(me) > 0:
                holder = segs[segs.index(me) - 1]
                break
    for t in tors:
        segs = [x for x in (t.get("path") or "").replace("\\", "/").split("/") if x]
        who, ftp, item = "", "", ""
        if holder and holder in segs and segs.index(holder) + 1 < len(segs):
            i = segs.index(holder) + 1
            who = segs[i]
            ftp = posixpath.join(parent, *segs[i:-1]) if len(segs) > i + 1 else posixpath.join(parent, who)
            item = posixpath.join(parent, *segs[i:]) if len(segs) > i + 1 else ""
        elif len(segs) >= 2:
            who = segs[-2]
        if not t.get("mine"):
            t["who"] = _re.sub(r"(?i)[-_ ]?downloads?$", "", who) or who
        t["ftp_dir"] = ftp
        t["ftp_path"] = item


def _own_dirs():
    """Folders on the seedbox that are yours: your library download folders (and their parent if it's
    specific to you). Used to tell your downloads apart from other people's on a shared seedbox."""
    sb = CFG["seedbox"]
    shared = {"/" + (sb.get(k) or "").strip("/") for k in ("downloads_dir", "remote_root")} | {"/"}
    # The seedbox shows paths differently over FTP and in the torrent app (/files/X vs /home/you/files/X),
    # so compare the end of the path: the last two folders of a library folder, the last one of the base.
    dirs = [(l.get("seedbox_dir"), 2) for l in CFG["libraries"].values() if l.get("seedbox_dir")]
    dirs.append(((sb.get("seedbox_base") or "").strip(), 1))
    out = []
    for d, keep in dirs:
        d = "/" + (d or "").replace("\\", "/").strip("/")
        if d in shared:
            continue
        segs = [x for x in d.split("/") if x]
        out.append("/" + "/".join(segs[-keep:]) + "/")
    return list(dict.fromkeys(out))


# --------------------------------------------------------------------------
# Indexer search through Prowlarr (on this PC or another one on your network),
# and "Get": send to seedbox + auto-copy to Plex when finished.
# --------------------------------------------------------------------------

AUTO_PATH = os.path.join(APP_DIR, "autocopy.json")
AUTO_LOCK = threading.Lock()
AUTO_INTERVAL = 30


def bdecode(data, i=0):
    """Minimal bencode decoder (enough to read a .torrent's name)."""
    c = data[i:i + 1]
    if c == b"i":
        e = data.index(b"e", i)
        return int(data[i + 1:e]), e + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = bdecode(data, i)
            v, i = bdecode(data, i)
            out[k] = v
        return out, i + 1
    colon = data.index(b":", i)
    n = int(data[i:colon])
    return data[colon + 1:colon + 1 + n], colon + 1 + n


def torrent_name(data):
    try:
        meta, _ = bdecode(data)
        info = meta[b"info"]
        return (info.get(b"name.utf-8") or info[b"name"]).decode("utf-8", "replace")
    except Exception:
        return None


def looks_like_torrent(data):
    return data.startswith(b"d") and b"4:info" in data and len(data) <= MAX_TORRENT_BYTES


def rutorrent_auth_header():
    rt = CFG.get("rutorrent") or {}
    user = rt.get("username") or CFG["seedbox"]["username"]
    pw = RUTORRENT_PASSWORD or PASSWORD
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()


LIB_KEYWORDS = {"movie": ["movie", "film"], "tv": ["tv", "show", "series"], "anime": ["anime"],
                "audio": ["audiobook", "audio", "book"], "music": ["music"]}


def library_kind(name):
    n = name.lower()
    for kind in ("anime", "audio", "music", "tv", "movie"):
        if any(k in n for k in LIB_KEYWORDS[kind]):
            return kind
    return None


def auto_map_seedbox_dirs():
    """For libraries with no seedbox folder yet, pick the matching existing folder
    (e.g. /files/Downloads/Movies), up to two levels under seedbox_base or the
    downloads folder. Never creates folders."""
    base = (CFG["seedbox"].get("seedbox_base") or CFG["seedbox"].get("downloads_dir") or "").strip()
    todo = [n for n, l in CFG["libraries"].items() if not l.get("seedbox_dir")]
    if not base or not todo:
        return {}

    def plain_dir(e):
        return e["dir"] and len(e["name"]) <= 24 and "." not in e["name"] and not any(c.isdigit() for c in e["name"])

    remote = connect()
    try:
        subs = [e for e in remote.list(safe_remote(base)) if e["dir"]]
        for e in [e for e in subs if plain_dir(e)][:20]:
            try:
                subs += [c for c in remote.list(e["path"]) if c["dir"]]
            except Exception:
                pass
    finally:
        remote.close()
    found = {}
    for n in todo:
        kind = library_kind(n)
        if not kind:
            continue
        exact = [e for e in subs if e["name"].lower() == n.lower()]
        # only plain folder names like "Movies" or "TV-Shows", never a download such as Some.Movie.2024.1080p
        plain = [e for e in subs if plain_dir(e)]
        match = exact or [e for e in plain if library_kind(e["name"]) == kind]
        if len(match) >= 1:
            found[n] = match[0]["path"]
    if found:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for n, p in found.items():
            raw["libraries"][n]["seedbox_dir"] = p
            CFG["libraries"][n]["seedbox_dir"] = p
        with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2)
        os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    return found


@app.get("/api/seedbox_target")
def api_seedbox_target():
    """Where Get will save on the seedbox for a library, in the same order send_torrent uses."""
    lib = CFG["libraries"].get(request.args.get("library", "")) or {}
    sdir = (lib.get("seedbox_dir") or "").strip()
    has_app = bool((CFG.get("rutorrent") or {}).get("url"))
    watch = (CFG["seedbox"].get("watch_dir") or "").strip()
    if sdir and has_app and CFG["seedbox"].get("home"):
        return jsonify(where=sdir, kind="folder")
    if has_app and not watch:
        d = _client_default_dir()
        home = (CFG["seedbox"].get("home") or "").rstrip("/")
        if d and home and d.startswith(home + "/"):
            d = d[len(home):]
        return jsonify(where=d, kind="default")
    return jsonify(where=watch, kind="watch")


@app.get("/api/seedbox_folders")
def api_seedbox_folders():
    base = CFG["seedbox"].get("seedbox_base") or CFG["seedbox"]["downloads_dir"]
    remote = connect()
    try:
        subs = sorted(e["path"] for e in remote.list(safe_remote(base)) if e["dir"])
    finally:
        remote.close()
    return jsonify(base=base, folders=subs)


def add_via_rutorrent(filename, data, ftp_dir, label):
    """Add a torrent through the seedbox's torrent app so it saves into a chosen folder.
    ftp_dir is the folder as seen over FTP (e.g. /files/Downloads/Movies)."""
    rt = CFG.get("rutorrent") or {}
    home = (CFG["seedbox"].get("home") or "").rstrip("/")
    abs_dir = home + "/" + ftp_dir.strip("/")
    t = client_type()
    _TORRENT_CACHE.update(at=0)
    if t == "qbittorrent":
        boundary = "----seedboxpicker" + uuid.uuid4().hex
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                 for k, v in ((("savepath", abs_dir),) if ftp_dir else ())]
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="{filename}"\r\n'
                     f'Content-Type: application/x-bittorrent\r\n\r\n'.encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        body = _qbit("/api/v2/torrents/add", b"".join(parts), {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        if b"fail" in body.lower():
            raise RuntimeError("qBittorrent refused the torrent (already added?)")
        return abs_dir
    if t == "deluge":
        _deluge("core.add_torrent_file", filename, base64.b64encode(data).decode(),
                {"download_location": abs_dir} if ftp_dir else {})
        return abs_dir
    if t == "transmission":
        args = {"metainfo": base64.b64encode(data).decode()}
        if ftp_dir:
            args["download-dir"] = abs_dir
        _transmission("torrent-add", args)
        return abs_dir
    boundary = "----seedboxpicker" + uuid.uuid4().hex
    parts = []
    fields = (("dir_edit", abs_dir), ("label", label or "")) if ftp_dir else (("label", label or ""),)
    for k, v in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="torrent_file"; filename="{filename}"\r\n'
                 f'Content-Type: application/x-bittorrent\r\n\r\n'.encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(rt["url"].rstrip("/") + "/php/addtorrent.php?json=1", data=b"".join(parts), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                          "Authorization": rutorrent_auth_header()})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode("utf-8", "replace").lower()
    if "fail" in body or "error" in body:
        raise RuntimeError("ruTorrent refused the torrent")
    return abs_dir


def send_torrent(filename, data, library=None):
    """Send a .torrent to the seedbox. If the library has a seedbox download folder
    and ruTorrent is set up, add it there via ruTorrent; otherwise use the watch folder."""
    lib = CFG["libraries"].get(library or "") or {}
    sdir = (lib.get("seedbox_dir") or "").strip()
    if sdir and (CFG.get("rutorrent") or {}).get("url") and CFG["seedbox"].get("home"):
        where = add_via_rutorrent(filename, data, safe_remote(sdir), library)
        return True, f"Sent to seedbox → {sdir}"
    if not CFG["seedbox"].get("watch_dir") and (CFG.get("rutorrent") or {}).get("url"):
        add_via_rutorrent(filename, data, "", library)  # ruTorrent's own default folder
        return True, "Sent to seedbox"
    return send_torrent_to_seedbox(filename, data)


def send_torrent_to_seedbox(filename, data):
    """Upload one .torrent into the watch folder. Never replaces an existing file."""
    if not CFG["seedbox"].get("watch_dir"):
        return False, "No watch folder or seedbox download folder set (see ⚙ Settings)"
    watch = safe_remote(CFG["seedbox"]["watch_dir"])
    remote = connect()
    try:
        existing = {e["name"] for e in remote.list(watch)}
        if filename in existing:
            return False, "Already waiting in the watch folder (not replaced)"
        remote.upload(data, posixpath.join(watch, filename))
        return True, "Sent to seedbox"
    finally:
        remote.close()


def prowlarr_cfg():
    p = CFG.get("prowlarr") or {}
    if not (p.get("url") and p.get("api_key")):
        abort(400, "Search isn't set up yet: add your Prowlarr url and api_key to config.json (see README).")
    return p["url"].rstrip("/"), p["api_key"]


def prowlarr_get(url, key, timeout=60):
    req = urllib.request.Request(url, headers={"X-Api-Key": key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers


@app.get("/api/search_enabled")
def api_search_enabled():
    p = CFG.get("prowlarr") or {}
    return jsonify(enabled=bool(p.get("url") and p.get("api_key")))


_SEARCH_CACHE = {}
_INDEXERS = {"at": 0, "list": None}


@app.get("/api/indexers")
def api_indexers():
    """The trackers set up in Prowlarr, so the page can ask each one at the same time."""
    base, key = prowlarr_cfg()
    if _INDEXERS["list"] is None or time.time() - _INDEXERS["at"] > 600:
        try:
            raw, _ = prowlarr_get(f"{base}/api/v1/indexer", key, timeout=20)
            _INDEXERS["list"] = [{"id": i["id"], "name": i.get("name", "")} for i in json.loads(raw)
                                 if i.get("enable") and i.get("protocol") in (None, "torrent")]
            _INDEXERS["at"] = time.time()
        except Exception as ex:
            return jsonify(indexers=[], error=str(ex))
    return jsonify(indexers=_INDEXERS["list"])


@app.get("/api/search")
def api_search():
    base, key = prowlarr_cfg()
    q = (request.args.get("q") or "").strip()
    if not q:
        abort(400, "Type something to search for")
    cat = request.args.get("cat", "")
    ix = request.args.get("indexer", "")
    ck = (q.lower(), cat, ix)
    hit = _SEARCH_CACHE.get(ck)
    if hit and time.time() - hit[0] < 300:
        return jsonify(results=hit[1], cached=True, secs=0)
    params = [("query", q), ("type", "search"), ("limit", "100")]
    for c in {"movies": ["2000"], "tv": ["5000"], "audio": ["3000", "7000"]}.get(cat, []):
        params.append(("categories", c))
    if ix.isdigit():
        params.append(("indexerIds", ix))
    url = f"{base}/api/v1/search?{urllib.parse.urlencode(params)}"
    t0 = time.time()
    try:
        raw, _ = prowlarr_get(url, key, timeout=90)
    except urllib.error.HTTPError as ex:
        abort(502, f"Prowlarr said {ex.code} {ex.reason}" + (" (check api_key)" if ex.code == 401 else ""))
    except Exception as ex:
        abort(502, f"Could not reach Prowlarr at {base} ({ex}). Is it running on your main PC?")
    secs = round(time.time() - t0, 1)
    out = _prowlarr_results(raw)
    print(f"[search] {q!r} indexer={ix or 'all'}: {len(out)} results in {secs}s")
    out.sort(key=lambda x: x["seeders"], reverse=True)
    if len(_SEARCH_CACHE) > 200:
        _SEARCH_CACHE.clear()
    _SEARCH_CACHE[ck] = (time.time(), out)
    return jsonify(results=out, secs=secs)


ICON_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#1d1640"/><stop offset=".55" stop-color="#0d1019"/><stop offset="1" stop-color="#3a2a08"/></linearGradient><linearGradient id="cl" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#4cc9f0"/><stop offset="1" stop-color="#7c5cff"/></linearGradient><linearGradient id="tv" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#ffcd57"/><stop offset="1" stop-color="#e5a00d"/></linearGradient><linearGradient id="ar" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#4cc9f0"/><stop offset="1" stop-color="#ffcd57"/></linearGradient><filter id="gl" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="14" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs><rect width="512" height="512" rx="112" fill="url(#bg)"/><g filter="url(#gl)"><path d="M150 232a62 62 0 0 1 8-123 86 86 0 0 1 164-14 66 66 0 0 1 40 137z" fill="url(#cl)"/><rect x="112" y="300" width="288" height="150" rx="26" fill="url(#tv)"/></g><rect x="132" y="318" width="248" height="112" rx="14" fill="#0d1019"/><path d="M226 352v50l46-25z" fill="#ffcd57"/><path d="M256 176v104" stroke="url(#ar)" stroke-width="34" stroke-linecap="round"/><path d="M214 248l42 44 42-44" stroke="#ffcd57" stroke-width="34" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>'
ICON_PNG = base64.b64decode(
    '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')


CATS_SVG = r"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 150" width="300" height="150"><ellipse cx="150" cy="142" rx="128" ry="6" fill="#000" opacity=".25"/><path d="M86.6,136.5 C112.3,138.3 117.8,114.4 105.0,101.5" stroke="#fbf6ee" stroke-width="8.3" fill="none" stroke-linecap="round"/><path d="M107.7,118.1 C114.2,111.6 112.3,105.2 105.0,101.5" stroke="#2b2b33" stroke-width="8.3" fill="none" stroke-linecap="round"/><defs><clipPath id="clip1"><ellipse cx="70.0" cy="118.1" rx="23.0" ry="25.8"/><circle cx="70.0" cy="85.0" r="22.1"/></clipPath></defs><ellipse cx="70.0" cy="118.1" rx="23.0" ry="25.8" fill="#fbf6ee"/><path d="M62.6,68.4 L50.7,55.5 L48.8,77.6 Z" fill="#e8913a" stroke-linejoin="round" stroke="#e8913a" stroke-width="2.8"/><path d="M59.9,68.4 L52.5,60.1 L51.6,73.9 Z" fill="#f6a8b8"/><path d="M77.4,68.4 L89.3,55.5 L91.2,77.6 Z" fill="#2b2b33" stroke-linejoin="round" stroke="#2b2b33" stroke-width="2.8"/><path d="M80.1,68.4 L87.5,60.1 L88.4,73.9 Z" fill="#f6a8b8"/><circle cx="70.0" cy="85.0" r="22.1" fill="#fbf6ee"/><g clip-path="url(#clip1)"><ellipse cx="55.3" cy="73.9" rx="14.7" ry="12.0" fill="#e8913a"/><ellipse cx="85.6" cy="75.8" rx="12.0" ry="11.0" fill="#2b2b33"/><ellipse cx="86.6" cy="114.4" rx="11.0" ry="12.9" fill="#e8913a"/><ellipse cx="52.5" cy="125.4" rx="9.2" ry="11.0" fill="#2b2b33"/></g><ellipse cx="70.0" cy="123.6" rx="12.0" ry="16.6" fill="#ffffff" opacity=".95"/><ellipse cx="70.0" cy="93.2" rx="10.1" ry="7.4" fill="#ffffff"/><ellipse cx="61.7" cy="140.2" rx="6.9" ry="4.6" fill="#ffffff" stroke="#c9b9a3" stroke-width="0.7" stroke-opacity=".35"/><ellipse cx="78.3" cy="140.2" rx="6.9" ry="4.6" fill="#ffffff" stroke="#c9b9a3" stroke-width="0.7" stroke-opacity=".35"/><ellipse cx="61.7" cy="83.1" rx="4.2" ry="5.2" fill="#7ac77d"/><ellipse cx="61.7" cy="83.6" rx="2.0" ry="3.7" fill="#1b1b22"/><circle cx="60.2" cy="81.3" r="1.4" fill="#fff"/><ellipse cx="78.3" cy="83.1" rx="4.2" ry="5.2" fill="#7ac77d"/><ellipse cx="78.3" cy="83.6" rx="2.0" ry="3.7" fill="#1b1b22"/><circle cx="76.8" cy="81.3" r="1.4" fill="#fff"/><ellipse cx="55.3" cy="91.4" rx="3.7" ry="2.2" fill="#ff8fa8" opacity=".55"/><ellipse cx="84.7" cy="91.4" rx="3.7" ry="2.2" fill="#ff8fa8" opacity=".55"/><path d="M67.6,90.0 L72.4,90.0 L70.0,92.8 Z" fill="#f08aa0"/><path d="M70.0,92.8 q-1.8,2.8 -4.1,1.4 M70.0,92.8 q1.8,2.8 4.1,1.4" stroke="#5a4a4a" stroke-width="1.0" fill="none" stroke-linecap="round"/><path d="M60.8,92.3 l-12.9,-2.8 M60.8,94.2 l-12.9,1.4" stroke="#fff" stroke-opacity=".75" stroke-width="0.8" stroke-linecap="round"/><path d="M79.2,92.3 l12.9,-2.8 M79.2,94.2 l12.9,1.4" stroke="#fff" stroke-opacity=".75" stroke-width="0.8" stroke-linecap="round"/><path d="M171.2,134.9 C204.3,137.3 211.4,106.6 194.8,90.1" stroke="#9aa3ad" stroke-width="10.6" fill="none" stroke-linecap="round"/><defs><clipPath id="clip2"><ellipse cx="150.0" cy="111.3" rx="29.5" ry="33.0"/><circle cx="150.0" cy="68.8" r="28.3"/></clipPath></defs><ellipse cx="150.0" cy="111.3" rx="29.5" ry="33.0" fill="#9aa3ad"/><path d="M140.6,47.6 L125.2,31.1 L122.9,59.4 Z" fill="#9aa3ad" stroke-linejoin="round" stroke="#9aa3ad" stroke-width="3.5"/><path d="M137.0,47.6 L127.6,37.0 L126.4,54.7 Z" fill="#f6a8b8"/><path d="M159.4,47.6 L174.8,31.1 L177.1,59.4 Z" fill="#9aa3ad" stroke-linejoin="round" stroke="#9aa3ad" stroke-width="3.5"/><path d="M163.0,47.6 L172.4,37.0 L173.6,54.7 Z" fill="#f6a8b8"/><circle cx="150.0" cy="68.8" r="28.3" fill="#9aa3ad"/><g clip-path="url(#clip2)"><path d="M141.7,40.5 L143.4,52.3" stroke="#5d6670" stroke-width="3.8" stroke-linecap="round"/><path d="M150.0,40.5 L150.0,52.3" stroke="#5d6670" stroke-width="3.8" stroke-linecap="round"/><path d="M158.3,40.5 L156.6,52.3" stroke="#5d6670" stroke-width="3.8" stroke-linecap="round"/><path d="M119.3,106.6 q9.4,-3.5 14.2,2.4 M180.7,106.6 q-9.4,-3.5 -14.2,2.4" stroke="#5d6670" stroke-width="3.8" fill="none" stroke-linecap="round"/><path d="M119.3,120.8 q9.4,-3.5 14.2,2.4 M180.7,120.8 q-9.4,-3.5 -14.2,2.4" stroke="#5d6670" stroke-width="3.8" fill="none" stroke-linecap="round"/><path d="M119.3,134.9 q9.4,-3.5 14.2,2.4 M180.7,134.9 q-9.4,-3.5 -14.2,2.4" stroke="#5d6670" stroke-width="3.8" fill="none" stroke-linecap="round"/><path d="M121.7,71.2 l8.3,1.2 M121.7,78.3 l7.1,2.4 M178.3,71.2 l-8.3,1.2 M178.3,78.3 l-7.1,2.4" stroke="#5d6670" stroke-width="3.1" stroke-linecap="round"/></g><ellipse cx="150.0" cy="118.4" rx="15.3" ry="21.2" fill="#d9dde2" opacity=".95"/><ellipse cx="150.0" cy="79.5" rx="13.0" ry="9.4" fill="#d9dde2"/><ellipse cx="139.4" cy="139.6" rx="8.8" ry="5.9" fill="#9aa3ad" stroke="#5d6670" stroke-width="0.9" stroke-opacity=".35"/><ellipse cx="160.6" cy="139.6" rx="8.8" ry="5.9" fill="#9aa3ad" stroke="#5d6670" stroke-width="0.9" stroke-opacity=".35"/><ellipse cx="139.4" cy="66.5" rx="5.4" ry="6.6" fill="#e6c44f"/><ellipse cx="139.4" cy="67.1" rx="2.6" ry="4.7" fill="#1b1b22"/><circle cx="137.5" cy="64.1" r="1.8" fill="#fff"/><ellipse cx="160.6" cy="66.5" rx="5.4" ry="6.6" fill="#e6c44f"/><ellipse cx="160.6" cy="67.1" rx="2.6" ry="4.7" fill="#1b1b22"/><circle cx="158.7" cy="64.1" r="1.8" fill="#fff"/><ellipse cx="131.1" cy="77.1" rx="4.7" ry="2.8" fill="#ff8fa8" opacity=".55"/><ellipse cx="168.9" cy="77.1" rx="4.7" ry="2.8" fill="#ff8fa8" opacity=".55"/><path d="M146.9,75.3 L153.1,75.3 L150.0,78.9 Z" fill="#f08aa0"/><path d="M150.0,78.9 q-2.4,3.5 -5.3,1.8 M150.0,78.9 q2.4,3.5 5.3,1.8" stroke="#5a4a4a" stroke-width="1.3" fill="none" stroke-linecap="round"/><path d="M138.2,78.3 l-16.5,-3.5 M138.2,80.6 l-16.5,1.8" stroke="#fff" stroke-opacity=".75" stroke-width="1.1" stroke-linecap="round"/><path d="M161.8,78.3 l16.5,-3.5 M161.8,80.6 l16.5,1.8" stroke="#fff" stroke-opacity=".75" stroke-width="1.1" stroke-linecap="round"/><path d="M244.6,136.5 C270.3,138.3 275.8,114.4 263.0,101.5" stroke="#f6c98b" stroke-width="8.3" fill="none" stroke-linecap="round"/><path d="M264.8,123.6 l6.4,-1.8 M268.5,113.5 l6.4,0.9" stroke="#e2a35e" stroke-width="2.8" stroke-linecap="round"/><defs><clipPath id="clip3"><ellipse cx="228.0" cy="118.1" rx="23.0" ry="25.8"/><circle cx="228.0" cy="85.0" r="22.1"/></clipPath></defs><ellipse cx="228.0" cy="118.1" rx="23.0" ry="25.8" fill="#f6c98b"/><path d="M220.6,68.4 L208.7,55.5 L206.8,77.6 Z" fill="#f6c98b" stroke-linejoin="round" stroke="#f6c98b" stroke-width="2.8"/><path d="M217.9,68.4 L210.5,60.1 L209.6,73.9 Z" fill="#f6a8b8"/><path d="M235.4,68.4 L247.3,55.5 L249.2,77.6 Z" fill="#f6c98b" stroke-linejoin="round" stroke="#f6c98b" stroke-width="2.8"/><path d="M238.1,68.4 L245.5,60.1 L246.4,73.9 Z" fill="#f6a8b8"/><circle cx="228.0" cy="85.0" r="22.1" fill="#f6c98b"/><g clip-path="url(#clip3)"><path d="M221.6,62.9 L222.8,72.1" stroke="#e2a35e" stroke-width="2.9" stroke-linecap="round"/><path d="M228.0,62.9 L228.0,72.1" stroke="#e2a35e" stroke-width="2.9" stroke-linecap="round"/><path d="M234.4,62.9 L233.2,72.1" stroke="#e2a35e" stroke-width="2.9" stroke-linecap="round"/><path d="M204.1,114.4 q7.4,-2.8 11.0,1.8 M251.9,114.4 q-7.4,-2.8 -11.0,1.8" stroke="#e2a35e" stroke-width="2.9" fill="none" stroke-linecap="round"/><path d="M204.1,125.4 q7.4,-2.8 11.0,1.8 M251.9,125.4 q-7.4,-2.8 -11.0,1.8" stroke="#e2a35e" stroke-width="2.9" fill="none" stroke-linecap="round"/><path d="M204.1,136.5 q7.4,-2.8 11.0,1.8 M251.9,136.5 q-7.4,-2.8 -11.0,1.8" stroke="#e2a35e" stroke-width="2.9" fill="none" stroke-linecap="round"/><path d="M205.9,86.8 l6.4,0.9 M205.9,92.3 l5.5,1.8 M250.1,86.8 l-6.4,0.9 M250.1,92.3 l-5.5,1.8" stroke="#e2a35e" stroke-width="2.4" stroke-linecap="round"/></g><ellipse cx="228.0" cy="123.6" rx="12.0" ry="16.6" fill="#fff3df" opacity=".95"/><ellipse cx="228.0" cy="93.2" rx="10.1" ry="7.4" fill="#fff3df"/><ellipse cx="219.7" cy="140.2" rx="6.9" ry="4.6" fill="#fff3df" stroke="#e2a35e" stroke-width="0.7" stroke-opacity=".35"/><ellipse cx="236.3" cy="140.2" rx="6.9" ry="4.6" fill="#fff3df" stroke="#e2a35e" stroke-width="0.7" stroke-opacity=".35"/><ellipse cx="219.7" cy="83.1" rx="4.2" ry="5.2" fill="#5fb7e6"/><ellipse cx="219.7" cy="83.6" rx="2.0" ry="3.7" fill="#1b1b22"/><circle cx="218.2" cy="81.3" r="1.4" fill="#fff"/><ellipse cx="236.3" cy="83.1" rx="4.2" ry="5.2" fill="#5fb7e6"/><ellipse cx="236.3" cy="83.6" rx="2.0" ry="3.7" fill="#1b1b22"/><circle cx="234.8" cy="81.3" r="1.4" fill="#fff"/><ellipse cx="213.3" cy="91.4" rx="3.7" ry="2.2" fill="#ff8fa8" opacity=".55"/><ellipse cx="242.7" cy="91.4" rx="3.7" ry="2.2" fill="#ff8fa8" opacity=".55"/><path d="M225.6,90.0 L230.4,90.0 L228.0,92.8 Z" fill="#f08aa0"/><path d="M228.0,92.8 q-1.8,2.8 -4.1,1.4 M228.0,92.8 q1.8,2.8 4.1,1.4" stroke="#5a4a4a" stroke-width="1.0" fill="none" stroke-linecap="round"/><path d="M218.8,92.3 l-12.9,-2.8 M218.8,94.2 l-12.9,1.4" stroke="#fff" stroke-opacity=".75" stroke-width="0.8" stroke-linecap="round"/><path d="M237.2,92.3 l12.9,-2.8 M237.2,94.2 l12.9,1.4" stroke="#fff" stroke-opacity=".75" stroke-width="0.8" stroke-linecap="round"/><path d="M150 9 c-3 -4.5 -9 -1.5 -7 3 c1.5 3 7 6 7 6 c0 0 5.5 -3 7 -6 c2 -4.5 -4 -7.5 -7 -3z" fill="#ff8fb3" opacity=".9"/></svg>"""


PIX_SVG = r"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 220 250" role="img" aria-label="Pix the Plex Wizard">
<title>Pix the Plex Wizard</title>
<defs>
 <linearGradient id="hat" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#4cc9f0"/><stop offset=".55" stop-color="#7c5cff"/><stop offset="1" stop-color="#5a3fd6"/></linearGradient>
 <linearGradient id="robe" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#6c4ff0"/><stop offset="1" stop-color="#3a2a9a"/></linearGradient>
 <linearGradient id="gold" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#e5a00d"/><stop offset=".5" stop-color="#ffd76a"/><stop offset="1" stop-color="#e5a00d"/></linearGradient>
 <radialGradient id="orb" cx=".4" cy=".35" r=".7"><stop offset="0" stop-color="#fff8da"/><stop offset=".45" stop-color="#ffcd57"/><stop offset="1" stop-color="#e5a00d"/></radialGradient>
 <radialGradient id="glow"><stop offset="0" stop-color="#ffcd57" stop-opacity=".75"/><stop offset="1" stop-color="#ffcd57" stop-opacity="0"/></radialGradient>
 <radialGradient id="face" cx=".45" cy=".4" r=".7"><stop offset="0" stop-color="#ffeedd"/><stop offset="1" stop-color="#f7cfae"/></radialGradient>
</defs>
<style>
 .bob{animation:bob 3s ease-in-out infinite;transform-origin:110px 230px}
 .eye{animation:blink 4.5s infinite;transform-origin:center;transform-box:fill-box}
 .pulse{animation:pulse 1.8s ease-in-out infinite;transform-origin:center;transform-box:fill-box}
 .tw1{animation:tw 2.2s ease-in-out infinite;transform-origin:center;transform-box:fill-box}
 .tw2{animation:tw 2.2s ease-in-out .7s infinite;transform-origin:center;transform-box:fill-box}
 .tw3{animation:tw 2.2s ease-in-out 1.4s infinite;transform-origin:center;transform-box:fill-box}
 .tip{animation:tip 3s ease-in-out infinite;transform-origin:120px 70px}
 @keyframes bob{50%{transform:translateY(-6px)}}
 @keyframes blink{0%,46%,50%,100%{transform:scaleY(1)}48%{transform:scaleY(.1)}}
 @keyframes pulse{50%{transform:scale(1.18);opacity:.8}}
 @keyframes tw{0%,100%{transform:scale(.4);opacity:.2}50%{transform:scale(1);opacity:1}}
 @keyframes tip{50%{transform:rotate(-4deg)}}
 @media (prefers-reduced-motion:reduce){*{animation:none!important}}
</style>
<ellipse cx="108" cy="238" rx="58" ry="8" fill="#000" opacity=".28"/>
<g class="bob">
 <!-- staff -->
 <rect x="167" y="92" width="7" height="140" rx="3.5" fill="#8a5a2b"/>
 <rect x="167" y="92" width="3" height="140" rx="1.5" fill="#a8743d"/>
 <circle cx="170" cy="82" r="30" fill="url(#glow)" class="pulse"/>
 <circle cx="170" cy="82" r="15" fill="url(#orb)" stroke="#fff3c4" stroke-width="1.5"/>
 <path d="M166 75 L178 82 L166 89 Z" fill="#fff" opacity=".9"/>
 <path d="M159 96 q11 8 22 0" stroke="url(#gold)" stroke-width="4" fill="none" stroke-linecap="round"/>
 <!-- robe -->
 <path d="M62 160 Q60 140 80 132 L140 132 Q160 140 158 160 L170 222 Q110 236 50 222 Z" fill="url(#robe)"/>
 <path d="M50 222 Q110 236 170 222 L168 212 Q110 226 52 212 Z" fill="url(#gold)"/>
 <circle cx="80" cy="190" r="2.4" fill="#ffd76a"/><circle cx="132" cy="176" r="2" fill="#bfefff"/><circle cx="118" cy="204" r="2.4" fill="#ffd76a"/><circle cx="92" cy="168" r="1.8" fill="#bfefff"/>
 <!-- feet -->
 <ellipse cx="88" cy="229" rx="15" ry="8" fill="#5b3a1e"/><ellipse cx="130" cy="229" rx="15" ry="8" fill="#5b3a1e"/>
 <!-- scarf -->
 <path d="M74 134 Q110 150 146 134 L146 146 Q110 160 74 146 Z" fill="url(#gold)"/>
 <path d="M128 146 l10 26 l-12 -2 l-4 -22 Z" fill="#e5a00d"/>
 <!-- arms -->
 <path d="M144 150 Q162 156 168 168" stroke="url(#robe)" stroke-width="18" stroke-linecap="round" fill="none"/>
 <circle cx="170" cy="166" r="9" fill="url(#face)"/>
 <path d="M76 150 Q60 162 64 184" stroke="url(#robe)" stroke-width="18" stroke-linecap="round" fill="none"/>
 <circle cx="65" cy="187" r="8.5" fill="url(#face)"/>
 <!-- head -->
 <path d="M60 98 Q58 70 80 66 L142 66 Q162 72 160 100 Q150 92 140 96 Q130 86 118 94 Q104 86 92 94 Q80 86 70 98 Z" fill="#e9e4ff"/>
 <ellipse cx="110" cy="104" rx="46" ry="40" fill="url(#face)"/>
 <path d="M66 92 Q74 72 92 80 Q100 70 112 80 Q124 70 134 80 Q150 74 156 92 Q146 84 136 90 Q124 82 112 90 Q100 82 88 90 Q76 84 66 92 Z" fill="#f1ecff"/>
 <g class="eye"><ellipse cx="92" cy="108" rx="9" ry="11.5" fill="#2a1f5c"/><circle cx="95" cy="103" r="3.6" fill="#fff"/><circle cx="89" cy="112" r="1.7" fill="#9be7ff"/></g>
 <g class="eye"><ellipse cx="128" cy="108" rx="9" ry="11.5" fill="#2a1f5c"/><circle cx="131" cy="103" r="3.6" fill="#fff"/><circle cx="125" cy="112" r="1.7" fill="#9be7ff"/></g>
 <ellipse cx="78" cy="122" rx="8" ry="5" fill="#ff8fab" opacity=".55"/><ellipse cx="142" cy="122" rx="8" ry="5" fill="#ff8fab" opacity=".55"/>
 <path d="M103 124 Q110 131 117 124" stroke="#6b3b3b" stroke-width="3" fill="none" stroke-linecap="round"/>
 <!-- hat -->
 <g class="tip">
  <path d="M66 78 Q92 4 150 14 Q176 18 190 44 Q168 30 150 40 Q140 58 156 78 Z" fill="url(#hat)"/>
  <circle cx="190" cy="45" r="7" fill="url(#gold)"/>
  <path d="M102 34 l2.5 5.5 6 .6 -4.6 3.9 1.4 5.9 -5.3 -3.1 -5.3 3.1 1.4 -5.9 -4.6 -3.9 6 -.6 Z" fill="#ffd76a"/>
  <circle cx="132" cy="28" r="2.4" fill="#e8fbff"/><circle cx="122" cy="52" r="2" fill="#e8fbff"/>
 </g>
 <ellipse cx="110" cy="80" rx="62" ry="13" fill="#4a35c2"/>
 <path d="M58 76 Q110 92 162 76 L160 84 Q110 100 60 84 Z" fill="url(#gold)"/>
 <path d="M104 80 l12 6 -12 6 Z" fill="#7c5cff"/>
</g>
<path class="tw1" d="M30 60 l3 8 8 3 -8 3 -3 8 -3 -8 -8 -3 8 -3 Z" fill="#ffd76a"/>
<path class="tw2" d="M196 140 l2.2 6 6 2.2 -6 2.2 -2.2 6 -2.2 -6 -6 -2.2 6 -2.2 Z" fill="#4cc9f0"/>
<path class="tw3" d="M28 168 l2 5 5 2 -5 2 -2 5 -2 -5 -5 -2 5 -2 Z" fill="#b9a6ff"/>
</svg>"""  # Pix the Plex Wizard, the mascot


@app.get("/pix.svg")
def pix_svg():
    return Response(PIX_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "max-age=86400"})


@app.get("/cats.svg")
def cats_svg():
    return Response(CATS_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "max-age=86400"})


@app.get("/icon.svg")
def icon_svg():
    return Response(ICON_SVG, mimetype="image/svg+xml")


@app.get("/icon.png")
@app.get("/apple-touch-icon.png")
def icon_png():
    return Response(ICON_PNG, mimetype="image/png", headers={"Cache-Control": "max-age=86400"})


@app.get("/favicon.ico")
def favicon():
    return Response(ICON_SVG, mimetype="image/svg+xml")


@app.get("/manifest.json")
def manifest():
    return jsonify(name="Seedbox Picker", short_name="Seedbox", start_url="/", display="standalone",
                   background_color="#0b0e14", theme_color="#0b0e14",
                   icons=[{"src": "/icon.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}])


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


# --------------------------------------------------------------------------
# Want list: compare a Letterboxd / IMDb list (or a pasted list or CSV export)
# against what's already in your Plex folders. Read-only.
# --------------------------------------------------------------------------

import re as _re
import html as _html
import csv as _csv
import difflib

_YEAR_RE = _re.compile(r"^(.*?)[\s._(\[-]+((?:19|20)\d{2})(?:[\s._)\]-]|$)")
_JUNK_RE = _re.compile(r"\b(2160p|1080p|720p|480p|bluray|blu-ray|web-?dl|webrip|remux|x26[45]|h\.?26[45]|hdr|uhd)\b", _re.I)


def _title_year(name):
    """'Dune Part Two (2024)' or 'Dune.Part.Two.2024.2160p...' -> ('dune part two', 2024)."""
    n = _re.sub(r"\.(mkv|mp4|avi|m4v|ts)$", "", name, flags=_re.I)
    m = _YEAR_RE.match(n)
    if m and m.group(1).strip():
        return m.group(1), int(m.group(2))
    j = _JUNK_RE.search(n)
    return (n[:j.start()] if j else n), None


def _key(title):
    import unicodedata
    t = unicodedata.normalize("NFKD", _html.unescape(title)).encode("ascii", "ignore").decode().lower().replace("&", "and")
    t = _re.sub(r"^(the|a|an)\s+", "", t.strip())
    t = t.replace("’", "'")
    return _re.sub(r"[^a-z0-9]+", "", t)


_LAST_HTTP = {}


def _http_text(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9", "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
        body = r.read().decode("utf-8", "replace")
        _LAST_HTTP.update(url=url, status=r.status, size=len(body))
        print(f"[want list] GET {url} -> {r.status}, {len(body)} bytes")
        return body


def _lb_slug_title(slug):
    """Fallback when a page only has film slugs: 'spirited-away' -> 'spirited away', 'dune-2021' -> ('dune', 2021)."""
    slug = slug.strip("/").split("/")[-1]
    ym = _re.match(r"^(.*)-((?:19|20)\d{2})$", slug)
    t, y = (ym.group(1), int(ym.group(2))) if ym else (slug, None)
    return t.replace("-", " ").title(), y


def _lb_parse(html_):
    """Pull (title, year) pairs out of any Letterboxd page that shows film posters."""
    for pat in (r'data-item-full-display-name="([^"]+)"', r'data-item-name="([^"]+)"',
                r'data-film-name="([^"]+)"', r'alt="Poster for ([^"]+)"'):
        found = _re.findall(pat, html_)
        if found:
            out = []
            for raw in found:
                name = _html.unescape(raw)
                ym = _re.match(r"^(.*)\s\(((?:19|20)\d{2})\)$", name)
                out.append((ym.group(1), int(ym.group(2))) if ym else (name, None))
            return out
    for pat in (r'data-(?:item|film)-slug="([^"]+)"', r'data-target-link="/film/([^/"]+)/"'):
        found = _re.findall(pat, html_)
        if found:
            return [_lb_slug_title(x) for x in found]
    return []


_LB_DIAG = {}


def _letterboxd_items(url):
    _LB_DIAG.clear()
    m = _re.match(r"https?://(?:www\.)?letterboxd\.com/([^?#]+)", url.strip())
    if not m:
        abort(400, "That doesn't look like a Letterboxd address.")
    path = _re.sub(r"(?:^|/)page/\d+/?$", "", m.group(1).strip("/")).strip("/")
    lm = _re.match(r"^([^/]+)/(list|watchlist)(?:/([^/]+))?", path)
    if lm:   # a member's list or watchlist
        path = f"{lm.group(1)}/{lm.group(2)}" + (f"/{lm.group(3)}" if lm.group(2) == "list" and lm.group(3) else "")
    elif path.startswith("film/"):
        abort(400, "That's a single film page. Paste a list, a watchlist, or a studio, director or actor page.")
    # Everything else (studio/, director/, actor/, films/..., etc.) is a page of film posters too.
    bases = [f"https://letterboxd.com/{path}/"]
    items, seen = [], set()
    tried_ajax = False
    while bases:
        base = bases.pop(0)
        for page in range(1, 61):
            try:
                html_ = _http_text(base + (f"page/{page}/" if page > 1 else ""))
            except urllib.error.HTTPError as ex:
                if page > 1 and ex.code == 404:
                    break
                if tried_ajax:
                    break
                abort(502, f"Letterboxd said {ex.code}. If the page is private or Letterboxd blocks the request, "
                           "open it in your browser, press Ctrl+A then Ctrl+C, and use \"or paste a list\" instead.")
            new = 0
            for t, y in _lb_parse(html_):
                if (_key(t), y) in seen:
                    continue
                seen.add((_key(t), y))
                items.append({"title": t, "year": y})
                new += 1
            if page == 1 and not new and not tried_ajax:
                # Some Letterboxd pages load their poster grid separately; follow that link.
                tried_ajax = True
                _LB_DIAG.update(first=f"{len(html_)} bytes, title: " + (_re.search(r"<title>(.*?)</title>", html_, _re.S) or [None, "?"])[1].strip()[:80])
                for u in list(dict.fromkeys(_re.findall(r'["\'](/(?:films/)?ajax/[^"\'\s<>]+)["\']', html_)))[:3]:
                    if "/poster/" in u:
                        continue
                    bases.append("https://letterboxd.com" + _html.unescape(u).rstrip("/") + "/")
                if not lm:   # known places Letterboxd serves the poster grid for browse pages
                    bases += [f"https://letterboxd.com/films/ajax/{path}/", f"https://letterboxd.com/{path}/films/"]
                break
            if not new or f"/page/{page + 1}/" not in html_:
                break
        if items:
            break
    if not items:
        abort(502, "Couldn't read any films from that Letterboxd page (it may have changed, or blocked the request). "
                   "Open it in your browser, press Ctrl+A then Ctrl+C, and use \"or paste a list\" instead. "
                   f"[details: {_LB_DIAG.get('first', 'no page')}]")
    return items


IMDB_PASTE_TIP = ("IMDb blocks apps from reading lists directly. Easy workaround: open the list in your browser, "
                  "press Ctrl+A then Ctrl+C, click \"or paste a list\" below and paste it with Ctrl+V.")


def _imdb_items(url):
    m = _re.search(r"imdb\.com/(?:[a-z]{2}/)?list/(ls\d+)", url)
    if not m:
        abort(400, "For IMDb, use a list address like https://www.imdb.com/list/ls012345678/ (or paste its CSV export).")
    items, seen = [], set()

    def walk(o, found):
        """Find title entries anywhere in IMDb's page data: {id: tt..., titleText: {text}, releaseYear: {year}}."""
        if isinstance(o, dict):
            tid, tt = o.get("id"), o.get("titleText")
            if isinstance(tid, str) and tid.startswith("tt") and isinstance(tt, dict) and tt.get("text"):
                ry = o.get("releaseYear") or {}
                found.append((tid, tt["text"], ry.get("year") if isinstance(ry, dict) else None))
            for v in o.values():
                walk(v, found)
        elif isinstance(o, list):
            for v in o:
                walk(v, found)

    host = "https://www.imdb.com"
    for page in range(1, 41):
        try:
            html_ = _http_text(f"{host}/list/{m.group(1)}/" + (f"?page={page}" if page > 1 else ""))
            if page == 1 and "__NEXT_DATA__" not in html_ and "ld+json" not in html_:
                host = "https://m.imdb.com"  # the phone site sometimes answers when the main one won't
                html_ = _http_text(f"{host}/list/{m.group(1)}/")
        except urllib.error.HTTPError as ex:
            print(f"[want list] IMDb answered {ex.code} for {ex.url}")
            if items:
                break
            abort(502, f"IMDb refused the request ({ex.code}). {IMDB_PASTE_TIP}")
        found = []
        nd = _re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html_, _re.S)
        if nd:
            try:
                walk(json.loads(nd.group(1)), found)
            except ValueError:
                pass
        if not found:  # older layout: schema.org list (titles only)
            for block in _re.findall(r'<script type="application/ld\+json">(.*?)</script>', html_, _re.S):
                try:
                    data = json.loads(block)
                except ValueError:
                    continue
                for el in (data.get("itemListElement") or []) if isinstance(data, dict) else []:
                    it = el.get("item") or {}
                    tid = _re.search(r"tt\d+", it.get("url") or "")
                    if it.get("name"):
                        found.append((tid.group(0) if tid else it["name"], _html.unescape(it["name"]), None))
        new = 0
        for tid, title, year in found:
            if tid in seen:
                continue
            seen.add(tid)
            items.append({"title": _html.unescape(title), "year": year if isinstance(year, int) else None})
            new += 1
        if not new:
            break
    if not items:
        st = _LAST_HTTP.get("status")
        why = "IMDb sent a robot check instead of the list" if st == 202 else f"IMDb's page had no list in it (status {st})"
        print(f"[want list] IMDb: {why}; {_LAST_HTTP}")
        abort(502, f"{why}. {IMDB_PASTE_TIP}")
    return items


def _text_items(text):
    """A pasted list: Letterboxd/IMDb CSV exports, or one 'Title (Year)' per line."""
    lines = [l for l in text.replace("\r", "").split("\n")]
    for i, l in enumerate(lines[:20]):
        cols = [c.strip().lower() for c in next(_csv.reader([l]), [])]
        tcol = next((cols.index(c) for c in ("title", "name") if c in cols), None)
        if tcol is not None and "year" in cols:
            ycol, items = cols.index("year"), []
            for row in _csv.reader(lines[i + 1:]):
                if len(row) > max(tcol, ycol) and row[tcol].strip():
                    y = row[ycol].strip()
                    items.append({"title": row[tcol].strip(), "year": int(y) if y.isdigit() else None})
            return items
    # a whole IMDb list page copied from the browser: numbered titles "12. Title", with the year
    # on the same line or one of the next few lines (layout differs between IMDb's list views)
    clean = [l.strip().replace("\t", " ") for l in lines if l.strip()]
    imdb, expect = [], 1
    for i, l in enumerate(clean):
        m = _re.match(r"^(\d{1,4})\.\s*(.+)$", l)
        if not m or int(m.group(1)) != expect:
            continue
        title, year = m.group(2).strip(), None
        inline = _re.match(r"^(.*?)\s*((?:19|20)\d{2})(?:[–-](?:(?:19|20)\d{2})?)?\s+\d+h", title)
        if inline:
            title, year = inline.group(1).strip(), int(inline.group(2))
        else:
            for nxt in clean[i + 1:i + 4]:
                y = _re.match(r"^((?:19|20)\d{2})(?:[–-]|\b)", nxt)
                if y:
                    year = int(y.group(1))
                    break
                if _re.match(r"^\d{1,4}\.\s", nxt):
                    break
        imdb.append({"title": title, "year": year})
        expect += 1
    if len(imdb) >= 3:
        return imdb
    items = []
    for l in lines:
        l = _re.sub(r"^\s*\d+[.)]\s+", "", l).strip()
        if not l:
            continue
        ym = _re.match(r"^(.*?)\s*[(\[]?((?:19|20)\d{2})[)\]]?$", l)
        items.append({"title": ym.group(1).strip(" -–,"), "year": int(ym.group(2))} if ym and ym.group(1).strip()
                     else {"title": l, "year": None})
    return items


_WANT_DISP = {}  # library key -> a readable name, for "closest match" hints
_WANT_WHERE = {}  # library key -> where it lives when it isn't a normal movie (e.g. "Anime · Specials")
WANTHAVE_PATH = os.path.join(APP_DIR, "wanthave.json")


def _load_marks():
    try:
        with open(WANTHAVE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _mark_key(title, year):
    return f"{_key(title)}|{year or ''}"


def _library_index(kinds):
    """Everything in the Plex folders of the given library kinds: {key: [years]}."""
    idx = {}
    count = 0
    for name, lib in CFG["libraries"].items():
        if library_kind(name) not in kinds:
            continue
        for folder in lib["paths"]:
            base = real_path(folder)
            try:
                entries = list(os.scandir(base))
            except OSError:
                continue
            todo = [(e, 0) for e in entries]
            while todo:
                e, depth = todo.pop()
                t, y = _title_year(e.name)
                k = _key(t.replace(".", " ").replace("_", " "))
                if k:
                    idx.setdefault(k, set()).add(y)
                    _WANT_DISP.setdefault(k, e.name)
                    count += 1
                # a plain folder without a year (e.g. "A-C" or "Collections") may hold movies inside
                if depth < 2 and y is None and e.is_dir() and not e.name.lower().startswith("season"):
                    try:
                        todo += [(c, depth + 1) for c in os.scandir(e.path) if c.is_dir() or c.name.lower().endswith((".mkv", ".mp4", ".avi", ".m4v"))]
                    except OSError:
                        pass
    return idx, count


def _plex_token():
    tok = ((CFG or {}).get("plex") or {}).get("token") or ""
    if tok or not IS_WINDOWS:
        return tok
    try:  # Plex Media Server on this PC keeps its own sign-in token here
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Plex, Inc.\Plex Media Server") as k:
            return winreg.QueryValueEx(k, "PlexOnlineToken")[0] or ""
    except OSError:
        return ""


def _plex_index(kind):
    """Titles and years straight from Plex Media Server on this PC (what Plex itself shows)."""
    base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
    tok = _plex_token()

    def get(path):
        req = urllib.request.Request(base + path, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    try:
        secs = get("/library/sections").get("MediaContainer", {}).get("Directory", [])
    except Exception as ex:
        print(f"[want list] Plex not reachable ({ex}); using folder scan only")
        return None, 0
    want_type = "movie" if kind == "movie" else "show"
    idx, count = {}, 0
    for sec in secs:
        if sec.get("type") != want_type:
            continue
        try:
            items = get(f"/library/sections/{sec['key']}/all?includeGuids=1").get("MediaContainer", {}).get("Metadata", [])
        except Exception as ex:
            print(f"[want list] Plex section {sec.get('title')}: {ex}")
            continue
        for it in items:
            for t in {it.get("title"), it.get("originalTitle"), it.get("titleSort")} - {None, ""}:
                k = _key(t)
                idx.setdefault(k, set()).add(it.get("year"))
                _WANT_DISP.setdefault(k, f"{it.get('title')} ({it.get('year')})")
            # also the file and folder names, in case Plex matched a file to the wrong movie
            for m in it.get("Media") or []:
                for part in m.get("Part") or []:
                    f = (part.get("file") or "").replace("\\", "/")
                    for nm in f.split("/")[-2:]:
                        t, y = _title_year(nm)
                        k = _key(t.replace(".", " ").replace("_", " "))
                        if len(k) >= 3:
                            idx.setdefault(k, set()).add(y)
                            _WANT_DISP.setdefault(k, nm)
            count += 1
    if kind == "movie":  # films kept as a special of a show (e.g. The End of Evangelion under the anime series)
        for sec in secs:
            if sec.get("type") != "show":
                continue
            try:
                eps = get(f"/library/sections/{sec['key']}/all?type=4").get("MediaContainer", {}).get("Metadata", [])
            except Exception as ex:
                print(f"[want list] Plex specials in {sec.get('title')}: {ex}")
                continue
            for ep in eps:
                if ep.get("parentIndex") not in (0, "0"):
                    continue
                y = ep.get("year") or (int(ep["originallyAvailableAt"][:4]) if (ep.get("originallyAvailableAt") or "")[:4].isdigit() else None)
                where = f"{sec.get('title')} · {ep.get('grandparentTitle') or ''} specials".replace(" ·  specials", " · specials")
                names = [ep.get("title")]
                for m in ep.get("Media") or []:
                    for part in m.get("Part") or []:
                        names.append(_title_year((part.get("file") or "").replace("\\", "/").split("/")[-1])[0].replace(".", " ").replace("_", " "))
                for t in names:
                    k = _key(t or "")
                    if len(k) >= 4:
                        idx.setdefault(k, set()).add(y)
                        _WANT_DISP.setdefault(k, f"{t} ({where})")
                        _WANT_WHERE.setdefault(k, where)
                count += 1
    return idx, count


@app.post("/api/wantlist")
def api_wantlist():
    b = request.get_json(force=True) or {}
    url, text = (b.get("url") or "").strip(), b.get("text") or ""
    kind = b.get("kind") or "movie"
    if url:
        items = _letterboxd_items(url) if "letterboxd.com" in url else _imdb_items(url) if "imdb.com" in url else None
        if items is None:
            abort(400, "Paste a Letterboxd or IMDb address (list, watchlist, studio, director, actor), or the list itself.")
    elif text.strip():
        items = _text_items(text)
    else:
        abort(400, "Paste a list address or a list first.")
    idx, scanned = _library_index({"movie"} if kind == "movie" else {"tv", "anime"})
    pidx, pcount = _plex_index(kind)
    for k, ys in (pidx or {}).items():
        idx.setdefault(k, set()).update(ys)
    marks = _load_marks()
    keys = list(idx)
    by_len = sorted(keys)

    def year_ok(y, years):
        return y is None or None in years or any(abs(y - x) <= 1 for x in years if x)

    have = 0
    for it in items:
        k = _key(it["title"])
        years = idx.get(k)
        ok = bool(years) and year_ok(it["year"], years)
        if not ok and ":" in it["title"]:  # "Neon Genesis Evangelion: The End of Evangelion" -> "The End of Evangelion"
            k2 = _key(it["title"].split(":", 1)[1])
            if len(k2) >= 6 and k2 in idx and year_ok(it["year"], idx[k2]):
                ok, k = True, k2
        if ok and k in _WANT_WHERE:
            it["where"] = _WANT_WHERE[k]
        if not ok and len(k) >= 6:  # "Hundreds of Beavers Extended Cut", "Title 2022 1080p ..." and the like
            for lk in keys:
                if lk != k and (lk.startswith(k) or (len(lk) >= 6 and k.startswith(lk))) and year_ok(it["year"], idx[lk]):
                    ok = True
                    break
        mk = marks.get(_mark_key(it["title"], it["year"]))
        if mk is not None:
            it["manual"] = True
            ok = bool(mk)
        it["have"] = ok
        have += ok
        if not ok and k:
            close = difflib.get_close_matches(k, by_len, n=1, cutoff=0.82)
            if close:
                it["close"] = _WANT_DISP.get(close[0], close[0])
    return jsonify(items=items, have=have, total=len(items), scanned=scanned, plex=pcount if pidx is not None else None)


_INPLEX_CACHE = {}


_INPLEX_BUILDING = set()
_INPLEX_LOCK = threading.Lock()


def _have_index(kind):
    """Library folders + Plex's own list for this kind. Built in the background (scanning big drives
    can take a while) and refreshed every 10 minutes; returns None until the first build is done."""
    c = _INPLEX_CACHE.get(kind)
    fresh = c and time.time() - c[0] < 600
    if not fresh:
        with _INPLEX_LOCK:
            start = kind not in _INPLEX_BUILDING
            _INPLEX_BUILDING.add(kind)
        if start:
            threading.Thread(target=_build_have_index, args=(kind,), daemon=True).start()
    return c[1] if c else None


def _build_have_index(kind):
    try:
        _INPLEX_CACHE[kind] = (time.time(), _scan_have_index(kind))
    except Exception as ex:
        print(f"[in plex] couldn't read the {kind} library: {ex}")
        _INPLEX_CACHE[kind] = (time.time() - 480, {})  # try again in ~2 minutes
    finally:
        with _INPLEX_LOCK:
            _INPLEX_BUILDING.discard(kind)


_SXE_RE = _re.compile(r"(?<![a-z0-9])S(\d{1,2})[\s._-]?E(\d{1,3})(?![0-9])((?:[\s._]?-?[\s._]?E\d{1,3}(?![0-9p])|-\d{1,3}(?![0-9p]))*)", _re.I)
_NXN_RE = _re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![0-9])", _re.I)
_SEASON_ONLY_RE = _re.compile(r"(?<![a-z0-9])(?:S(\d{1,2})(?![\s._-]?E\d)(?![0-9])|Season[\s._-]?(\d{1,2})(?![0-9]))", _re.I)
_LONE_EP_RE = _re.compile(r"(?:(?<![a-z0-9])E(?:p(?:isode)?)?[\s._-]?(\d{1,3})(?![0-9])|\s-\s(\d{1,3})(?:v\d)?(?=[\s.\[(]|$))", _re.I)
_ABS_RE = _re.compile(r"^\[[^\]]+\]\s*.+?\s-\s(\d{1,4})(?:v\d)?(?=[\s.\[(]|$)")


def _episodes_of(name, season_hint=None):
    """'Show.S02E05E06.1080p.mkv' -> (2, [5, 6]); 'Show S02 1080p' -> (2, []) (a season pack);
    '[Grp] Show - 07 [1080p]' -> (-1, [7]) (anime absolute numbering); nothing recognisable -> None."""
    m = _SXE_RE.search(name)
    if m:
        s, first = int(m.group(1)), int(m.group(2))
        eps = [first] + [int(x) for x in _re.findall(r"\d{1,3}", m.group(3) or "")]
        if len(eps) == 2 and m.group(3) and "-" in m.group(3) and eps[1] > eps[0]:
            eps = list(range(eps[0], eps[1] + 1))  # S01E01-E04 / S01E01-04
        return s, sorted(set(e for e in eps if e < 1000))
    m = _NXN_RE.search(name)
    if m:
        return int(m.group(1)), [int(m.group(2))]
    m = _ABS_RE.match(name)
    if m and season_hint is None:
        return -1, [int(m.group(1))]
    m = _SEASON_ONLY_RE.search(name)
    if m:
        return int(m.group(1) or m.group(2)), []
    if season_hint is not None:
        m = _LONE_EP_RE.search(name)
        if m:
            return season_hint, [int(m.group(1) or m.group(2))]
    return None


def _season_of_folder(n):
    m = _re.match(r"^(?:season|series|staffel|saison|s)[\s._-]*0*(\d{1,2})\s*$", n.strip(), _re.I)
    return int(m.group(1)) if m else (0 if n.strip().lower() in ("specials", "special") else None)


def _show_key(name):
    k = _key(name.replace(".", " ").replace("_", " "))
    return _re.sub(r"(19|20)\d{2}$", "", k) or k


def _scan_show_folder(path, add, depth=0, season=None):
    """Every episode file under one show folder, by (season, episode)."""
    try:
        entries = list(os.scandir(path))
    except OSError:
        return
    for e in entries:
        if e.is_dir():
            if depth < 3:
                sf = _season_of_folder(e.name)
                _scan_show_folder(e.path, add, depth + 1, sf if sf is not None else season)
        elif os.path.splitext(e.name)[1].lower() in (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv", ".webm"):
            got = _episodes_of(e.name, season)
            if got and got[1]:
                for ep in got[1]:
                    add(got[0], ep)


def _scan_ep_index():
    """{show key: {season: {episodes}}} from the TV/anime folders on disk, plus Plex's own episode list."""
    idx = {}

    def adder(k):
        return lambda s, e: idx.setdefault(k, {}).setdefault(s, set()).add(e)

    for name, lib in CFG["libraries"].items():
        if library_kind(name) not in ("tv", "anime"):
            continue
        for folder in lib["paths"]:
            try:
                shows = [e for e in os.scandir(real_path(folder)) if e.is_dir()]
            except OSError:
                continue
            for e in shows:
                k = _show_key(e.name)
                if k:
                    _scan_show_folder(e.path, adder(k), 0, None)
    try:
        base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
        tok = _plex_token()

        def get(path):
            req = urllib.request.Request(base + path, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode("utf-8", "replace"))

        for sec in get("/library/sections").get("MediaContainer", {}).get("Directory", []):
            if sec.get("type") != "show":
                continue
            for ep in get(f"/library/sections/{sec['key']}/all?type=4").get("MediaContainer", {}).get("Metadata", []) or []:
                s, n, t = ep.get("parentIndex"), ep.get("index"), ep.get("grandparentTitle")
                if t and isinstance(s, int) and isinstance(n, int):
                    adder(_show_key(t))(s, n)
    except Exception as ex:
        print(f"[in plex] episode list from Plex not available ({ex}); using the folders only")
    return idx


def _ep_runs(eps):
    """[1,2,3,5,7,8] -> 'E01–E03, E05, E07–E08'."""
    eps, out, i = sorted(eps), [], 0
    while i < len(eps):
        j = i
        while j + 1 < len(eps) and eps[j + 1] == eps[j] + 1:
            j += 1
        out.append(f"E{eps[i]:02d}" + (f"–E{eps[j]:02d}" if j > i else ""))
        i = j + 1
    return ", ".join(out)


def _scan_have_index(kind):
    if kind == "eps":
        return _scan_ep_index()
    idx, _ = _library_index({"movie"} if kind == "movie" else {"tv", "anime"})
    try:
        pidx, _ = _plex_index(kind)
    except Exception:
        pidx = None
    for k, ys in (pidx or {}).items():
        idx.setdefault(k, set()).update(ys)
    return idx


_TV_RE = _re.compile(r"^(.*?)[\s._-]+(?:S\d{1,2}(?:-?E\d{1,3})*|Season[\s._-]?\d{1,2}|\d{1,2}x\d{2})\b", _re.I)


_ANIME_RE = _re.compile(r"^\[[^\]]+\]\s*(.+?)\s*(?:[\[(](?:19|20)\d{2}[\])])?\s*(?:-\s*)?(?:E|EP|#)?\d{1,4}(?:v\d)?\b", _re.I)


@app.post("/api/inplex")
def api_inplex():
    """Which of these seedbox names are already in Plex? Movies by title+year; TV by show name."""
    names = (request.get_json(force=True) or {}).get("names") or []
    out, eps_out = {}, {}
    mv, tvi, epi = _have_index("movie"), _have_index("tv"), _have_index("eps")
    if mv is None or tvi is None or epi is None:
        return jsonify(have={}, pending=True)
    for n in names[:400]:
        tv = _TV_RE.match(n) or _ANIME_RE.match(n)
        if tv:
            idx = tvi
            k = _key(tv.group(1).replace(".", " ").replace("_", " "))
            k = _re.sub(r"(19|20)\d{2}$", "", k) if k not in idx else k
            have_show = bool(k and (k in idx or _show_key(tv.group(1)) in epi))
            out[n] = "show" if have_show else ""
            got = _episodes_of(n) if have_show else None
            seasons = epi.get(_show_key(tv.group(1))) or epi.get(k) or {}
            if got:
                s, want = got
                had = sorted(seasons.get(s, ()))
                if s == -1 and not had:  # anime by absolute number: look across every season
                    had = sorted(set().union(*seasons.values())) if seasons else []
                info = {"s": s, "e": want, "have": len(had), "runs": _ep_runs(had)}
                if want:
                    missing = [e for e in want if e not in had]
                    info["missing"] = missing
                    if not missing:
                        out[n] = "ep"
                elif had:
                    out[n] = "season"
                eps_out[n] = info
            continue
        t, y = _title_year(n)
        k = _key(t.replace(".", " ").replace("_", " "))
        if not k:
            out[n] = ""
            continue
        idx = mv
        ys = idx.get(k)
        ok = bool(ys) and (y is None or None in ys or any(abs(y - x) <= 1 for x in ys if x))
        if not ok and len(k) >= 6:
            ok = any(lk != k and (lk.startswith(k) or (len(lk) >= 6 and k.startswith(lk))) and
                     (y is None or None in idx[lk] or any(abs(y - x) <= 1 for x in idx[lk] if x)) for lk in idx)
        out[n] = "movie" if ok else ""
    return jsonify(have=out, eps=eps_out)


# ---- Missing episodes: compare every show you have against its full aired episode list (TVmaze) ----
TVMAZE = "https://api.tvmaze.com"
MISSING_CACHE_PATH = os.path.join(APP_DIR, "missing_cache.json")    # TVmaze answers, so a re-check is quick
MISSING_RESULT_PATH = os.path.join(APP_DIR, "missing_result.json")  # the last check, shown again on open
MISSING_HIDE_PATH = os.path.join(APP_DIR, "missing_hidden.json")    # shows you told it to stop listing
_MISS = {"running": False, "done": 0, "total": 0, "show": "", "error": ""}
_MISS_LOCK = threading.Lock()
_TVM_LOCK = threading.Lock()
_TVM_LAST = [0.0]


def _json_load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _json_save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _tvmaze_get(path):
    """GET from TVmaze (free, no key). Stays under its limit of 20 calls per 10 seconds; None on 404."""
    for attempt in range(4):
        with _TVM_LOCK:
            wait_s = _TVM_LAST[0] + 0.55 - time.time()
            if wait_s > 0:
                time.sleep(wait_s)
            _TVM_LAST[0] = time.time()
        req = urllib.request.Request(TVMAZE + path, headers={"User-Agent": "seedbox-picker", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                return None
            if ex.code == 429 and attempt < 3:
                time.sleep(4 + attempt * 3)
                continue
            raise
    return None


def _library_shows():
    """Every show you have: Plex's own list (with TVDB/IMDb ids for an exact match) plus any
    TV/anime folder on the drives that Plex doesn't list. [{title, year, key, tvdb, imdb}]"""
    shows = {}
    try:
        base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
        tok = _plex_token()

        def get(path):
            req = urllib.request.Request(base + path, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode("utf-8", "replace"))

        for sec in get("/library/sections").get("MediaContainer", {}).get("Directory", []):
            if sec.get("type") != "show":
                continue
            for it in get(f"/library/sections/{sec['key']}/all?includeGuids=1").get("MediaContainer", {}).get("Metadata", []) or []:
                t = it.get("title") or ""
                k = _show_key(t)
                if not k:
                    continue
                ids = {}
                for g in it.get("Guid") or []:
                    gid = g.get("id") or ""
                    if gid.startswith("tvdb://"):
                        ids["tvdb"] = gid[7:]
                    elif gid.startswith("imdb://"):
                        ids["imdb"] = gid[7:]
                shows.setdefault(k, {"title": t, "year": it.get("year"), "key": k, **ids})
    except Exception as ex:
        print(f"[missing] Plex's show list not available ({ex}); using the folders only")
    for name, lib in CFG["libraries"].items():
        if library_kind(name) not in ("tv", "anime"):
            continue
        for folder in lib["paths"]:
            try:
                entries = [e for e in os.scandir(real_path(folder)) if e.is_dir()]
            except OSError:
                continue
            for e in entries:
                if e.name.startswith((".", "$")) or e.name.lower() in ("system volume information", "recycler"):
                    continue
                k = _show_key(e.name)
                if k and k not in shows:
                    t, y = _title_year(e.name)
                    shows[k] = {"title": t.replace(".", " ").replace("_", " ").strip() or e.name, "year": y, "key": k}
    return sorted(shows.values(), key=lambda s: s["title"].lower())


def _tvmaze_show(sh, cache):
    """The TVmaze show (with its episode list) for one of your shows, or None if it can't be matched."""
    ent = cache.setdefault("shows", {}).get(sh["key"]) or {}
    tid = ent.get("id")
    if not tid and "id" in ent and time.time() - ent.get("t", 0) < 3 * 86400:
        return None  # looked for it recently and TVmaze doesn't have it
    if not tid:
        found = None
        if sh.get("tvdb"):
            found = _tvmaze_get(f"/lookup/shows?thetvdb={urllib.parse.quote(str(sh['tvdb']))}")
        if not found and sh.get("imdb"):
            found = _tvmaze_get(f"/lookup/shows?imdb={urllib.parse.quote(str(sh['imdb']))}")
        if not found:
            hits = _tvmaze_get("/search/shows?q=" + urllib.parse.quote(sh["title"])) or []
            best = None
            for h in hits:
                s = h.get("show") or {}
                if _show_key(s.get("name") or "") != sh["key"]:
                    continue
                py = (s.get("premiered") or "")[:4]
                if sh.get("year") and py.isdigit() and abs(int(py) - int(sh["year"])) <= 1:
                    best = s
                    break
                best = best or s
            found = best or (hits[0]["show"] if hits and (hits[0].get("score") or 0) >= 0.7 else None)
        if not found:
            cache["shows"][sh["key"]] = {"id": None, "t": time.time()}
            return None
        tid = found["id"]
    if ent.get("id") == tid and ent.get("data") and time.time() - ent.get("t", 0) < (7 * 86400 if ent["data"].get("status") == "Ended" else 12 * 3600):
        return ent["data"]
    full = _tvmaze_get(f"/shows/{tid}?embed=episodes")
    if not full:
        return None
    data = {"id": tid, "name": full.get("name"), "status": full.get("status"), "url": full.get("url"),
            "premiered": full.get("premiered"),
            "eps": [[e.get("season"), e.get("number"), e.get("name") or "", e.get("airdate") or ""]
                    for e in (full.get("_embedded") or {}).get("episodes") or []
                    if isinstance(e.get("season"), int) and isinstance(e.get("number"), int)]}
    cache["shows"][sh["key"]] = {"id": tid, "t": time.time(), "data": data}
    return data


def _missing_for(sh, tv, have, today):
    """Compare one show's aired episodes with the ones you have. Returns a result row."""
    aired = [e for e in tv["eps"] if e[0] >= 1 and e[3] and e[3] <= today]
    upcoming = sorted((e for e in tv["eps"] if e[0] >= 1 and (not e[3] or e[3] > today)), key=lambda e: (e[3] or "9999", e[0], e[1]))
    have = {s: set(v) for s, v in (have or {}).items()}
    absolute = have.pop(-1, set())
    if absolute:  # anime numbered 1..N across the whole run: map to the Nth aired episode
        order = sorted(aired, key=lambda e: (e[0], e[1]))
        for i, e in enumerate(order, 1):
            if i in absolute:
                have.setdefault(e[0], set()).add(e[1])
    seasons = []
    for s in sorted({e[0] for e in aired}):
        eps = sorted((e for e in aired if e[0] == s), key=lambda e: e[1])
        got = have.get(s, set())
        miss = [{"e": e[1], "name": e[2], "date": e[3]} for e in eps if e[1] not in got]
        seasons.append({"s": s, "total": len(eps), "have": len(eps) - len(miss), "missing": miss})
    row = {"title": sh["title"], "year": sh.get("year"), "key": sh["key"], "status": tv.get("status") or "",
           "url": tv.get("url") or "", "seasons": seasons,
           "missing": sum(len(x["missing"]) for x in seasons), "aired": len(aired),
           "have": sum(x["have"] for x in seasons)}
    if upcoming and upcoming[0][3]:
        n = upcoming[0]
        row["next"] = {"s": n[0], "e": n[1], "name": n[2], "date": n[3]}
    return row


def _missing_check(only=None):
    """Go through every show (or just `only`), build the report and keep it on disk."""
    today = time.strftime("%Y-%m-%d")
    cache = _json_load(MISSING_CACHE_PATH, {})
    try:
        shows = _library_shows()
        if only:
            ok = _show_key(only)
            shows = [s for s in shows if s["key"] == ok] or [{"title": only, "year": None, "key": ok}]
        c = _INPLEX_CACHE.get("eps")
        epi = c[1] if only and c and c[1] and time.time() - c[0] < 600 else _scan_ep_index()
        if not only:
            _INPLEX_CACHE["eps"] = (time.time(), epi)
            with _MISS_LOCK:
                _MISS.update(total=len(shows), done=0)
        rows, unmatched, unreadable = [], [], []
        for i, sh in enumerate(shows):
            if not only:
                with _MISS_LOCK:
                    _MISS.update(done=i, show=sh["title"])
            try:
                tv = _tvmaze_show(sh, cache)
            except Exception as ex:
                print(f"[missing] {sh['title']}: {ex}")
                tv = None
            if not tv:
                unmatched.append(sh["title"])
                continue
            have = epi.get(sh["key"]) or epi.get(_show_key(tv.get("name") or ""))
            if not have:  # no episode numbers found in its file names, so we can't tell what's missing
                unreadable.append(sh["title"])
                continue
            rows.append(_missing_for(sh, tv, have, today))
            if i % 20 == 19:
                _json_save(MISSING_CACHE_PATH, cache)
        _json_save(MISSING_CACHE_PATH, cache)
        res = {"at": time.time(), "shows": rows, "unmatched": unmatched, "unreadable": unreadable, "only": only or ""}
        if not only:
            _json_save(MISSING_RESULT_PATH, res)
        return res
    finally:
        if not only:
            with _MISS_LOCK:
                _MISS.update(done=_MISS["total"], show="")


def _missing_bg():
    try:
        _missing_check()
        with _MISS_LOCK:
            _MISS["error"] = ""
    except Exception as ex:
        print(f"[missing] check failed: {ex}")
        with _MISS_LOCK:
            _MISS["error"] = str(ex)
    finally:
        with _MISS_LOCK:
            _MISS["running"] = False


@app.get("/api/missing")
def api_missing():
    with _MISS_LOCK:
        st = dict(_MISS)
    return jsonify(status=st, result=_json_load(MISSING_RESULT_PATH, None), hidden=_json_load(MISSING_HIDE_PATH, []))


@app.post("/api/missing/run")
def api_missing_run():
    with _MISS_LOCK:
        if not _MISS["running"]:
            _MISS.update(running=True, done=0, total=0, show="Reading your library", error="")
            threading.Thread(target=_missing_bg, daemon=True).start()
    return api_missing()


@app.get("/api/missing/show")
def api_missing_show():
    """Check just one show right now (from the Plex PC search)."""
    name = (request.args.get("name") or "").strip()
    if not name:
        abort(400, "Which show?")
    try:
        res = _missing_check(only=name)
    except urllib.error.URLError as ex:
        abort(502, f"Couldn't reach TVmaze for the episode list ({ex.reason}).")
    return jsonify(result=res)


@app.get("/api/missing/shows")
def api_missing_shows():
    """Names of every show you have, for the pick-a-show box."""
    return jsonify(shows=[s["title"] for s in _library_shows()])


@app.post("/api/missing/hide")
def api_missing_hide():
    b = request.get_json(force=True) or {}
    k = b.get("key") or ""
    hidden = [h for h in _json_load(MISSING_HIDE_PATH, []) if h != k]
    if k and not b.get("unhide"):
        hidden.append(k)
    _json_save(MISSING_HIDE_PATH, hidden)
    return jsonify(hidden=hidden)


# ---- Missing movies: a series, franchise, director or actor's films vs. your movie library (Wikidata, free, no key) ----
WD_SPARQL = "https://query.wikidata.org/sparql"
WD_API = "https://www.wikidata.org/w/api.php"
WD_UA = "seedbox-picker/1.0 (https://github.com/mcmahaaj/seedbox-picker)"
MMISS_CACHE_PATH = os.path.join(APP_DIR, "movie_missing_cache.json")    # Wikidata answers, so a re-check is quick
MMISS_RESULT_PATH = os.path.join(APP_DIR, "movie_missing_result.json")  # the last collection check, shown again on open
MMISS_HIDE_PATH = os.path.join(APP_DIR, "movie_missing_hidden.json")    # collections you told it to stop listing
_MMISS = {"running": False, "done": 0, "total": 0, "step": "", "error": ""}
_MMISS_LOCK = threading.Lock()
_WD_LOCK = threading.Lock()
_WD_LAST = [0.0]
_WD_CACHE = {}
_WD_CACHE_LOCK = threading.Lock()
_FILM_ROLES = ("series", "franchise", "director", "actor")


def _wd_fetch(url, data=None, timeout=60):
    """GET/POST to Wikidata, one call at a time with a short gap, as Wikidata asks of tools."""
    for attempt in range(4):
        with _WD_LOCK:
            wait_s = _WD_LAST[0] + 0.4 - time.time()
            if wait_s > 0:
                time.sleep(wait_s)
            _WD_LAST[0] = time.time()
        req = urllib.request.Request(url, data=data, headers={
            "User-Agent": WD_UA, "Accept": "application/sparql-results+json, application/json",
            **({"Content-Type": "application/x-www-form-urlencoded"} if data else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as ex:
            if ex.code in (429, 503) and attempt < 3:
                try:
                    pause = min(int(ex.headers.get("Retry-After") or 0), 30)
                except ValueError:
                    pause = 0
                time.sleep(pause or 3 + attempt * 4)
                continue
            raise
    return None


def _wd_cache_get(k, max_age):
    with _WD_CACHE_LOCK:
        if not _WD_CACHE:
            _WD_CACHE.update(_json_load(MMISS_CACHE_PATH, {}))
        hit = _WD_CACHE.get(k)
    return hit["v"] if hit and time.time() - hit["t"] < max_age else None


def _wd_cache_put(k, v):
    with _WD_CACHE_LOCK:
        _WD_CACHE[k] = {"t": time.time(), "v": v}
        if len(_WD_CACHE) > 600:  # keep the file small: drop the oldest answers
            for old in sorted(_WD_CACHE, key=lambda x: _WD_CACHE[x]["t"])[:len(_WD_CACHE) - 500]:
                _WD_CACHE.pop(old, None)
        try:
            _json_save(MMISS_CACHE_PATH, _WD_CACHE)
        except OSError:
            pass


def _sparql(q, max_age=3 * 86400):
    """Run a Wikidata query; answers are kept for a few days."""
    import hashlib
    k = "q:" + hashlib.sha1(q.encode("utf-8")).hexdigest()
    got = _wd_cache_get(k, max_age)
    if got is not None:
        return got
    d = _wd_fetch(WD_SPARQL, urllib.parse.urlencode({"query": q, "format": "json"}).encode("utf-8"), timeout=70)
    rows = [{n: (v.get("value") or "") for n, v in b.items()} for b in ((d or {}).get("results") or {}).get("bindings") or []]
    _wd_cache_put(k, rows)
    return rows


def _qid(uri):
    return (uri or "").rsplit("/", 1)[-1]


_WD_FILM = "?film wdt:P31/wdt:P279* wd:Q11424 . MINUS { ?film wdt:P31 wd:Q24862 }"  # a film, but not a short film


def _wd_film_pattern(role, qid):
    if role == "series":
        return (f"{{ ?film p:P179 ?st . ?st ps:P179 wd:{qid} . OPTIONAL {{ ?st pq:P1545 ?ord }} }}"
                f" UNION {{ ?film wdt:P179/wdt:P179 wd:{qid} }}")
    if role == "franchise":
        return (f"{{ ?film wdt:P8345 wd:{qid} }} UNION {{ ?film wdt:P179/wdt:P8345 wd:{qid} }}"
                f" UNION {{ ?film wdt:P179 wd:{qid} }} UNION {{ ?film wdt:P179/wdt:P179 wd:{qid} }}")
    if role == "director":
        return f"?film wdt:P57 wd:{qid} ."
    return f"?film wdt:P161 wd:{qid} ."


def _wd_films(rows):
    """SPARQL rows -> one entry per film (earliest release date, first ids seen)."""
    films = {}
    for r in rows:
        q = _qid(r.get("film"))
        if not q:
            continue
        f = films.setdefault(q, {"qid": q, "title": r.get("filmLabel") or q, "date": "", "imdb": "", "tmdb": "", "ord": ""})
        d = (r.get("date") or "")[:10]
        if d and (not f["date"] or d < f["date"]):
            f["date"] = d
        for k in ("imdb", "tmdb", "ord"):
            if r.get(k) and not f[k]:
                f[k] = r[k]
    for f in films.values():
        f["year"] = int(f["date"][:4]) if f["date"][:4].isdigit() else None
        if f["title"] == f["qid"]:  # no English name on Wikidata
            f["title"] = ""
    return [f for f in films.values() if f["title"]]


_FILM_SELECT = ("OPTIONAL { ?film wdt:P577 ?date } OPTIONAL { ?film wdt:P345 ?imdb } OPTIONAL { ?film wdt:P4947 ?tmdb }"
                " SERVICE wikibase:label { bd:serviceParam wikibase:language \"en,mul\". }")


def _library_movies():
    """Every movie Plex lists, with the IMDb / TMDB ids Plex matched it to. [{title, year, imdb, tmdb}]"""
    out = []
    base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
    tok = _plex_token()

    def get(path):
        req = urllib.request.Request(base + path, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    try:
        for sec in get("/library/sections").get("MediaContainer", {}).get("Directory", []):
            if sec.get("type") != "movie":
                continue
            for it in get(f"/library/sections/{sec['key']}/all?includeGuids=1").get("MediaContainer", {}).get("Metadata", []) or []:
                m = {"title": it.get("title") or "", "year": it.get("year"), "imdb": "", "tmdb": ""}
                for gid in [g.get("id") or "" for g in it.get("Guid") or []] + [it.get("guid") or ""]:
                    im = _re.search(r"(?:imdb://)(tt\d+)", gid)
                    tm = _re.search(r"(?:tmdb://|themoviedb://)(\d+)", gid)
                    if im and not m["imdb"]:
                        m["imdb"] = im.group(1)
                    if tm and not m["tmdb"]:
                        m["tmdb"] = tm.group(1)
                out.append(m)
    except Exception as ex:
        print(f"[missing movies] Plex's movie list not available ({ex}); matching by folder names only")
    return out


def _movie_have():
    """What you have, for matching: Plex's ids plus every title/year from Plex and the movie folders."""
    mine = _library_movies()
    idx = _have_index("movie")
    if idx is None:
        idx = _scan_have_index("movie")
    return {"imdb": {m["imdb"] for m in mine if m["imdb"]}, "tmdb": {m["tmdb"] for m in mine if m["tmdb"]},
            "idx": idx or {}, "movies": mine}


def _film_have(f, have):
    if f.get("imdb") and f["imdb"] in have["imdb"]:
        return True
    if f.get("tmdb") and f["tmdb"] in have["tmdb"]:
        return True
    ys = have["idx"].get(_key(f["title"]))
    if ys is None:
        ys = have["idx"].get(_key(_re.sub(r"\s*\(.*?\)\s*$", "", f["title"])))
    if ys is None:
        return False
    y = f.get("year")
    return not y or any(v is None or abs(v - y) <= 1 for v in ys)


def _film_rows(films, have, today):
    out = []
    for f in films:
        st = "have" if _film_have(f, have) else ("soon" if f["date"] and f["date"] > today else "missing")
        out.append({"qid": f["qid"], "title": f["title"], "year": f["year"], "date": f["date"], "imdb": f["imdb"],
                    "ord": f.get("ord") or "", "state": st})
    return out


def _ord_key(f):
    try:
        o = float(f.get("ord") or "x")
    except ValueError:
        o = 9999.0
    return (o, f.get("date") or "9999", f["title"].lower())


def _wd_search(text, role):
    """People, series and franchises on Wikidata matching the text, with how many films each has per role."""
    d = _wd_fetch(WD_API + "?" + urllib.parse.urlencode({"action": "wbsearchentities", "search": text, "language": "en",
                                                         "uselang": "en", "type": "item", "limit": 15, "format": "json"}), timeout=25)
    cands = [{"qid": s.get("id"), "name": s.get("label") or s.get("id"), "desc": s.get("description") or ""}
             for s in (d or {}).get("search") or [] if s.get("id")]
    if not cands:
        return []
    vals = " ".join("wd:" + c["qid"] for c in cands)
    q = f"""SELECT ?c ?k (COUNT(DISTINCT ?film) AS ?n) WHERE {{
  VALUES ?c {{ {vals} }}
  {{ ?film wdt:P57 ?c . BIND("director" AS ?k) }} UNION {{ ?film wdt:P161 ?c . BIND("actor" AS ?k) }}
  UNION {{ ?film wdt:P179 ?c . BIND("series" AS ?k) }} UNION {{ ?film wdt:P179/wdt:P179 ?c . BIND("series" AS ?k) }}
  UNION {{ ?film wdt:P8345 ?c . BIND("franchise" AS ?k) }} UNION {{ ?film wdt:P179/wdt:P8345 ?c . BIND("franchise" AS ?k) }}
  {_WD_FILM}
}} GROUP BY ?c ?k"""
    counts = {}
    for r in _sparql(q, max_age=7 * 86400):
        counts.setdefault(_qid(r["c"]), {})[r["k"]] = int(r.get("n") or 0)
    out = []
    for c in cands:
        n = counts.get(c["qid"]) or {}
        if n.get("series") and not n.get("franchise"):
            n["franchise"] = n["series"]  # a film series is also fine to look at as a franchise
        if role in _FILM_ROLES and not n.get(role):
            continue
        if not any(n.values()):
            continue
        c["counts"] = n
        out.append(c)
    return out


def _wd_list(qid, role):
    q = f"""SELECT ?film ?filmLabel ?date ?imdb ?tmdb ?ord WHERE {{
  {_wd_film_pattern(role, qid)}
  {_WD_FILM}
  {_FILM_SELECT}
}}"""
    films = _wd_films(_sparql(q))
    films.sort(key=_ord_key if role == "series" else (lambda f: (f["date"] or "9999", f["title"].lower())))
    return films


def _batches(xs, n):
    xs = list(xs)
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def _movie_missing_check():
    """For every movie you have: the film series it's part of and its direct sequel / prequel,
    then which of those films you don't have yet."""
    today = time.strftime("%Y-%m-%d")

    def step(s, done=None, total=None):
        with _MMISS_LOCK:
            _MMISS["step"] = s
            if done is not None:
                _MMISS["done"] = done
            if total is not None:
                _MMISS["total"] = total

    step("Reading your movie library")
    have = _movie_have()
    ids = [("P345", m["imdb"]) for m in have["movies"] if m["imdb"]] + [("P4947", m["tmdb"]) for m in have["movies"] if m["tmdb"] and not m["imdb"]]
    groups, links, owned_q = {}, [], {}
    chunks = _batches(ids, 120)
    for i, chunk in enumerate(chunks):
        step(f"Finding the series your movies belong to ({i + 1} of {len(chunks)})", i, len(chunks) * 2)
        imdb = " ".join(f'"{v}"' for p, v in chunk if p == "P345" and _re.fullmatch(r"tt\d+", v))
        tmdb = " ".join(f'"{v}"' for p, v in chunk if p == "P4947" and _re.fullmatch(r"\d+", v))
        q = f"""SELECT DISTINCT ?mine ?mineLabel ?rel ?grp ?grpLabel WHERE {{
  {{ VALUES ?imdb {{ {imdb} }} ?mine wdt:P345 ?imdb . }} UNION {{ VALUES ?tmdb {{ {tmdb} }} ?mine wdt:P4947 ?tmdb . }}
  {{ ?mine wdt:P179 ?grp . BIND("series" AS ?rel) }} UNION {{ ?mine wdt:P155 ?grp . BIND("prequel" AS ?rel) }}
  UNION {{ ?mine wdt:P156 ?grp . BIND("sequel" AS ?rel) }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,mul". }}
}}"""
        for r in _sparql(q):
            m, g = _qid(r["mine"]), _qid(r["grp"])
            owned_q[m] = r.get("mineLabel") or m
            if r["rel"] == "series":
                groups.setdefault(g, {"qid": g, "title": r.get("grpLabel") or g})
            else:
                links.append({"from": m, "rel": r["rel"], "film": g})
    # every film in those series, many series per query
    films_by_group = {}
    gchunks = _batches(groups, 40)
    for i, chunk in enumerate(gchunks):
        step(f"Reading the films in {len(groups)} series ({i + 1} of {len(gchunks)})", len(chunks) + i, len(chunks) + len(gchunks) + 1)
        q = f"""SELECT ?grp ?film ?filmLabel ?date ?imdb ?tmdb ?ord WHERE {{
  VALUES ?grp {{ {" ".join("wd:" + g for g in chunk)} }}
  ?film p:P179 ?st . ?st ps:P179 ?grp . OPTIONAL {{ ?st pq:P1545 ?ord }}
  {_WD_FILM}
  {_FILM_SELECT}
}}"""
        rows = _sparql(q)
        for g in chunk:
            films_by_group[g] = _wd_films([r for r in rows if _qid(r["grp"]) == g])
    # sequels / prequels that aren't in any of those series
    in_groups = {f["qid"] for fs in films_by_group.values() for f in fs}
    loose = sorted({l["film"] for l in links if l["film"] not in in_groups and l["film"] not in owned_q})
    loose_films = {}
    for chunk in _batches(loose, 150):
        step("Looking up sequels and prequels", None, None)
        q = f"""SELECT ?film ?filmLabel ?date ?imdb ?tmdb WHERE {{
  VALUES ?film {{ {" ".join("wd:" + x for x in chunk)} }}
  {_WD_FILM}
  {_FILM_SELECT}
}}"""
        for f in _wd_films(_sparql(q)):
            loose_films[f["qid"]] = f
    cols = []
    for g, info in groups.items():
        rows = _film_rows(sorted(films_by_group.get(g) or [], key=_ord_key), have, today)
        for r in rows:
            if r["qid"] in owned_q:
                r["state"] = "have"
        n_have = sum(r["state"] == "have" for r in rows)
        if len(rows) < 2 or not n_have:
            continue
        cols.append({"key": g, "title": info["title"], "films": rows, "have": n_have,
                     "missing": sum(r["state"] == "missing" for r in rows), "total": len(rows)})
    # drop a series that's the same list as a bigger one (e.g. "trilogy" vs "film series")
    cols.sort(key=lambda c: -c["total"])
    seen, keep = [], []
    for c in cols:
        s = {r["qid"] for r in c["films"]}
        if any(s <= t for t in seen):
            continue
        seen.append(s)
        keep.append(c)
    seq = []
    shown = set()
    for l in links:
        f = loose_films.get(l["film"])
        if not f or f["qid"] in shown:
            continue
        r = _film_rows([f], have, today)[0]
        if r["state"] == "have":
            continue
        shown.add(f["qid"])
        seq.append({"rel": l["rel"], "of": owned_q.get(l["from"], ""), "film": r})
    seq.sort(key=lambda s: s["of"].lower())
    return {"at": time.time(), "collections": keep, "sequels": seq, "checked": len(ids),
            "movies": len(have["movies"]), "unmatched": len(have["movies"]) - len(ids)}


def _movie_missing_bg():
    try:
        res = _movie_missing_check()
        _json_save(MMISS_RESULT_PATH, res)
        with _MMISS_LOCK:
            _MMISS["error"] = ""
    except Exception as ex:
        print(f"[missing movies] check failed: {ex}")
        with _MMISS_LOCK:
            _MMISS["error"] = str(getattr(ex, "reason", "") or ex)
    finally:
        with _MMISS_LOCK:
            _MMISS.update(running=False, step="")


@app.get("/api/mmissing")
def api_mmissing():
    with _MMISS_LOCK:
        st = dict(_MMISS)
    return jsonify(status=st, result=_json_load(MMISS_RESULT_PATH, None), hidden=_json_load(MMISS_HIDE_PATH, []))


@app.post("/api/mmissing/run")
def api_mmissing_run():
    with _MMISS_LOCK:
        if not _MMISS["running"]:
            _MMISS.update(running=True, done=0, total=0, step="Reading your movie library", error="")
            threading.Thread(target=_movie_missing_bg, daemon=True).start()
    return api_mmissing()


@app.get("/api/mmissing/search")
def api_mmissing_search():
    """Who / what matches the text: directors, actors, film series and franchises."""
    text = (request.args.get("q") or "").strip()
    role = request.args.get("role") or ""
    if not text:
        abort(400, "Type a name to look for.")
    try:
        return jsonify(results=_wd_search(text, role))
    except urllib.error.URLError as ex:
        abort(502, f"Couldn't reach Wikidata, where the film lists come from ({getattr(ex, 'reason', ex)}).")


@app.get("/api/mmissing/list")
def api_mmissing_list():
    """Every film of one series / franchise / director / actor, and which of them you have."""
    qid = request.args.get("qid") or ""
    role = request.args.get("role") or ""
    if not _re.fullmatch(r"Q\d+", qid) or role not in _FILM_ROLES:
        abort(400, "Pick a result first.")
    try:
        films = _wd_list(qid, role)
        have = _movie_have()
    except urllib.error.URLError as ex:
        abort(502, f"Couldn't reach Wikidata, where the film lists come from ({getattr(ex, 'reason', ex)}).")
    rows = _film_rows(films, have, time.strftime("%Y-%m-%d"))
    return jsonify(films=rows, have=sum(r["state"] == "have" for r in rows),
                   missing=sum(r["state"] == "missing" for r in rows), soon=sum(r["state"] == "soon" for r in rows))


@app.post("/api/mmissing/hide")
def api_mmissing_hide():
    b = request.get_json(force=True) or {}
    k = b.get("key") or ""
    hidden = [h for h in _json_load(MMISS_HIDE_PATH, []) if h != k]
    if k and not b.get("unhide"):
        hidden.append(k)
    _json_save(MMISS_HIDE_PATH, hidden)
    return jsonify(hidden=hidden)


@app.post("/api/wantlist/mark")
def api_wantlist_mark():
    """Remember "I have this" (or "I don't") for a list title the automatic check got wrong."""
    b = request.get_json(force=True) or {}
    title = (b.get("title") or "").strip()
    if not title:
        abort(400, "No title")
    year = b.get("year")
    marks = _load_marks()
    k = _mark_key(title, year)
    if b.get("have") is None:
        marks.pop(k, None)
    else:
        marks[k] = bool(b.get("have"))
    tmp = WANTHAVE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(marks, f, indent=1)
    os.replace(tmp, WANTHAVE_PATH)
    return jsonify(ok=True)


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
    if not looks_like_torrent(data):
        abort(502, "Prowlarr didn't return a .torrent file (magnet-only results aren't supported).")
    name = torrent_name(data) or body.get("title") or "download"
    try:
        ok, msg = send_torrent(safe_local_name(name)[:150] + ".torrent", data, library)
    except Exception as ex:
        abort(502, f"Couldn't add the torrent through {client_name()} ({ex}). Nothing was sent.")
    if not ok:
        abort(409, msg)
    with AUTO_LOCK:
        items = load_auto()
        items.append({"id": uuid.uuid4().hex[:8], "name": name, "title": body.get("title", name),
                      "library": library, "folder": body.get("folder"), "dest": dest, "status": "downloading",
                      "added": time.time(), "job": None, "note": ""})
        save_auto(items)
    print(f"Grabbed: {name} -> auto-copy to {dest} when finished")
    return jsonify(ok=True, name=name, dest=dest)


@app.get("/api/auto")
def api_auto():
    with AUTO_LOCK:
        items = load_auto()
    torrents, _ = rutorrent_list()
    by_name = {t["name"]: t for t in (torrents or [])}
    for it in items:
        t = by_name.get(it["name"])
        it["pct"] = t["pct"] if t else None
        it["size"] = t["size"] if t else None
        it["down_rate"] = t["down_rate"] if t else 0
        job = JOBS.get(it.get("job") or "")
        if job:
            it["copy_pct"] = round(100.0 * job["bytes_done"] / job["bytes_total"], 1) if job["bytes_total"] else 0
            it["copy_current"] = job["current"]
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


def auto_step(it, by_name):
    """Move one auto-copy item forward, and always say in its note what it is waiting on."""
    if it["status"] == "copying":
        job = JOBS.get(it["job"])
        if job is None or job["status"] in ("done", "error"):
            it["status"] = "copied" if job and job["status"] == "done" else "error"
            it["note"] = ((job.get("plex_scan") or {}).get("msg") or job["log"][-1]) if job and job["log"] \
                else "Copy was interrupted (app restarted?)"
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
            if not waiting or UPDATE_PENDING["version"]:
                continue  # an update is waiting for the current copy: start new ones after the restart
            torrents, err = rutorrent_list()
            if torrents is None:
                continue
            by_name = {t["name"]: t for t in torrents}
            changed = False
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
                    for it in waiting:
                        if it["id"] in current and current[it["id"]]["status"] != "cancelled":
                            current[it["id"]] = it
                    save_auto(list(current.values()))
        except Exception as ex:
            print(f"[auto-copy] {ex}")


# --------------------------------------------------------------------------
# Self-update. Only replaces the app's own files; never config.json,
# autocopy.json, start.bat or the saved password.
# update_source in config.json is either "github:owner/repo" or a folder path
# (e.g. a shared folder like \\MAINPC\seedbox-picker).
# --------------------------------------------------------------------------

UPDATE_FILES = ["seedbox_picker.py", "requirements.txt", "README.md", "config.example.json", "VERSION",
                "update.bat", "stop.bat", "pix.svg"]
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
    """Returns (latest_version, fetch_files) where fetch_files() -> {name: bytes}."""
    src = (CFG.get("update_source") or "").strip()
    if not src:
        return None, None
    if src.startswith("github:"):
        repo = src.split(":", 1)[1].strip("/")
        branch = CFG.get("update_branch") or "main"
        vtxt = _http_get(f"https://raw.githubusercontent.com/{repo}/{branch}/VERSION").decode().strip()

        def fetch():
            # One file at a time from raw.githubusercontent.com (same host as the version check)
            files = {}
            for n in UPDATE_FILES:
                try:
                    files[n] = _http_get(f"https://raw.githubusercontent.com/{repo}/{branch}/{n}?v={vtxt}", 120)
                except urllib.error.HTTPError as ex:
                    if ex.code != 404:
                        raise
            return files
        return vtxt, fetch
    folder = src

    def fetch_dir():
        return {n: open(os.path.join(folder, n), "rb").read()
                for n in UPDATE_FILES if os.path.isfile(os.path.join(folder, n))}
    with open(os.path.join(folder, "VERSION"), "r", encoding="utf-8") as f:
        return f.read().strip(), fetch_dir


def apply_update(files):
    if "seedbox_picker.py" not in files or "VERSION" not in files:
        raise RuntimeError("Update package is incomplete; nothing was changed.")
    compile(files["seedbox_picker.py"], "seedbox_picker.py", "exec")  # refuse a broken download
    backup = os.path.join(APP_DIR, "previous_version")
    os.makedirs(backup, exist_ok=True)
    for name, data in files.items():
        target = os.path.join(APP_DIR, name)
        if os.path.exists(target):
            shutil.copy2(target, os.path.join(backup, name))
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


# --------------------------------------------------------------------------
# Running in the background (Windows): hidden, starts with Windows, restarts itself
# --------------------------------------------------------------------------

LOG_PATH = os.path.join(APP_DIR, "app.log")
IS_WINDOWS = os.name == "nt"


def is_hidden():
    return "--background" in sys.argv


def pythonw_path():
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def startup_vbs_path():
    return os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup",
                        "Seedbox Picker.vbs")


def install_autostart():
    """Start hidden with Windows (a small script in your Startup folder)."""
    vbs = ('Set sh = CreateObject("WScript.Shell")\r\n'
           f'sh.CurrentDirectory = "{APP_DIR}"\r\n'
           f'sh.Run """{pythonw_path()}"" ""{os.path.join(APP_DIR, "seedbox_picker.py")}"" --background", 0, False\r\n')
    path = startup_vbs_path()
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    if old != vbs:
        with open(path, "w", encoding="utf-8") as f:
            f.write(vbs)
    return path


def launch_background():
    import subprocess
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([pythonw_path(), os.path.join(APP_DIR, "seedbox_picker.py"), "--background"],
                     cwd=APP_DIR, creationflags=flags, close_fds=True)


def port_in_use(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def install_requirements():
    import subprocess
    try:
        subprocess.run([sys.executable if not sys.executable.lower().endswith("pythonw.exe")
                        else os.path.join(os.path.dirname(sys.executable), "python.exe"),
                        "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r",
                        os.path.join(APP_DIR, "requirements.txt")],
                       cwd=APP_DIR, timeout=600, creationflags=0x08000000 if IS_WINDOWS else 0)
    except Exception as ex:
        print(f"pip install failed: {ex}")


def restart_self():
    """After an update: install any new requirements, then start the new version."""
    if is_hidden():
        install_requirements()
        launch_background()
        os._exit(0)
    os._exit(RESTART_CODE)  # start.bat's loop restarts the console version


def startup_update():
    info_ = check_update()
    if info_.get("available"):
        print(f"Update found ({info_['current']} -> {info_['latest']}). Installing...")
        try:
            _, fetch = update_latest()
            apply_update(fetch())
            print("Updated. Restarting...")
            restart_self()
        except SystemExit:
            raise
        except Exception as ex:
            print(f"Update failed, carrying on with the current version: {ex}")
    elif info_.get("error"):
        print(f"Couldn't check for updates ({info_['error']}). Carrying on.")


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
    try:
        prowlarr_get(f"{url}/api/v1/system/status", key, timeout=5)
        return True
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
        key, port = _prowlarr_local()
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
            for _ in range(90):
                key, port = _prowlarr_local()
                if key:
                    break
                time.sleep(2)
            if not key:
                raise RuntimeError("Prowlarr installed but hasn't started yet. Restart the PC, then click this again.")
        url = f"http://127.0.0.1:{port}"
        st["step"] = "Connecting to Prowlarr..."
        for _ in range(45):
            if _prowlarr_alive(url, key):
                break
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


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#0b0e14"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Seedbox"><link rel="manifest" href="/manifest.json"><link rel="icon" href="/icon.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/icon.png">
<title>Seedbox → Plex</title>
<style>
:root{--bg:#0b0e14;--panel:#121722;--panel2:#171d2b;--line:#232b3d;--txt:#e8ecf4;--mut:#8b95a8;
 --seed:#7c5cff;--seed2:#4cc9f0;--plex:#e5a00d;--plex2:#ffcd57;--ok:#3ddc97;--warn:#ff9f43}
*{box-sizing:border-box}
body{margin:0;font-family:"Segoe UI",system-ui,sans-serif;color:var(--txt);min-height:100vh;
 background:radial-gradient(1200px 600px at 0% 0%,#1d1640 0%,transparent 60%),radial-gradient(1000px 600px at 100% 0%,#3a2a08 0%,transparent 55%),var(--bg)}
.top{position:relative;display:flex;align-items:center;justify-content:center;gap:14px;padding:18px 20px 6px}
.top h1{margin:0;font-size:22px;letter-spacing:.5px}
.top h1 .s{background:linear-gradient(90deg,var(--seed),var(--seed2));-webkit-background-clip:text;color:transparent}
.top h1 .p{background:linear-gradient(90deg,var(--plex),var(--plex2));-webkit-background-clip:text;color:transparent}
.sub{text-align:center;color:var(--mut);font-size:13px;margin-bottom:12px}
.wrap{display:grid;grid-template-columns:minmax(0,1.25fr) 150px minmax(0,1fr);gap:0;padding:0 18px 24px;align-items:start}
@media (max-width:1000px){.wrap{grid-template-columns:1fr}.mid{flex-direction:row!important;height:auto!important;padding:14px 0!important}.pipe{width:100%!important;height:10px!important}}
.pane{background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden;box-shadow:0 10px 40px rgba(0,0,0,.35)}
.pane.seed{border-top:3px solid var(--seed)}
.pane.act{border-top:3px solid #3b82f6}
.pane.find{border-top:3px solid var(--seed2)}
.pane.want{border-top:3px solid #2dd4bf}
.want .ph .ic{filter:drop-shadow(0 0 10px rgba(61,220,151,.5))}
.act .ph .ic{filter:drop-shadow(0 0 10px rgba(76,201,240,.55))}
.pane.act:not(.collapsed)>.body:empty{display:none}
.wl-in{display:flex;gap:8px}.wl-in input{flex:1;padding:10px 12px;border-radius:12px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-size:14px}
.wl-in select{background:#1a2030;color:var(--txt);border:1px solid var(--line);border-radius:12px;padding:0 8px}
#wtext{width:100%;padding:10px;border-radius:12px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-family:inherit}
.wsum{display:flex;align-items:center;gap:12px;margin:12px 0 8px;flex-wrap:wrap}
.wring{width:54px;height:54px;border-radius:50%;display:grid;place-items:center;font-weight:800;font-size:13px}
.wring span{width:44px;height:44px;border-radius:50%;background:var(--panel);display:grid;place-items:center}
.wtabs{display:flex;gap:6px}
.wlist{max-height:46vh;overflow:auto;border:1px solid var(--line);border-radius:12px}
.wi{display:grid;grid-template-columns:34px 1fr auto;gap:8px;align-items:center;padding:7px 10px;border-bottom:1px solid #1b2232;font-size:13px}
.wi .n{color:#4b5468;font-size:11px;text-align:right}.wi .y{color:var(--mut)}
.wi .cl{display:block;font-size:11px;color:var(--plex2);opacity:.8;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wi .wb{display:flex;gap:6px;align-items:center}.wi button.mk{background:transparent;border:1px solid #2c3550;color:var(--mut)}.wi button.mk:hover{background:var(--ok);color:#0b0e14;border-color:var(--ok)}
.wi.have{opacity:.55}
.pxbox{background:#151b29;border:1px solid #2c3550;border-radius:12px;padding:10px 12px}.pxbox .pxgo:disabled{opacity:.6;cursor:wait}
.pxwhy{margin-top:8px;font-size:12px}.pxwhy summary{cursor:pointer;color:var(--seed2)}.pxwhy .muted{margin-top:6px;line-height:1.45}
.pxstat a,#nosearch a{color:var(--seed2)}
.spin{display:inline-block;width:12px;height:12px;border:2px solid var(--seed2);border-right-color:transparent;border-radius:50%;animation:spin .8s linear infinite;vertical-align:-2px;margin-right:4px}.wi .ok{color:var(--ok);font-size:12px}
.wi button{background:#253047;color:var(--txt);border:0;border-radius:9px;padding:5px 10px;cursor:pointer;font-size:12px}.wi button:hover{background:var(--seed);color:#0b0e14}
.find .ph .ic{filter:drop-shadow(0 0 10px rgba(76,201,240,.6))}
.leftcol,.rightcol{display:flex;flex-direction:column;gap:14px;min-width:0}
.pane.xfer{border-top:3px solid var(--plex2)}.xfer .ph .ic{filter:drop-shadow(0 0 10px rgba(229,160,13,.5))}
.pane.plex{border-top:3px solid var(--plex)}
.ph{display:flex;align-items:center;gap:12px;padding:16px 18px;border-bottom:1px solid var(--line);background:var(--panel2)}
.ph .ic{font-size:30px;filter:drop-shadow(0 0 10px rgba(124,92,255,.6))}
.plex .ph .ic{filter:drop-shadow(0 0 10px rgba(229,160,13,.6))}
.ph h2{margin:0;font-size:18px}.ph .tag{font-size:12px;color:var(--mut)}
.plex>.ph{flex-wrap:wrap;row-gap:10px}.plex>.ph>div{flex:1 1 auto;min-width:0}.plex>.ph h2,.plex>.ph .tag{white-space:nowrap}
.plexctl{margin-left:auto;display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}.plexctl .plexpill{margin-left:0}.arpill .aric{font-size:14px;filter:grayscale(1);opacity:.5;transition:.2s}
.arpill.on .aric{filter:none;opacity:1}.arpill.on{border-color:rgba(61,220,151,.35)}.arpill.paused .plab{opacity:.55}
.plexpill{margin-left:auto;display:flex;align-items:center;gap:8px;padding:6px 8px 6px 12px;border-radius:999px;border:1px solid var(--line);background:#0f131c;font-size:12.5px;font-weight:600;cursor:default;white-space:nowrap}
.plexpill .pdot{width:10px;height:10px;border-radius:50%;background:#5b6475;flex:none}
.plexpill.ok .pdot{background:var(--ok);box-shadow:0 0 0 3px rgba(61,220,151,.18),0 0 10px rgba(61,220,151,.7)}
.plexpill.wait .pdot{background:var(--plex2);animation:pdot 1s ease-in-out infinite}
.plexpill.bad .pdot{background:#ff5d6c;box-shadow:0 0 10px rgba(255,93,108,.7);animation:pdot 1.4s ease-in-out infinite}
.plexpill.upd .pdot{background:var(--seed2)}
.plexpill.ok{border-color:rgba(61,220,151,.35)}.plexpill.bad{border-color:rgba(255,93,108,.45)}
@keyframes pdot{50%{opacity:.35}}
.psw{position:relative;width:38px;height:22px;flex:none;cursor:pointer}.psw input{opacity:0;width:0;height:0;position:absolute}
.psw span{position:absolute;inset:0;border-radius:999px;background:#2a3142;transition:.2s}
.psw span::after{content:"";position:absolute;left:3px;top:3px;width:16px;height:16px;border-radius:50%;background:#c9d1e0;transition:.2s}
.psw input:checked+span{background:var(--ok)}.psw input:checked+span::after{left:19px;background:#fff}
.psw input:disabled+span{opacity:.5;cursor:wait}.plexpill.nopow .psw{display:none}
@media (max-width:700px){.plexpill .plab{display:none}}
.ph .grow{flex:1}.ph .btn{white-space:nowrap}
.body{padding:14px 16px}
.btn{background:#253047;color:var(--txt);border:0;border-radius:10px;padding:8px 12px;font-size:13px;cursor:pointer}
.btn:hover{background:#2e3a56}
.muted{color:var(--mut);font-size:13px}
.warn{color:var(--warn)}.ok{color:var(--ok)}
/* drop zone */
#drop{border:2px dashed #3a3170;border-radius:14px;padding:14px;text-align:center;color:var(--mut);cursor:pointer;transition:.2s;margin-bottom:12px}
#drop:hover,#drop.over{border-color:var(--seed);color:var(--txt);background:rgba(124,92,255,.08);transform:scale(1.01)}
#drop b{color:var(--txt)}
/* downloading */
.dlh{font-size:13px;font-weight:600;margin:6px 0;color:var(--seed2)}
.tor{display:grid;grid-template-columns:110px 44px 1fr;gap:8px;align-items:center;font-size:13px;margin:5px 0}
.tor .nm{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bar{height:8px;background:#222a3b;border-radius:6px;overflow:hidden}
.bar>div{height:100%;border-radius:6px;background:linear-gradient(90deg,var(--seed),var(--seed2));transition:width .6s}
.plex .bar>div,.job .bar>div{background:linear-gradient(90deg,var(--plex),var(--plex2))}
.link{cursor:pointer;color:var(--seed2);font-size:12px}
/* browser */
.crumbs{font-size:13px;margin:12px 0 6px;color:var(--mut)}
.crumbs span{cursor:pointer;color:var(--seed2)}
.list{max-height:56vh;overflow:auto;border:1px solid var(--line);border-radius:12px;position:relative}
.list.loading #rows{opacity:.35;pointer-events:none;transition:opacity .15s}
.list.loading::after{content:"";position:absolute;top:46px;left:calc(50% - 13px);width:26px;height:26px;border:3px solid rgba(124,92,255,.25);border-top-color:#7c5cff;border-radius:50%;animation:lspin .7s linear infinite}
@keyframes lspin{to{transform:rotate(360deg)}}
.row{display:grid;grid-template-columns:30px minmax(0,1fr) 72px 84px 150px;gap:8px;align-items:center;padding:8px 10px;border-bottom:1px solid #1b2232;font-size:14px;transition:background .15s}
.row:hover{background:#161c2a}.row.sel{background:rgba(124,92,255,.14)}
.row .n{white-space:normal;overflow-wrap:anywhere;line-height:1.35}
.row .dir{cursor:pointer;color:#bfb2ff}
.row .sz{text-align:right;color:var(--mut);font-size:12px}
.row input{width:17px;height:17px;accent-color:var(--seed)}
.badge{font-size:11px;padding:2px 7px;border-radius:10px;margin-left:6px;background:#222a3b;color:var(--mut)}
.badge.done{background:rgba(61,220,151,.15);color:var(--ok)}
.badge.dl{background:rgba(76,201,240,.15);color:var(--seed2)}
/* middle */
.mid{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;height:70vh;padding:0 12px;position:sticky;top:10px}
.pipe{position:relative;width:10px;flex:1;max-height:260px;border-radius:10px;background:#1a2030;overflow:hidden}
.pipe::before{content:"";position:absolute;inset:0;background:linear-gradient(180deg,var(--seed),var(--plex));opacity:.25}
.pipe i{position:absolute;left:1px;width:8px;height:8px;border-radius:50%;background:#fff;box-shadow:0 0 10px #fff;opacity:0}
.flowing .pipe i{animation:drip 1.4s linear infinite}
#mid.cp .pipe:last-of-type i{animation-delay:.45s}
.pipe i:nth-child(2){animation-delay:.35s!important}.pipe i:nth-child(3){animation-delay:.7s!important}.pipe i:nth-child(4){animation-delay:1.05s!important}
@keyframes drip{0%{top:-10px;opacity:0;background:var(--seed2)}15%{opacity:1}85%{opacity:1}100%{top:100%;opacity:0;background:var(--plex2)}}
@media (max-width:1000px){.pipe{max-height:none}.flowing .pipe i{animation:dripx 1.4s linear infinite}@keyframes dripx{0%{left:-10px;top:1px;opacity:0}15%{opacity:1}100%{left:100%;top:1px;opacity:0}}}
#go{width:130px;height:130px;border-radius:50%;border:0;cursor:pointer;color:#111;font-weight:800;font-size:15px;
 background:conic-gradient(from 200deg,var(--seed),var(--seed2),var(--plex2),var(--plex),var(--seed));box-shadow:0 0 0 6px #0b0e14,0 0 30px rgba(229,160,13,.35);transition:.2s;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px}
#go .inner{background:#0f131c;color:var(--txt);width:112px;height:112px;border-radius:50%;display:flex;flex-direction:column;align-items:center;justify-content:center}
#go .arrow{font-size:34px;line-height:1;background:linear-gradient(90deg,var(--seed2),var(--plex2));-webkit-background-clip:text;color:transparent}
#go small{color:var(--mut);font-weight:500;font-size:11px}
#go:not(:disabled):hover{transform:scale(1.07);box-shadow:0 0 0 6px #0b0e14,0 0 45px rgba(229,160,13,.6)}
#go:disabled{filter:grayscale(.8) brightness(.6);cursor:default}
#go.pulse{animation:pulse 1.6s ease-in-out infinite}
/* hub: what's moving right now */
#go{position:relative}
#go::before{content:"";position:absolute;inset:-9px;border-radius:50%;opacity:0;transition:opacity .4s;z-index:-1;
 background:conic-gradient(from 0deg,transparent 0 55%,var(--hub1,#4cc9f0) 75%,var(--hub2,#7c5cff) 90%,transparent);filter:blur(2px)}
#mid.dl #go::before,#mid.cp #go::before{opacity:1;animation:spin 1.4s linear infinite}
#mid.cp{--hub1:#ffcd57;--hub2:#e5a00d}
#mid.cp #go::before{animation-duration:.9s}
@keyframes spin{to{transform:rotate(360deg)}}
#mid.dl #go:disabled,#mid.cp #go:disabled{filter:none}
#go.talk #gocount{font-size:12.5px;line-height:1.15;max-width:92px;text-align:center;font-weight:700}
#go.talk small{font-size:15px;font-weight:800;color:var(--txt)}
#mid.dl #go.talk #gocount{color:var(--seed2)}#mid.cp #go.talk #gocount{color:var(--plex2)}#mid.dl #go:disabled .inner,#mid.cp #go:disabled .inner{opacity:.75}
#mid.dl .pipe:first-child i,#mid.cp .pipe i{animation:drip 1.6s linear infinite}
#mid.dl .pipe:first-child i{background:var(--seed2);box-shadow:0 0 10px var(--seed2)}
#mid.cp .pipe i{animation-duration:.9s}
.pipe i:nth-child(5){animation-delay:1.3s!important}.pipe i:nth-child(6){animation-delay:.2s!important;left:2px}
#mid.dl .pipe:first-child::before{opacity:.5;background:linear-gradient(180deg,transparent,var(--seed2))}
#mid.cp .pipe::before{opacity:.55;background:linear-gradient(180deg,var(--seed),var(--plex2))}
#hubmsg{font-size:12px;text-align:center;color:var(--mut);min-height:30px;max-width:150px;line-height:1.35;overflow-wrap:anywhere}
#hubmsg b{display:block;font-size:13px}
#mid.dl #hubmsg b{color:var(--seed2)}#mid.cp #hubmsg b{color:var(--plex2)}
#hubmsg .bar{height:5px;margin-top:5px}
#mid.cp #hubmsg .bar>div{background:linear-gradient(90deg,var(--plex),var(--plex2))}
@keyframes pulse{50%{box-shadow:0 0 0 6px #0b0e14,0 0 55px rgba(124,92,255,.8)}}
/* plex side */
.libs{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px;margin-bottom:12px}
.lib{background:#1a2030;border:2px solid transparent;border-radius:12px;padding:10px;text-align:center;cursor:pointer;transition:.15s}
.lib:hover{border-color:#5a4613}.lib.on{border-color:var(--plex);background:rgba(229,160,13,.1)}
.lib .e{font-size:26px}.lib .t{font-size:13px;margin-top:2px}
.lbl{font-size:12px;text-transform:uppercase;letter-spacing:1px;color:var(--mut);margin:12px 0 6px}
.drive{display:grid;grid-template-columns:22px 1fr;gap:8px;align-items:center;background:#1a2030;border:2px solid transparent;border-radius:12px;padding:9px 11px;margin:6px 0;cursor:pointer;transition:.15s}
.drive.on{border-color:var(--plex)}.drive.off{opacity:.4;cursor:not-allowed}
.drive .p{font-size:14px;font-family:Consolas,monospace}
.drive .f{font-size:12px;color:var(--mut);margin-top:3px}
.drive .bar{margin-top:5px;height:6px}
.drive input{accent-color:var(--plex)}
.subgrid{display:grid;grid-template-columns:1fr 150px;gap:8px}
.combo{position:relative}.combo #show{width:100%;padding-right:34px}
.ddbtn{position:absolute;right:4px;top:50%;transform:translateY(-50%);background:none;border:0;color:var(--mut);font-size:14px;cursor:pointer;padding:6px 8px}
.dd{display:none;position:fixed;z-index:60;max-height:340px;overflow:auto;background:#161c2b;border:1px solid #2c3550;border-radius:12px;box-shadow:0 18px 40px rgba(0,0,0,.5);padding:5px}
.dd.show{display:block}
.dd .it{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:9px;cursor:pointer;font-size:14px}
.dd .it:hover,.dd .it.kb{background:#232b40}
.dd .it .car{width:16px;color:var(--mut);transition:transform .15s;flex:0 0 auto;text-align:center}
.dd .it.open .car{transform:rotate(90deg);color:var(--plex2)}
.dd .it .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dd .it .ct{font-size:11px;color:var(--mut)}
.dd .se{padding-left:34px;font-size:13.5px}
.dd .se.on{color:var(--plex2)}
.dd .new{color:var(--plex2);font-weight:600}
.dd .lbl2{font-size:11px;color:var(--mut);padding:6px 10px 2px;text-transform:uppercase;letter-spacing:.8px}.subgrid.nos{grid-template-columns:1fr}.subgrid.nos #season{display:none}
.psearch{position:relative;display:flex;gap:6px;align-items:center}
.psearch .psi{position:absolute;left:11px;font-size:13px;opacity:.7;pointer-events:none}
.psbox{position:relative;flex:1;display:flex}
#psq{flex:1;padding:9px 34px 9px 32px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-size:14px}
#psq:focus{outline:none;border-color:var(--plex)}
.psx{position:absolute;right:6px;top:50%;transform:translateY(-50%);display:none;width:24px;height:24px;border:0;border-radius:50%;background:#2a3245;color:var(--txt);cursor:pointer;font-size:12px;line-height:24px;padding:0}.psx:hover{background:var(--plex);color:#111}
#psq:not(:placeholder-shown)+.psx{display:block}
.psre{background:#1a2030;border:1px solid var(--line);color:var(--mut);border-radius:10px;padding:7px 11px;cursor:pointer;font-size:15px}.psre:hover{color:var(--plex2)}
#psres{max-height:44vh;overflow:auto;margin-top:6px}#psres:empty{display:none}
.psg{background:#1a2030;border-radius:12px;padding:9px 11px;margin:6px 0}
.psg .pt{display:flex;align-items:center;gap:8px;font-weight:600;font-size:14px}
.psg .pt .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.psg .pl{font-size:11px;color:var(--mut);background:#222a3b;border-radius:10px;padding:2px 8px;white-space:nowrap}
.psg .split{color:#0b0e14;background:var(--warn)}
.psp{margin-top:7px;padding:7px 9px;border-radius:9px;background:#141a27;cursor:pointer;border:1px solid transparent;transition:.15s}
.psp:hover{border-color:var(--plex)}
.psp .pp{font-family:Consolas,monospace;font-size:12.5px;display:flex;gap:8px;align-items:center}
.psp .pp .w{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.psp .pp .c{font-family:"Segoe UI",sans-serif;font-size:11px;color:var(--mut);white-space:nowrap}
.psp .use{font-family:"Segoe UI",sans-serif;font-size:11px;color:var(--plex2);white-space:nowrap}
.psp .ss{display:flex;flex-wrap:wrap;gap:5px;margin-top:6px}
.psp .ss span{font-size:11.5px;padding:3px 8px;border-radius:8px;background:#222a3b;color:var(--txt);cursor:pointer}
.psp .ss span:hover{background:var(--plex);color:#0b0e14}.psp .ss span i{font-style:normal;color:var(--mut);margin-left:4px}.psp .ss span:hover i{color:#3a2a00}
/* missing episodes */
.missbtn{margin-top:8px;width:100%;display:flex;align-items:center;gap:8px;justify-content:center;background:#1a2030;border:1px dashed #3a4560;color:var(--txt);border-radius:10px;padding:8px 12px;cursor:pointer;font-size:13px}.missbtn:hover{border-color:var(--plex);color:var(--plex2)}
.psmiss{margin-left:auto;font-size:11px;background:#222a3b;border:0;color:var(--plex2);border-radius:999px;padding:2px 9px;cursor:pointer;white-space:nowrap}.psmiss:hover{background:#2d374d}
#mmodal .card{width:min(880px,95vw);max-height:88vh;display:flex;flex-direction:column}
.mpick{display:flex;gap:8px;align-items:center;margin-top:10px}.mpick input{flex:1;padding:8px 11px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-size:13.5px}.mpick input:focus{outline:none;border-color:var(--plex)}
#mbody{overflow:auto;flex:1;min-height:120px;margin-top:10px;padding-right:4px}
.mhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.mhead h3{margin:0;flex:1}
.mprog{height:6px;background:#222a3b;border-radius:4px;overflow:hidden;margin:8px 0 4px}.mprog>i{display:block;height:100%;background:linear-gradient(90deg,var(--plex),var(--plex2));transition:width .4s}
.msum{display:flex;gap:8px;flex-wrap:wrap;margin:4px 0 10px}.msum span{background:#1a2030;border:1px solid var(--line);border-radius:999px;padding:4px 11px;font-size:12.5px}
.msum b{color:var(--txt)}.msum .w b{color:var(--warn)}.msum .g b{color:var(--ok)}
.mctl{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:10px;font-size:12.5px;color:var(--mut)}
.mctl input[type=search]{flex:1;min-width:160px;padding:7px 10px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)}
.mctl select{padding:6px 8px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)}
.msh{border:1px solid var(--line);border-radius:12px;margin:0 0 8px;background:var(--panel2)}
.msh>summary{list-style:none;display:grid;grid-template-columns:1fr auto 110px auto;gap:10px;align-items:center;padding:9px 12px;cursor:pointer}
.msh>summary::-webkit-details-marker{display:none}
.msh .mt{font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.msh .mt small{color:var(--mut);font-weight:400}
.mstat{font-size:11px;color:var(--mut)}.mstat.run{color:var(--ok)}
.mbar{height:6px;background:#2a1f12;border-radius:4px;overflow:hidden}.mbar>i{display:block;height:100%;background:var(--ok)}
.mcount{font-size:12px;font-weight:700;color:var(--warn);white-space:nowrap;min-width:84px;text-align:right}
.msb{padding:2px 12px 10px}
.mse{display:grid;grid-template-columns:44px 64px 1fr auto;gap:8px;align-items:center;padding:6px 0;border-top:1px solid #1e2534;font-size:13px}
.mse b{color:var(--plex2)}.mse .of{color:var(--mut);font-size:12px}
.mse.none .chips{color:var(--warn);font-size:12.5px}
.chips{display:flex;flex-wrap:wrap;gap:5px}
.mep{background:rgba(255,159,67,.13);color:var(--warn);border:1px solid rgba(255,159,67,.3);border-radius:8px;padding:2px 8px;font-size:12px;cursor:pointer}.mep:hover{background:rgba(255,159,67,.28)}
.mfoot{display:flex;gap:12px;flex-wrap:wrap;align-items:center;font-size:12px;color:var(--mut);padding-top:6px;border-top:1px solid #1e2534}
.mfoot a{color:var(--seed2)}.mfoot .lnk{background:none;border:0;color:var(--mut);cursor:pointer;text-decoration:underline;font-size:12px;padding:0}
.mmore{margin:10px 0 4px;font-size:13px}.mmore summary{cursor:pointer;color:var(--mut)}.mmore .lst{color:var(--mut);font-size:12.5px;margin:6px 0 0 4px;line-height:1.6}
.mempty{text-align:center;padding:26px 10px;color:var(--mut)}.mempty b{display:block;font-size:16px;color:var(--txt);margin-bottom:6px}
/* missing movies */
.missrow{display:flex;gap:8px;margin-top:8px}.missrow .missbtn{margin-top:0;flex:1}
#fmodal .card{width:min(880px,95vw);max-height:88vh;display:flex;flex-direction:column}
#fbody{overflow:auto;flex:1;min-height:120px;margin-top:10px;padding-right:4px}
.frole{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.frole button{background:#1a2030;border:1px solid var(--line);color:var(--mut);border-radius:999px;padding:4px 12px;font-size:12.5px;cursor:pointer}
.frole button.on{background:var(--plex);border-color:var(--plex);color:#0b0e14;font-weight:700}
.fcand{display:flex;align-items:center;gap:10px;padding:9px 12px;border:1px solid var(--line);border-radius:12px;margin:0 0 8px;background:var(--panel2)}
.fcand .nm{font-weight:700}.fcand .ds{color:var(--mut);font-size:12.5px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fcand .rl{display:flex;gap:5px;flex-wrap:wrap;justify-content:flex-end}
.ffilm{display:grid;grid-template-columns:30px 48px 1fr auto auto;gap:8px;align-items:center;padding:6px 0;border-top:1px solid #1e2534;font-size:13px}
.ffilm .no{color:var(--mut);font-size:11.5px;text-align:right}.ffilm .yr{color:var(--mut);font-size:12px}
.ffilm .tt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.ffilm.have .tt{color:var(--mut)}
.fst{font-size:11.5px;border-radius:8px;padding:2px 8px;white-space:nowrap}
.fst.have{color:var(--ok);background:rgba(61,220,151,.1)}.fst.missing{color:var(--warn);background:rgba(255,159,67,.13)}.fst.soon{color:var(--seed2);background:rgba(76,201,240,.1)}
.fhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px}.fhead h4{margin:0;font-size:16px}
.fhead .mbar{width:140px}.fhead .lnk{background:none;border:0;color:var(--seed2);cursor:pointer;text-decoration:underline;font-size:12.5px;padding:0}
.ftabs{display:flex;gap:6px;margin-bottom:6px}.ftabs button{background:#1a2030;border:1px solid var(--line);color:var(--mut);border-radius:8px;padding:3px 10px;font-size:12px;cursor:pointer}.ftabs button.on{color:var(--txt);border-color:var(--plex)}
.fseq{display:grid;grid-template-columns:1fr auto auto;gap:8px;align-items:center;padding:7px 12px;border:1px solid var(--line);border-radius:12px;margin:0 0 6px;background:var(--panel2);font-size:13px}
.fseq .of{color:var(--mut);font-size:12px}
.fsec{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut);margin:14px 2px 8px}
.psnote{font-size:12px;color:var(--mut);margin:6px 2px}.psnote .new{color:var(--warn)}
.subhint{font-size:12px;color:var(--mut);margin-top:6px;min-height:15px}.subhint .new{color:var(--warn)}.subhint .hit{color:var(--ok)}
#show,#season{width:100%;padding:9px 11px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-size:14px}
.dest{margin-top:12px;padding:10px 12px;border-radius:12px;background:rgba(229,160,13,.08);border:1px dashed #6b5418;font-family:Consolas,monospace;font-size:13px;word-break:break-all}
.dest b{font-family:"Segoe UI",sans-serif;color:var(--plex2)}
.job{background:#1a2030;border-radius:12px;padding:10px 12px;margin:8px 0;font-size:13px}
.job .h{display:flex;justify-content:space-between;gap:8px}
.job .jname{font-weight:700;font-size:14px;color:#e8ecf4;margin:6px 0 2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.job .jmore summary{cursor:pointer;font-size:12px}.job .jmore ul{margin:4px 0 2px 18px;padding:0;font-size:12px;color:#c9d1e0;max-height:110px;overflow:auto}.job .jmore li{overflow-wrap:anywhere}
.job .pscan{margin:6px 0 2px;padding:5px 8px;border-radius:8px;font-size:12px;line-height:1.35}.job .pscan.ok{background:#16301f;color:#9be3b0}.job .pscan.bad{background:#3a1f1f;color:#ffb4a8}.job .pscan.wait{background:#23293a;color:#c9d1e0}.job .pscan .btn.mini{padding:1px 8px;font-size:11px;margin-left:6px}
.job pre{white-space:pre-wrap;font-size:11px;color:#a9b3c6;margin:6px 0 0;max-height:110px;overflow:auto}
.st-running{color:var(--plex2)}.st-done{color:var(--ok)}.st-error{color:var(--warn)}
/* search */
.search{display:flex;gap:8px;margin-bottom:10px}
.search input{flex:1;padding:11px 14px;border-radius:12px;border:1px solid #3a3170;background:#0f131c;color:var(--txt);font-size:15px}
.search input:focus{outline:none;border-color:var(--seed);box-shadow:0 0 0 3px rgba(124,92,255,.25)}
.search select{background:#1a2030;color:var(--txt);border:1px solid var(--line);border-radius:12px;padding:0 10px}
.sbtn{background:linear-gradient(90deg,var(--seed),var(--seed2));color:#0b0e14;font-weight:700;border:0;border-radius:12px;padding:0 16px;cursor:pointer}
#sres{max-height:46vh;overflow:auto;margin-bottom:12px}
.res{display:grid;grid-template-columns:1fr 70px 62px 74px 184px;gap:10px;align-items:center;padding:8px 10px;border-bottom:1px solid #1b2232;font-size:13px}
.res:hover{background:#161c2a}
.res .t{overflow:hidden}.res .t div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.res .t>div:first-child{white-space:normal;overflow-wrap:anywhere;line-height:1.35}
.res .meta{font-size:11px;color:var(--mut)}
.res .seed{color:var(--ok);font-weight:600;text-align:right;min-width:48px}
.res .sz{color:var(--mut);text-align:right;min-width:66px}
.get{background:linear-gradient(90deg,var(--plex),var(--plex2));color:#1a1203;border:0;border-radius:9px;padding:6px 0;font-weight:700;cursor:pointer}
.get:disabled{filter:grayscale(1);opacity:.5}
.ix{font-size:10px;padding:1px 6px;border-radius:6px;background:#222a3b;margin-right:4px}
.auto{background:#1a2030;border-radius:12px;padding:9px 12px;margin:6px 0;font-size:13px;display:grid;grid-template-columns:1fr auto;gap:4px 10px}
.auto .n{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.auto .d{grid-column:1/3;font-family:Consolas,monospace;font-size:11px;color:var(--mut);word-break:break-all}
#upd{display:none;position:fixed;left:16px;top:14px;z-index:8;background:linear-gradient(90deg,var(--seed),var(--seed2),var(--plex2),var(--plex));background-size:300% 100%;color:#0b0e14;font-weight:800;font-size:14px;border:0;border-radius:999px;padding:10px 18px;cursor:pointer;box-shadow:0 0 0 3px rgba(255,205,87,.25),0 8px 30px rgba(0,0,0,.5);animation:updglow 2.2s ease-in-out infinite,updslide 6s linear infinite}
#upd:hover{transform:scale(1.05)}
@keyframes updglow{50%{box-shadow:0 0 0 6px rgba(255,205,87,.35),0 0 30px rgba(229,160,13,.6)}}
@keyframes updslide{to{background-position:300% 0}}
/* collapsible sections */
.tog{background:none;border:0;color:var(--mut);font-size:16px;cursor:pointer;padding:4px 8px;border-radius:8px;transition:transform .2s}
.tog:hover{color:var(--txt);background:#253047}
.collapsed .tog{transform:rotate(-90deg)}
.crowd .ct{font-weight:700}.crowd b{color:var(--seed2)}
.crow{display:grid;grid-template-columns:auto 1fr auto auto auto;gap:10px;align-items:center;padding:6px 0;border-top:1px solid rgba(255,255,255,.05);font-size:13px}
.crow:first-of-type{border-top:0}
.crow .who{font-size:11px;font-weight:700;padding:2px 7px;border-radius:999px;background:rgba(124,92,255,.22);color:#cfc3ff;max-width:90px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.crow .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.crow .ok{color:#3ddc97;font-size:12px}.crow .dlp{color:var(--seed2);font-size:12px}
.btn.sm{padding:3px 10px;font-size:12px}
.crow{grid-template-columns:76px 92px minmax(0,1fr) auto auto}.crow .who{max-width:76px}.crow .who,.crow .kind{justify-self:start}
.hvb{display:inline-block;font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;background:rgba(229,160,13,.18);color:#ffd27a;white-space:nowrap}
.rget{display:flex;flex-wrap:wrap;gap:6px;align-items:center;justify-content:flex-end;min-width:0}.rget .get{flex:0 0 64px;width:64px}
button.get.dim{opacity:.45;filter:saturate(.4)}
.dd .it.editing{display:flex;gap:8px;align-items:center;cursor:default}.dd .it.editing .nm{flex:0 0 auto;width:auto}.dd .ddnew{flex:1;min-width:0;background:rgba(0,0,0,.3);border:1px solid #e5a00d;border-radius:8px;color:inherit;padding:5px 9px;font-size:13px;outline:none}
.dd .ddhint{margin-left:auto;font-size:11px}
.btn.cget.dim{opacity:.45;filter:saturate(.4)}.row .rx{display:flex;gap:6px;align-items:center;justify-content:flex-end}.row .rx .badge{white-space:nowrap}.rowget{vertical-align:middle}.badge.inplex{background:rgba(229,160,13,.16);color:#ffd27a}.inp{color:#ffd27a!important}
.crow .nm{white-space:normal!important;overflow-wrap:anywhere;line-height:1.35}.crow .cmeta{display:block;font-size:11px}
.cbtns{display:flex;gap:6px}.btn.cget{background:linear-gradient(135deg,#f5b82e,#e5a00d);color:#1a1205;font-weight:700;border:0}
.cap{margin:12px 0 4px;border:1px solid var(--line);border-radius:16px;padding:12px 16px;background:linear-gradient(135deg,rgba(124,92,255,.08),rgba(76,201,240,.05));transition:border-color .2s,box-shadow .2s}
.cap:hover{border-color:rgba(124,92,255,.45)}.cap[open]{box-shadow:0 6px 24px rgba(0,0,0,.25)}
.cap>summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:6px;font-size:14px;padding:2px 0}.cap>summary::-webkit-details-marker{display:none}
.cap>summary::before{content:"▸";color:var(--mut);font-size:13px;width:14px;transition:transform .2s}.cap[open]>summary::before{transform:rotate(90deg)}
.cap>summary .ct{font-weight:800;font-size:16px}
.mineRec{background:linear-gradient(135deg,rgba(229,160,13,.07),rgba(124,92,255,.04))}.mineRec:hover{border-color:rgba(229,160,13,.4)}
.crow.mine{grid-template-columns:86px minmax(0,1fr) 62px auto}.rech{margin-top:4px}
.cchips{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0 4px}.cchip{background:rgba(255,255,255,.05);border:1px solid var(--line);color:var(--txt,#ddd);border-radius:999px;padding:3px 10px;font-size:12px;cursor:pointer}
.crowdq{margin-left:auto;min-width:140px;flex:0 1 220px;background:rgba(0,0,0,.25);border:1px solid var(--line);border-radius:999px;color:inherit;padding:4px 12px;font-size:12px;outline:none}
.crowdq:focus{border-color:#7c5cff}
.cchip span{color:var(--mut);margin-left:2px}.cchip.on{background:rgba(124,92,255,.25);border-color:#7c5cff;color:#fff}
.crow .kind{font-size:11px;padding:2px 7px;border-radius:999px;white-space:nowrap}
.kind.ktv{background:rgba(76,201,240,.18);color:#9fe3ff}.kind.kmv{background:rgba(229,160,13,.18);color:#ffd27a}
.kind.kan{background:rgba(255,105,180,.16);color:#ffb3da}.kind.kmu{background:rgba(61,220,151,.16);color:#9ff0c9}.kind.kot{background:rgba(255,255,255,.08);color:var(--mut)}
.crowdx{margin-left:auto;color:var(--mut);padding:0 6px;border-radius:6px;cursor:pointer}.crowdx:hover{background:rgba(255,255,255,.08)}
.pane.collapsed>.body{display:none}.pane.collapsed>.ph{border-bottom:0}
.ph .mv{display:flex;align-items:center;gap:2px;margin-left:auto;opacity:.55;transition:opacity .2s}
.ph:hover .mv,.ph .mv:focus-within{opacity:1}
.ph .grow+.btn+.mv,.ph .grow~.mv{margin-left:6px}
.mv button,.mv .grip{background:none;border:0;color:var(--mut);font-size:14px;line-height:1;padding:6px 7px;border-radius:8px;cursor:pointer}
.mv .grip{cursor:grab;font-size:17px;touch-action:none}
.mv button:hover,.mv .grip:hover{background:rgba(255,255,255,.08);color:var(--txt,#fff)}
.mv button:disabled{opacity:.25;cursor:default;background:none}
.leftcol>section.dragging{opacity:.45;outline:2px dashed rgba(124,92,255,.7);outline-offset:-2px}
.leftcol>section.dropbefore{box-shadow:0 -4px 0 0 #7c5cff}
.leftcol>section.dropafter{box-shadow:0 4px 0 0 #7c5cff}
.leftcol>section.moved{animation:movedflash .6s ease}
@keyframes movedflash{0%{transform:scale(.985);filter:brightness(1.35)}100%{transform:none;filter:none}}
.pane>.ph{cursor:pointer}
#now.collapsed #nowbody{display:none}
#now .nh{cursor:pointer}
/* discover */
.disc{margin-bottom:12px}
.dh{display:flex;align-items:baseline;gap:8px;margin:2px 0 10px}.dh b{font-size:16px}
.dh .hl{background:linear-gradient(90deg,var(--seed2),var(--plex2));-webkit-background-clip:text;color:transparent;font-weight:800}
.cats{display:flex;gap:8px;overflow-x:auto;padding:2px 2px 8px}
.cat{flex:0 0 auto;display:flex;flex-direction:column;align-items:center;gap:4px;background:none;border:0;color:var(--mut);cursor:pointer;font-size:12px;min-width:62px}
.cat .o{width:46px;height:46px;border-radius:14px;display:grid;place-items:center;font-size:22px;background:#1a2030;border:1px solid var(--line);transition:.2s}
.cat:hover .o{transform:translateY(-2px);border-color:var(--seed)}
.cat.on{color:var(--txt);font-weight:600}.cat.on .o{background:linear-gradient(135deg,var(--seed),var(--plex));border-color:transparent;box-shadow:0 6px 20px rgba(124,92,255,.35);transform:rotate(-4deg)}
.range{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:4px 0 6px}
.pills{display:flex;background:#0f131c;border:1px solid var(--line);border-radius:999px;padding:3px}
.pills button{background:none;border:0;color:var(--mut);padding:5px 11px;border-radius:999px;cursor:pointer;font-size:12px}
.pills button.on{background:#2a2350;color:var(--txt);box-shadow:inset 0 0 0 1px var(--seed)}
.res .grab{color:var(--seed2);text-align:right;min-width:44px;font-size:12px}
.rank{font-weight:800;color:#4b5468;width:22px;text-align:right;font-size:13px}
.res.ranked{grid-template-columns:22px 1fr 70px 62px 74px 184px}
.reshead{display:grid;grid-template-columns:1fr 70px 62px 74px 184px;gap:10px;padding:4px 10px;font-size:11px;color:var(--mut);border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--panel);z-index:1}
.reshead.ranked{grid-template-columns:22px 1fr 70px 62px 74px 184px}
.reshead span{cursor:pointer;text-align:right;user-select:none;white-space:nowrap}.reshead span:hover{color:var(--txt)}.reshead span.on{color:var(--seed2);font-weight:700}
.reshead span.l{text-align:left;cursor:default}
.res .age{font-size:11px;color:var(--mut)}
/* phones */
@media (max-width:640px){
 .top{padding:12px 12px 4px;justify-content:flex-start}.top h1{font-size:17px}
 .top>.btn{right:10px!important;top:9px!important;padding:6px 9px}
 .sub{display:none}
 #now{margin:4px 8px 10px!important}#nowcards,#fincards{grid-template-columns:minmax(0,1fr)!important}.steps{grid-template-columns:minmax(0,1fr) 14px minmax(0,1fr) 14px minmax(0,1fr)!important}
 .nc .tt{font-size:13px}.step{font-size:11px;padding:5px 4px}
 .wrap{padding:0 8px 18px}.body{padding:10px}.ph{padding:10px 12px}.ph .ic{font-size:24px}.ph .tag{display:none}
 .dh{flex-wrap:wrap}.dh #dsub{font-size:12px}
 .pills{overflow-x:auto;max-width:100%}.pills button{white-space:nowrap;padding:6px 10px}
 .cat{min-width:54px}.cat .o{width:42px;height:42px;font-size:20px}
 .search{flex-wrap:wrap}.search .qbox{flex:1 1 100%}.search select{flex:1;height:40px}.search .sbtn{flex:1;height:40px}
 .res,.res.ranked{grid-template-columns:1fr auto auto;gap:8px;padding:9px 6px}
 .res .sz,.res .grab,.res .rank{display:none}
 .reshead,.reshead.ranked{grid-template-columns:1fr 70px 58px}.reshead span:not(.l):not(:last-child){display:none}.reshead.ranked span.l:first-child{display:none}
 .reshead span[onclick*=seeders]{display:block!important}
 .get{padding:9px 0}
 .row,.sorthead{grid-template-columns:28px minmax(0,1fr) 60px 120px}.row .dt,.sorthead span:nth-child(4){display:none}
 #upd{left:8px;top:auto;bottom:12px;font-size:13px;padding:9px 14px}
 .mid{padding:8px 0!important}#go{width:110px;height:110px}#go .inner{width:94px;height:94px}
 .ver{display:none}
}
/* quality badges */
.qb{display:inline-flex;gap:3px;margin-right:6px;vertical-align:1px}
.qb i{font-style:normal;font-size:9.5px;font-weight:700;letter-spacing:.4px;padding:1px 5px;border-radius:5px;border:1px solid;line-height:13px}
.qb .k4{color:var(--plex2);border-color:rgba(255,205,87,.55);background:rgba(229,160,13,.1)}
.qb .hd{color:var(--seed2);border-color:rgba(76,201,240,.45)}
.qb .hd7,.qb .sd{color:var(--mut);border-color:#3a4256}
.qb .fx{color:#d9b8ff;border-color:rgba(124,92,255,.5)}
.qb .rx{color:var(--ok);border-color:rgba(61,220,151,.4)}
/* search clear */
.qbox{position:relative;flex:1;display:flex}
.qbox input{padding-right:38px!important}
#qclear{position:absolute;right:8px;top:50%;transform:translateY(-50%);width:26px;height:26px;border-radius:50%;border:0;background:#253047;color:var(--txt);cursor:pointer;display:none;font-size:13px}
#qclear:hover{background:var(--warn);color:#111}
.ver{position:fixed;left:12px;bottom:10px;z-index:30;font-size:11.5px;font-weight:600;color:#c9d2e3;background:rgba(16,20,30,.92);border:1px solid #2c3550;border-radius:999px;padding:4px 11px;box-shadow:0 4px 14px rgba(0,0,0,.4);backdrop-filter:blur(6px);letter-spacing:.2px}
.row .dt{text-align:right;color:var(--mut);font-size:12px}
.sorthead{display:grid;grid-template-columns:30px minmax(0,1fr) 72px 84px 150px;gap:8px;padding:6px 10px;font-size:12px;color:var(--mut);border-bottom:1px solid var(--line);background:#141a26;position:sticky;top:0;z-index:1}
.sorthead span{cursor:pointer;user-select:none}.sorthead span:hover{color:var(--txt)}
.sorthead span.on{color:var(--seed2);font-weight:600}
.sorthead .r{text-align:right}
#now{margin:0 18px 16px;display:none;position:sticky;top:0;z-index:7;padding:8px 10px 10px;border-radius:0 0 16px 16px;
 background:rgba(11,14,20,.88);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);box-shadow:0 10px 30px rgba(0,0,0,.35)}
#nowbody{max-height:42vh;overflow:auto}
#now .bolt{display:inline-block}
#now.live .bolt{animation:boltz 1.1s ease-in-out infinite;filter:drop-shadow(0 0 6px #ffcd57)}
@keyframes boltz{0%,100%{transform:scale(1) rotate(0)}30%{transform:scale(1.35) rotate(-12deg)}60%{transform:scale(.95) rotate(8deg)}}
#nowmini{margin-left:auto;display:none;align-items:center;gap:8px;font-size:13px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:55%}
#now.live #nowmini{display:flex}
#nowmini .dot{width:8px;height:8px;border-radius:50%;background:var(--seed2);box-shadow:0 0 10px var(--seed2);animation:blink 1s infinite;flex:0 0 auto}
#now.cp #nowmini{color:var(--plex2)}#now.cp #nowmini .dot{background:var(--plex2);box-shadow:0 0 10px var(--plex2)}
#now.dl #nowmini{color:var(--seed2)}
#nowmini .nm{color:var(--mut);font-weight:400;overflow:hidden;text-overflow:ellipsis}
#nowline{position:absolute;left:0;right:0;bottom:0;height:3px;border-radius:0 0 16px 16px;overflow:hidden;opacity:0;transition:opacity .3s}
#now.live #nowline{opacity:1}
#nowline>div{height:100%;width:0;transition:width .8s;background:linear-gradient(90deg,var(--seed),var(--seed2),var(--seed));background-size:200% 100%;animation:barflow 1.2s linear infinite}
#now.cp #nowline>div{background-image:linear-gradient(90deg,var(--plex),var(--plex2),var(--plex))}
#now.live::before{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;
 background:linear-gradient(100deg,transparent 30%,rgba(255,255,255,.06) 50%,transparent 70%);background-size:250% 100%;animation:sweep 2.4s linear infinite}
@keyframes sweep{from{background-position:150% 0}to{background-position:-100% 0}}
#now{border:2px solid transparent;border-top:0}
#now.live{background:linear-gradient(100deg,rgba(20,16,44,.92),rgba(10,30,44,.92),rgba(20,16,44,.92)) padding-box,
 linear-gradient(90deg,var(--seed),var(--seed2),var(--plex2),var(--plex),var(--seed)) border-box;
 background-size:200% 100%,300% 100%;animation:livebord 3s linear infinite,nowwash 6s ease-in-out infinite,liveglow 2s ease-in-out infinite}
#now.live.cp{background:linear-gradient(100deg,rgba(44,30,8,.92),rgba(30,18,44,.92),rgba(44,30,8,.92)) padding-box,
 linear-gradient(90deg,var(--plex),var(--plex2),var(--seed2),var(--seed),var(--plex)) border-box;
 background-size:200% 100%,300% 100%;animation:livebord 1.6s linear infinite,nowwash 4s ease-in-out infinite,liveglowp 2s ease-in-out infinite}
@keyframes nowwash{0%,100%{background-position:0 0,0 0}50%{background-position:100% 0,150% 0}}
#now.live::before{background:linear-gradient(100deg,transparent 25%,rgba(76,201,240,.10) 42%,rgba(255,255,255,.12) 50%,rgba(124,92,255,.10) 58%,transparent 75%);background-size:250% 100%}
#now.live.cp::before{background:linear-gradient(100deg,transparent 25%,rgba(229,160,13,.12) 42%,rgba(255,240,200,.14) 50%,rgba(255,205,87,.12) 58%,transparent 75%);background-size:250% 100%}
#now.live #nowmini{background:linear-gradient(90deg,var(--seed2),#a78bfa,var(--seed2));background-size:200% 100%;-webkit-background-clip:text;background-clip:text;color:transparent;animation:textflow 2s linear infinite}
#now.live.cp #nowmini{background-image:linear-gradient(90deg,var(--plex2),#fff1c2,var(--plex),var(--plex2))}
#now.live #nowmini .nm{-webkit-text-fill-color:var(--mut);color:var(--mut)}
@keyframes textflow{to{background-position:-200% 0}}
#now.live #nowmini .dot{width:10px;height:10px;background:radial-gradient(circle,#fff 0,var(--seed2) 45%,var(--seed) 100%);box-shadow:0 0 12px var(--seed2),0 0 22px var(--seed);animation:dotpulse 1s ease-in-out infinite}
#now.live.cp #nowmini .dot{background:radial-gradient(circle,#fff 0,var(--plex2) 45%,var(--plex) 100%);box-shadow:0 0 12px var(--plex2),0 0 22px var(--plex)}
@keyframes dotpulse{50%{transform:scale(1.5);opacity:.75}}
#now.live #nowline{height:4px}
#now.live #nowline>div{background-image:linear-gradient(90deg,var(--seed),var(--seed2),#a78bfa,var(--seed2),var(--seed));box-shadow:0 0 10px var(--seed2)}
#now.live.cp #nowline>div{background-image:linear-gradient(90deg,var(--plex),var(--plex2),#fff1c2,var(--plex2),var(--plex));box-shadow:0 0 10px var(--plex2)}
@media (max-width:640px){#nowbody{max-height:34vh}}
#now .nh{display:flex;align-items:center;gap:10px;margin-bottom:8px}
#now .nh h2{margin:0;font-size:16px}
#nowcards{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:10px}
.nc{background:linear-gradient(135deg,rgba(124,92,255,.12),rgba(229,160,13,.10));border:1px solid #2c3550;border-radius:16px;padding:12px 14px;position:relative;overflow:hidden}
.nc.live{border-color:transparent;background:linear-gradient(#141a28,#141a28) padding-box,linear-gradient(90deg,var(--seed),var(--seed2),var(--plex2),var(--plex),var(--seed)) border-box;background-size:100% 100%,300% 100%;border:2px solid transparent;animation:livebord 3s linear infinite,liveglow 2s ease-in-out infinite}
.nc.live.cping{animation:livebord 1.5s linear infinite,liveglowp 2s ease-in-out infinite}
@keyframes livebord{to{background-position:0 0,300% 0}}
@keyframes liveglow{0%,100%{box-shadow:0 0 14px rgba(124,92,255,.25)}50%{box-shadow:0 0 30px rgba(76,201,240,.45)}}
@keyframes liveglowp{0%,100%{box-shadow:0 0 14px rgba(229,160,13,.25)}50%{box-shadow:0 0 30px rgba(255,205,87,.5)}}
.nc .livetag{display:inline-block;font-size:10px;font-weight:800;letter-spacing:1px;padding:2px 7px;border-radius:999px;margin-right:6px;vertical-align:2px;background:var(--seed2);color:#0b0e14}
.nc.cping .livetag{background:var(--plex2)}
.nc .livetag::before{content:"";display:inline-block;width:6px;height:6px;border-radius:50%;background:#0b0e14;margin-right:5px;vertical-align:1px;animation:blink 1s infinite}
@keyframes blink{50%{opacity:.2}}
.step.act .ic{animation:bob 1.2s ease-in-out infinite}
@keyframes bob{50%{transform:translateY(-3px)}}
.step.act .mini>div{background-size:200% 100%!important;animation:barflow 1.2s linear infinite}
@keyframes barflow{to{background-position:-200% 0}}
.nc.fin{opacity:.6;background:#151b28;padding:8px 12px}.nc.fin:hover{opacity:1}
.nc.fin .steps{margin:6px 0 4px}.nc.fin .step{padding:4px 6px}.nc.fin .step .ic{display:inline;font-size:13px;margin-right:4px}
#findrawer{margin-top:10px}
#findrawer summary{cursor:pointer;color:var(--mut);font-size:13px;padding:6px 2px;user-select:none;list-style:none}
#findrawer summary::before{content:"▸ ";}#findrawer[open] summary::before{content:"▾ ";}
#findrawer summary:hover{color:var(--txt)}
#fincards{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:8px;margin-top:6px}
.nonelive{color:var(--mut);font-size:13px;padding:4px 2px}
.nc .tt{font-weight:600;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding-right:60px}
.nc .x{position:absolute;right:12px;top:10px;font-size:12px}
.steps{display:grid;grid-template-columns:1fr 18px 1fr 18px 1fr;align-items:center;gap:4px;margin:10px 0 6px}
.step{background:#151b28;border-radius:10px;padding:7px 8px;font-size:12px;text-align:center;color:var(--mut);border:1px solid transparent}
.step .ic{font-size:16px;display:block}
.step.act{border-color:var(--seed);color:var(--txt);background:rgba(124,92,255,.12)}
.step.act.cp{border-color:var(--plex);background:rgba(229,160,13,.12)}
.step.ok{color:var(--ok);border-color:rgba(61,220,151,.35)}
.step.bad{color:var(--warn);border-color:rgba(255,159,67,.4)}
.step .mini{height:4px;background:#222a3b;border-radius:3px;margin-top:5px;overflow:hidden}
.step .mini>div{height:100%;background:linear-gradient(90deg,var(--seed),var(--seed2))}
.step.cp .mini>div{background:linear-gradient(90deg,var(--plex),var(--plex2))}
.steps .ar{text-align:center;color:#4b5468}
.nc .d{font-family:Consolas,monospace;font-size:11px;color:var(--mut);word-break:break-all}
/* modal */
.modal{position:fixed;inset:0;background:rgba(5,7,12,.75);display:none;align-items:center;justify-content:center;z-index:9;backdrop-filter:blur(4px)}
.modal.show{display:flex}
.card{background:var(--panel);border:1px solid var(--line);border-radius:18px;width:min(720px,94vw);padding:20px;box-shadow:0 20px 60px rgba(0,0,0,.6)}
.fromto{display:grid;grid-template-columns:1fr 50px 1fr;gap:10px;align-items:center;margin:10px 0 14px}
.box{border-radius:12px;padding:12px;font-size:13px;max-height:200px;overflow:auto}
.box.a{background:rgba(124,92,255,.1);border:1px solid #3a3170}.box.b{background:rgba(229,160,13,.08);border:1px solid #6b5418}
.box h4{margin:0 0 6px;font-size:13px}
.fromto .ar{font-size:30px;text-align:center;background:linear-gradient(90deg,var(--seed2),var(--plex2));-webkit-background-clip:text;color:transparent}
.card .acts{display:flex;justify-content:flex-end;gap:10px;margin-top:14px}
.go2{background:linear-gradient(90deg,var(--plex),var(--plex2));color:#1a1203;font-weight:700}

/* ---- One look for every list: names wrap on the left; status pills and actions on the right ---- */
.badge{display:inline-flex;align-items:center;gap:4px;font-size:11.5px;font-weight:700;padding:3px 9px;border-radius:999px;margin-left:0;white-space:nowrap;background:#222a3b;color:var(--mut);line-height:1.2}
.badge.done{background:rgba(61,220,151,.15);color:var(--ok)}
.badge.dl{background:rgba(76,201,240,.15);color:var(--seed2)}
.badge.inplex{background:rgba(229,160,13,.18);color:#ffd27a}.badge.newep{background:rgba(46,204,113,.16);color:#7ee2a8}
#showdd .it .eps{margin-left:auto;font-size:11.5px;color:#7ee2a8;white-space:nowrap}.hasep{color:#7ee2a8}.dupep{color:#ffb86b}
.badge.err{background:rgba(255,107,107,.15);color:var(--warn)}
.get,.btn.cget{background:linear-gradient(90deg,var(--plex),var(--plex2));color:#1a1203;border:0;border-radius:9px;padding:5px 14px;font-size:12.5px;font-weight:700;cursor:pointer;min-width:58px;white-space:nowrap}
.rget .get{flex:0 0 auto;width:auto}
.get.dim,.btn.cget.dim{opacity:.45;filter:saturate(.4)}
.wi button.btn.sm,.btn.sm{padding:5px 12px;font-size:12.5px;border-radius:9px}
.wi button.mk{background:transparent;border:1px solid #2c3550;color:var(--mut)}
.wi{grid-template-columns:34px minmax(0,1fr) auto}.wi>span:nth-child(2){overflow-wrap:anywhere;line-height:1.35}
.wi .wb{justify-content:flex-end}
.tor{grid-template-columns:minmax(0,1fr) 110px auto;gap:12px;margin:8px 0}
.tor .nm{white-space:normal;overflow-wrap:anywhere;line-height:1.35}.tor .cmeta{display:block;font-size:11px}
.job .h{align-items:center}
.cbtns,.rx,.rget,.wb{gap:6px}
/* ---- Right column (Plex PC + Transfers), tidied to match the left ---- */
.plex>.ph{flex-wrap:wrap;row-gap:10px}
.plexctl{gap:0;padding:3px;border:1px solid var(--line);border-radius:999px;background:#0f131c;flex-wrap:nowrap;transition:border-color .2s}
.plexctl:has(#plexpill.ok){border-color:rgba(61,220,151,.3)}.plexctl:has(#plexpill.bad){border-color:rgba(255,93,108,.45)}
.plexctl .plexpill{border:0!important;background:none;padding:3px 6px 3px 10px;font-size:12px;gap:7px}
.plexctl .arpill{border-left:1px solid var(--line)!important;border-radius:0 999px 999px 0}
.plexctl .psw{width:32px;height:18px}.plexctl .psw span::after{width:12px;height:12px}.plexctl .psw input:checked+span::after{left:17px}
.lbl.sec{margin:2px 0 8px;color:#c9d1e0;font-weight:700;letter-spacing:.8px}
.psplit{border-top:1px solid var(--line);margin:14px -16px 12px}
.psearch .missbtn{margin:0;width:auto;flex:none;padding:8px 12px;border-style:solid;border-color:var(--line);color:var(--mut);white-space:nowrap}
.psearch .missbtn:hover{color:var(--plex2);border-color:var(--plex)}
.psre{padding:7px 11px;line-height:1.2}
@media (max-width:520px){.psearch{flex-wrap:wrap}.psearch .psbox{flex:1 1 60%}.psearch .missbtn{flex:1 1 100%}}
.libs{grid-template-columns:repeat(auto-fit,minmax(130px,1fr));margin-bottom:4px}
.lib{display:flex;align-items:center;justify-content:center;gap:8px;padding:9px 12px;border-width:1px;border-color:var(--line)}
.lib .e{font-size:20px;line-height:1}.lib .t{margin:0;font-size:13.5px;font-weight:600}
.lib.on{border-color:var(--plex);box-shadow:inset 0 0 0 1px var(--plex)}
.drive{border-width:1px;border-color:var(--line);margin:0 0 6px}.drive.on{box-shadow:inset 0 0 0 1px var(--plex)}
.subhint:empty{display:none}.subhint{min-height:0}
.dest{margin-top:10px}
/* Transfers: file name first, status on the right, one quiet line of details */
.job{position:relative;border:1px solid var(--line);border-left:3px solid #3a4560;padding:10px 12px 8px;margin:0 0 8px}
.job.running{border-left-color:var(--plex)}.job.done{border-left-color:var(--ok)}.job.error{border-left-color:#ff6b6b}
.job .h{display:flex;align-items:center;gap:10px}
.job .h .jname{flex:1;min-width:0;margin:0;white-space:normal;overflow-wrap:anywhere;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.psbox .psi{top:50%;transform:translateY(-50%);z-index:1}
.job .jmore{margin:2px 0 0}
.job .jmeta{display:flex;gap:6px;align-items:baseline;font-size:12px;color:var(--mut);margin:4px 0 0;min-width:0}
.job .jmeta .jp{font-family:Consolas,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;flex:0 1 auto;direction:rtl;text-align:left}.job .jmeta>span:first-child{flex:none;white-space:nowrap}
.job .jnow{font-size:12px;color:var(--mut);margin-top:3px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.job .bar{margin:8px 0 6px;height:6px}
.job.done .bar>div{background:var(--ok)}.job.error .bar>div{background:#ff6b6b}
.job .jerr{margin:6px 0 2px;padding:5px 8px;border-radius:8px;font-size:12px;background:#3a1f1f;color:#ffb4a8;overflow-wrap:anywhere}
.job .jfoot{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 10px;font-size:12px;color:var(--mut)}
.job .jfoot>details{margin-left:auto}.job .jfoot>details[open]{flex-basis:100%;margin-left:0}
.job .jfoot summary{cursor:pointer;text-align:right;list-style:none;color:var(--mut)}.job .jfoot summary::-webkit-details-marker{display:none}
.job .jfoot summary:hover{color:var(--txt)}.job .jfoot details[open] summary{margin-bottom:2px}
.job .pscan{margin:6px 0 4px}

/* Loading: Pix bobs and waves a wand while skeleton rows shimmer */
.pixload{padding:12px 10px 6px}.pl-top{display:flex;gap:14px;align-items:center;margin-bottom:10px}
.pl-pix{width:58px;height:58px;animation:pixbob 1.4s ease-in-out infinite;filter:drop-shadow(0 6px 14px rgba(124,92,255,.45))}
.compact .pl-pix{width:40px;height:40px}
@keyframes pixbob{0%,100%{transform:translateY(0) rotate(-4deg)}50%{transform:translateY(-7px) rotate(4deg)}}
.pl-msg{font-weight:700;font-size:14px;background:linear-gradient(90deg,var(--seed2),#a78bfa,var(--plex2),var(--seed2));background-size:300% 100%;-webkit-background-clip:text;background-clip:text;color:transparent;animation:textflow 3s linear infinite}
.pl-sub{font-size:12px;margin-top:2px}
.pl-dots{display:inline-flex;gap:3px;margin-left:6px;vertical-align:middle}.pl-dots i{width:5px;height:5px;border-radius:50%;background:#a78bfa;animation:pldot 1s infinite}
.pl-dots i:nth-child(2){animation-delay:.15s}.pl-dots i:nth-child(3){animation-delay:.3s}
@keyframes pldot{0%,100%{opacity:.25;transform:translateY(0)}50%{opacity:1;transform:translateY(-3px)}}
.sk{display:grid;grid-template-columns:minmax(0,1fr) 70px 64px;gap:14px;align-items:center;padding:11px 4px;border-top:1px solid rgba(255,255,255,.04)}
.sk span{height:12px;border-radius:7px;background:linear-gradient(90deg,#1c2334 0%,#2a3350 40%,#1c2334 80%);background-size:300% 100%;animation:skshim 1.3s ease-in-out infinite}
.sk .sk-c{height:24px;border-radius:9px}
@keyframes skshim{0%{background-position:100% 0}100%{background-position:0 0}}

/* The Now bar only stays pinned to the top while it's collapsed, so it never covers the panels */
#now:not(.collapsed){position:relative;top:auto}

.housecats{position:relative;height:170px;margin:4px 0 22px;pointer-events:none;overflow:visible}
.housecats .cat{position:absolute;bottom:0;filter:drop-shadow(0 8px 14px rgba(0,0,0,.35));transition:left 1s cubic-bezier(.45,.05,.3,1)}
.housecats .c1,.housecats .c3{width:96px;z-index:2}.housecats .c2{width:124px;z-index:1}
.housecats .c2{transition-delay:.12s}.housecats .c3{transition-delay:.24s}
.housecats .cat.hop{animation:cathop .25s ease-in-out 4}
.housecats .c2.hop{animation-delay:.12s}.housecats .c3.hop{animation-delay:.24s}
@keyframes cathop{50%{transform:translateY(-9px) rotate(var(--tilt,0deg))}}
.housecats .yarn{position:absolute;bottom:2px;width:24px;left:-40px;opacity:0;transition:left 1.2s cubic-bezier(.2,.7,.3,1),opacity .4s}
.housecats .yarn.on{opacity:1}.housecats .yarn .spin{transform-box:fill-box;transform-origin:center;transition:transform 1.2s cubic-bezier(.2,.7,.3,1)}
.housecats .cat.pounce{animation:pounce .7s ease-in-out}
@keyframes pounce{0%{transform:translateY(0)}15%{transform:translateY(3px) scale(1.05,.92)}50%{transform:translateY(-34px) rotate(var(--tilt,0deg))}85%{transform:translateY(0) scale(1.06,.9)}100%{transform:none}}
.housecats .cat.wiggle .pose{animation:wiggle .5s ease-in-out 3}
@keyframes wiggle{0%,100%{transform:scale(1,.94)}25%{transform:translateX(-2px) scale(1,.92)}75%{transform:translateX(2px) scale(1,.92)}}
.housecats .cat.run{animation:catbob var(--step,.5s) ease-in-out infinite}
.housecats .cat{overflow:visible}
.housecats .cat.side .pose{transform:scale(1.08,.86)}
.housecats .cat.curl .pose{transform:scale(1.12,.8)}
.housecats .cat.side .ey,.housecats .cat.side .pu,.housecats .cat.curl .ey,.housecats .cat.curl .pu{display:none}
.housecats .cat.side .shut,.housecats .cat.curl .shut{display:inline}
.housecats .cat.curl .zz{display:inline;animation:zzz 2.4s ease-in-out infinite}
.housecats .cat.roll .pose{animation:roll .9s ease-in-out}
@keyframes roll{0%{transform:none}25%{transform:scale(1.08,.86)}55%{transform:translateY(-18px) scale(.95,1.06)}80%{transform:scale(1.07,.9)}100%{transform:none}}
.housecats .meow{position:absolute;bottom:120px;left:0;padding:4px 10px;border-radius:12px;background:#fff;color:#3a3040;font:800 12px/1.2 system-ui,sans-serif;opacity:0;transform:translateY(6px);transition:opacity .25s,transform .25s;white-space:nowrap}
.housecats .meow::after{content:"";position:absolute;left:16px;bottom:-6px;border:6px solid transparent;border-top-color:#fff;border-bottom:0}
.housecats .meow.on{opacity:1;transform:none}
.housecats .pose{transform-box:fill-box;transform-origin:50% 100%;transition:transform .6s ease}
.housecats .shut,.housecats .zz{display:none}
.housecats .cat.blink .ey,.housecats .cat.blink .pu,.housecats .cat.sleep .ey,.housecats .cat.sleep .pu{display:none}
.housecats .cat.blink .shut,.housecats .cat.sleep .shut{display:inline}
.housecats .cat.sleep .pose{transform:scale(1.04,.92)}
.housecats .cat.sleep .zz{display:inline;animation:zzz 2.4s ease-in-out infinite}
@keyframes zzz{0%{opacity:0;transform:translate(0,4px)}30%{opacity:1}100%{opacity:0;transform:translate(6px,-10px)}}
.housecats .cat.stretch .pose{animation:stretch 1.6s ease-in-out}
@keyframes stretch{40%{transform:scale(1.16,.84)}70%{transform:scale(.96,1.05)}}
.housecats .cat.groom .pose{animation:groom 1.8s ease-in-out}
@keyframes groom{20%,60%{transform:rotate(-3deg)}40%,80%{transform:rotate(3deg)}}
.housecats .cat.lean-r .pose{transform:rotate(3deg)}.housecats .cat.lean-l .pose{transform:rotate(-3deg)}
.beastbar{display:flex;justify-content:center;margin:6px 0 22px}.beastbtn{background:#1a2030;border:1px solid var(--line);color:var(--mut);border-radius:999px;padding:7px 16px;font:600 13px system-ui,sans-serif;cursor:pointer;transition:.2s}.beastbtn:hover{color:var(--txt);border-color:var(--seed);transform:translateY(-1px)}
.housecats.off{display:none}.housecats:not(.off){margin-bottom:4px}
.housecats.off+.beastbar{margin-top:18px}
.housecats .pz{transform-box:fill-box;transform-origin:50% 100%;opacity:0;transform:scale(.92,.55);transition:opacity .2s,transform .38s cubic-bezier(.3,1.5,.5,1)}
.housecats .cat[data-p=lie] .lie,.housecats .cat[data-p=sit] .sit,.housecats .cat[data-p=stand] .stand,.housecats .cat[data-p=str] .str{opacity:1;transform:none}
.housecats .fw{transform-box:fill-box;transform-origin:50% 50%;transition:transform .18s}.housecats .cat.r .fw{transform:scaleX(-1)}
.housecats .leg{transform-box:fill-box;transform-origin:50% 0}
.housecats .cat.run .stand .la{animation:legw var(--step,.5s) ease-in-out infinite}.housecats .cat.run .stand .lb{animation:legw var(--step,.5s) ease-in-out infinite reverse}
.housecats .cat.wiggle .stand .la,.housecats .cat.wiggle .stand .lb{transform:scaleY(.8)}
.housecats .stand .tail{transform-box:fill-box;transform-origin:0 100%;animation:tailw 2.4s ease-in-out infinite}
.housecats .cat[data-p=str] .str .ey,.housecats .cat[data-p=str] .str .pu{display:none}.housecats .cat[data-p=str] .str .shut{display:inline}
@keyframes legw{0%{transform:rotate(22deg)}50%{transform:rotate(-22deg)}100%{transform:rotate(22deg)}}
@keyframes tailw{50%{transform:rotate(-10deg)}}
@keyframes catbob{50%{transform:translateY(-3px) rotate(var(--tilt,0deg))}}
body{overflow-x:clip}
.housecats{position:fixed;left:0;right:0;bottom:46px;margin:0;z-index:20}
.beastbar{position:fixed;left:0;right:0;bottom:10px;margin:0!important;z-index:21;pointer-events:none}.beastbtn{pointer-events:auto;box-shadow:0 4px 14px rgba(0,0,0,.35)}
body{padding-bottom:60px}body.catsout{padding-bottom:230px}
.housecats .puff{fill:#f4f6ff;stroke:#b9c1d6;stroke-width:.8;opacity:0;transform-box:fill-box;transform-origin:100% 100%}
.housecats .cat[data-p=str] .puff{animation:yawnpuff 2s ease-out .3s both}
@keyframes yawnpuff{0%{opacity:0;transform:scale(.2)}30%{opacity:.95;transform:scale(.9)}100%{opacity:0;transform:translate(-8px,-16px) scale(1.3)}}
.housecats .cat.tuck{opacity:0;transform:translateY(30px);transition:opacity .4s,transform .4s,left 0s!important}
.housecats .cat{transition-property:left,opacity,transform}
@media (prefers-reduced-motion:reduce){.housecats .cat{transition:none}.housecats .cat.hop{animation:none}.housecats .pose,.housecats .zz{animation:none!important;transition:none}}
</style></head><body>
<div class="top"><button class="btn" style="position:absolute;right:18px;top:16px" onclick="openSettings()">⚙ Settings</button><h1><span class="s">☁ Seedbox</span> &nbsp;➜&nbsp; <span class="p">🖥 Plex PC</span></h1></div>
<div class="sub">Pick on the left · choose where it goes on the right · hit the button in the middle. Nothing is ever deleted or overwritten.</div>
<section id="now" data-col="now"><div class="nh" onclick="toggleCol('now')"><button class="tog" title="Collapse / expand">▾</button><h2><span class="bolt">⚡</span> Now</h2><span class="muted" id="nowsum">Your latest grabs and copies, from seedbox to Plex</span><span id="nowmini"></span></div><div id="nowline"><div></div></div>
 <div id="nowbody"><div id="nowcards"></div><details id="findrawer" ontoggle="localStorage.finOpen=this.open?1:''"><summary id="finsum"></summary><div id="fincards"></div></details></div></section>
<div class="wrap" id="wrap">
 <div class="leftcol">
 <section class="pane" id="nosearch" style="display:none"><div class="ph"><span class="ic">🔭</span><div><h2>Discover</h2><div class="tag">Search your trackers and see what's trending, right here</div></div></div>
  <div class="body"><div style="display:flex;gap:12px;align-items:center;margin-bottom:10px"><img src="/pix.svg" alt="" style="width:64px;flex:0 0 auto"><div class="muted" style="line-height:1.45">Pix here! Connect <b>Prowlarr</b> and you can search all your trackers and see what's trending, right on this page.</div></div><div class="pxbox"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><button class="btn go2 pxgo" onclick="pxSetup()">⚡ Set up Prowlarr for me</button><span class="muted pxhint">Finds Prowlarr on this PC, or installs it, and connects it. No keys to copy.</span></div>
 <div class="pxstat"></div>
 <details class="pxwhy"><summary>Running Prowlarr on this PC</summary><div class="muted">Prowlarr only talks to the indexer websites you add to it, over HTTPS, to search them. Downloads still happen on your seedbox, not on this PC. Prefer to keep it on a different computer? Enter its address and API key instead.</div></details></div><div class="muted" style="margin-top:8px">Already run Prowlarr on another PC? Enter its address and key in <a href="#" onclick="openSettings();return false">⚙ Settings</a>.</div></div></section>
 <section class="pane find" data-col="find" id="findpane" style="display:none">
  <div class="ph" onclick="toggleCol('find')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🔭</span><div><h2>Discover</h2><div class="tag">Trending and search on your trackers</div></div></div>
  <div class="body">
   <div id="searchwrap">
    <div class="disc" id="disc">
     <div class="dh"><b>🔥 <span class="hl" id="dtitle">Top movies</span></b><span class="muted" id="dsub">from the past day, on your trackers</span><span class="grow" style="flex:1"></span><span class="link" onclick="loadBrowse(true)" title="Fetch fresh results">↻</span></div>
     <div class="cats" id="cats"></div>
     <div class="range"><div class="pills" id="ranges"></div><div class="pills" id="sorts"></div></div>
    </div>
    <form class="search" onsubmit="event.preventDefault();doSearch()">
     <span class="qbox"><input id="q" placeholder="🔍 Search your trackers..." autocomplete="off" oninput="qClearShow()"><button type="button" id="qclear" title="Clear search and results" onclick="clearSearch()">✕</button></span>
     <select id="qcat"><option value="">All</option><option value="movies">Movies</option><option value="tv">TV</option><option value="audio">Audio</option></select>
     <button class="sbtn">Search</button>
    </form>
    <div id="sres"></div>
   </div>
  </div>
 </section>
 <section class="pane act" data-col="act">
  <div class="ph" onclick="toggleCol('act')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🆕</span><div><h2>Recently added</h2><div class="tag">Downloading now, and what’s new on your seedbox</div></div><span class="grow"></span><button class="btn" onclick="event.stopPropagation();torrents()">↻ Refresh</button></div>
  <div class="body">
   <div id="drop" style="display:none" onclick="document.getElementById('tfile').click()">
    <b>🧲 Drop .torrent files here</b> (or click) to start them on the seedbox
    <input type="file" id="tfile" accept=".torrent" multiple style="display:none" onchange="sendTorrents(this.files);this.value=''">
    <div id="dropmsg"></div>
   </div>
   <div id="dlpanel"></div>
  </div>
 </section>
 <section class="pane seed" data-col="seed">
  <div class="ph" onclick="toggleCol('seed')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">☁️</span><div><h2>Seedbox files</h2><div class="tag">Browse your seedbox and pick what goes to Plex</div></div><span class="grow"></span><button class="btn" onclick="event.stopPropagation();load(cur);torrents()">↻ Refresh</button></div>
  <div class="body">
   <div class="crumbs" id="crumbs"></div>
   <div class="list"><div class="sorthead" id="sorthead"></div><div id="rows"></div></div>
  </div>
 </section>
 <section class="pane want" data-col="want">
  <div class="ph" onclick="toggleCol('want')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🎯</span><div><h2>Want list</h2><div class="tag">What's on your list that you don't have yet</div></div></div>
  <div class="body">
   <div class="wl-in"><input id="wurl" placeholder="Paste a Letterboxd or IMDb list, or a Letterboxd studio, director or actor page" autocomplete="off" onkeydown="if(event.key=='Enter')wantCheck()">
    <select id="wkind"><option value="movie">Movies</option><option value="tv">TV shows</option></select>
    <button class="sbtn" onclick="wantCheck()">Check</button></div>
   <div class="muted" style="margin:6px 2px"><span class="link" onclick="$('wtextwrap').style.display=$('wtextwrap').style.display=='none'?'block':'none'">or paste a list / CSV export</span></div>
   <div id="wtextwrap" style="display:none"><textarea id="wtext" rows="5" placeholder="One per line, like: The Godfather (1972)&#10;Or a whole IMDb list page (Ctrl+A, Ctrl+C on the page), or a Letterboxd / IMDb CSV export"></textarea>
    <label class="link" style="display:inline-block;margin-top:4px">📄 open a .csv file<input type="file" accept=".csv,.txt" style="display:none" onchange="wantFile(this.files[0])"></label></div>
   <div id="wsum"></div><div id="wres"></div>
  </div>
 </section>
 </div>
 <div class="mid" id="mid">
  <div class="pipe"><i></i><i></i><i></i><i></i><i></i><i></i></div>
  <button id="go" disabled onclick="openConfirm()"><span class="inner"><span class="arrow">➜</span><span id="gocount">Pick files</span><small id="gosub">to Plex PC</small></span></button>
  <div id="hubmsg"></div>
  <div class="pipe"><i></i><i></i><i></i><i></i><i></i><i></i></div>
 </div>
 <div class="rightcol">
 <section class="pane plex" data-col="plex">
  <div class="ph" onclick="toggleCol('plex')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🖥️</span><div><h2>Plex PC</h2><div class="tag">Where your files will land</div></div><span class="plexctl"><span class="plexpill" id="plexpill" onclick="event.stopPropagation()" title="Plex Media Server"><i class="pdot"></i><span class="plab">Checking Plex...</span><label class="psw" title="Switch Plex Media Server on or off"><input type="checkbox" id="plexsw" onchange="plexPower(this)"><span></span></label></span><span class="plexpill arpill" id="arpill" onclick="event.stopPropagation()" title="Auto-restart: starts Plex again by itself if it crashes, closes or freezes"><span class="aric">🛟</span><span class="plab">Auto-restart</span><label class="psw" title="Switch auto-restart on or off"><input type="checkbox" id="arsw" onchange="setPlexWatch(this.checked)"><span></span></label></span></span></div>
  <div class="body">
   <div class="lbl sec">Already on this PC</div>
   <div class="psearch"><span class="psbox"><span class="psi">🔎</span><input id="psq" placeholder="Search your shows and movies..." autocomplete="off" oninput="psChanged()" onkeydown="if(event.key=='Escape')psClear()"><button type="button" id="psx" class="psx" title="Clear the search" aria-label="Clear the search" onclick="psClear()">✕</button></span><button type="button" class="psre" title="Rescan the drives" onclick="psRun(true)">↻</button></div>
   <div id="psres"></div>
   <div class="missrow"><button type="button" class="missbtn" onclick="openMissing()" title="Compare every show you have with its full episode list">📺 Missing episodes</button><button type="button" class="missbtn" onclick="openMMiss()" title="Find the movies you're missing from a series, franchise, director or actor">🎬 Missing movies</button></div>
   <div class="psplit"></div>
   <div class="lbl sec">Send new files to</div>
   <div class="lbl">1 · Library</div><div class="libs" id="libs"></div>
   <div class="lbl">2 · Drive</div><div id="drives"></div>
   <div class="lbl" id="sublbl">3 · Subfolder</div>
   <div class="subgrid" id="subgrid"><div class="combo"><input id="show" placeholder="Leave empty to drop it straight in" oninput="showChanged();openDD()" onfocus="openDD()" onkeydown="ddKey(event)" autocomplete="off"><button class="ddbtn" type="button" tabindex="-1" onclick="ddToggle()">▾</button><div class="dd" id="showdd"></div><datalist id="subs"></datalist></div>
    <input id="season" list="seasons" placeholder="Season" oninput="showDest()" autocomplete="off"><datalist id="seasons"></datalist></div>
   <div class="subhint" id="subhint"></div>
   <div class="dest" id="dest"></div>
  </div>
 </section>
 <section class="pane xfer" data-col="xfer">
  <div class="ph" onclick="toggleCol('xfer')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🚚</span><div><h2>Transfers to this PC</h2><div class="tag">Copies from the seedbox, newest first</div></div></div>
  <div class="body"><div id="jobs" class="muted">Nothing yet. Your copies will show up here.</div></div>
 </section>
 </div>
</div>
<div class="housecats off" id="housecats" aria-hidden="true"><div class="meow"></div><svg class="yarn" viewBox="-12 -12 24 24" xmlns="http://www.w3.org/2000/svg"><g class="spin"><circle r="10" fill="#e8628f"/><path d="M-9 -3 Q0 -9 9 -3 M-10 2 Q0 -4 10 2 M-8 6 Q0 1 8 6 M-3 -9 Q4 0 -2 9 M3 -9 Q9 0 4 9" stroke="#b83b68" stroke-width="1.4" fill="none"/></g><path class="tail" d="M8 6 q6 4 10 2" stroke="#e8628f" stroke-width="1.6" fill="none"/></svg><svg data-p="lie" class="cat c1" viewBox="-54 -88 108 94" xmlns="http://www.w3.org/2000/svg"><ellipse cx="0" cy="1.5" rx="46" ry="3.5" fill="#000" opacity=".25"/><g class="pose"><g class="pz lie"><defs><clipPath id="lc1b"><path d="M40.0,0.0 C46.0,-22.0 30.0,-40.0 4.0,-41.0 C-24.0,-42.0 -48.0,-30.0 -46.0,0.0 Z"/></clipPath><clipPath id="lc1h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M40.0,0.0 C46.0,-22.0 30.0,-40.0 4.0,-41.0 C-24.0,-42.0 -48.0,-30.0 -46.0,0.0 Z" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6"/><path d="M30.0,-34.0 C16.0,-40.0 -10.0,-41.0 -28.0,-34.0" stroke="#fff" stroke-opacity=".18" stroke-width="5" fill="none" stroke-linecap="round"/><g clip-path="url(#lc1b)"><ellipse cx="-24" cy="-28" rx="17" ry="14" fill="#e8913a"/><ellipse cx="30" cy="-14" rx="13" ry="12" fill="#2b2b33"/><ellipse cx="-38" cy="-6" rx="9" ry="8" fill="#2b2b33"/></g><path d="M-42.0,-10.0 C-50.0,0.0 -36.0,1.0 -20.0,0.5" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="11.4" fill="none" stroke-linecap="round"/><path d="M-42.0,-10.0 C-50.0,0.0 -36.0,1.0 -20.0,0.5" stroke="#fbf6ee" stroke-width="9" fill="none" stroke-linecap="round"/><path d="M-30.0,1.2 C-26.0,1.0 -23.0,0.8 -20.0,0.5" stroke="#e8913a" stroke-width="9" fill="none" stroke-linecap="round"/><g class="head" transform="rotate(8 0 -6)"><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#e8913a" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#2b2b33" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#lc1h)"><ellipse cx="-15" cy="-38" rx="15" ry="12" fill="#e8913a"/><ellipse cx="17" cy="-36" rx="12" ry="11" fill="#2b2b33"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#ffffff"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#7ac77d"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#7ac77d"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/></g><ellipse cx="-10" cy="-3.5" rx="9" ry="5" fill="#ffffff" stroke="#c9b9a3" stroke-width=".9" stroke-opacity=".4"/><path d="M-13,-1.5 v-2.2 M-7,-1.5 v-2.2" stroke="#c9b9a3" stroke-opacity=".45" stroke-width=".9" stroke-linecap="round"/><ellipse cx="10" cy="-3.5" rx="9" ry="5" fill="#ffffff" stroke="#c9b9a3" stroke-width=".9" stroke-opacity=".4"/><path d="M7,-1.5 v-2.2 M13,-1.5 v-2.2" stroke="#c9b9a3" stroke-opacity=".45" stroke-width=".9" stroke-linecap="round"/></g><g class="pz sit"><g transform="scale(0.86)"><path d="M18.0,-6.0 C46.0,-4.0 52.0,-30.0 38.0,-44.0" stroke="#fbf6ee" stroke-width="9.0" fill="none" stroke-linecap="round"/><path d="M41.0,-26.0 C48.0,-33.0 46.0,-40.0 38.0,-44.0" stroke="#2b2b33" stroke-width="9.0" fill="none" stroke-linecap="round"/><defs><clipPath id="clipsi1"><ellipse cx="0.0" cy="-26.0" rx="25.0" ry="28.0"/><circle cx="0.0" cy="-62.0" r="24.0"/></clipPath></defs><ellipse cx="0.0" cy="-26.0" rx="25.0" ry="28.0" fill="#fbf6ee"/><path d="M-8.0,-80.0 L-21.0,-94.0 L-23.0,-70.0 Z" fill="#e8913a" stroke-linejoin="round" stroke="#e8913a" stroke-width="3.0"/><path d="M-11.0,-80.0 L-19.0,-89.0 L-20.0,-74.0 Z" fill="#f6a8b8"/><path d="M8.0,-80.0 L21.0,-94.0 L23.0,-70.0 Z" fill="#2b2b33" stroke-linejoin="round" stroke="#2b2b33" stroke-width="3.0"/><path d="M11.0,-80.0 L19.0,-89.0 L20.0,-74.0 Z" fill="#f6a8b8"/><circle cx="0.0" cy="-62.0" r="24.0" fill="#fbf6ee"/><g clip-path="url(#clipsi1)"><ellipse cx="-16.0" cy="-74.0" rx="16.0" ry="13.0" fill="#e8913a"/><ellipse cx="17.0" cy="-72.0" rx="13.0" ry="12.0" fill="#2b2b33"/><ellipse cx="18.0" cy="-30.0" rx="12.0" ry="14.0" fill="#e8913a"/><ellipse cx="-19.0" cy="-18.0" rx="10.0" ry="12.0" fill="#2b2b33"/></g><ellipse cx="0.0" cy="-20.0" rx="13.0" ry="18.0" fill="#ffffff" opacity=".95"/><ellipse cx="0.0" cy="-53.0" rx="11.0" ry="8.0" fill="#ffffff"/><ellipse cx="-9.0" cy="-2.0" rx="7.5" ry="5.0" fill="#ffffff" stroke="#c9b9a3" stroke-width="0.8" stroke-opacity=".35"/><ellipse cx="9.0" cy="-2.0" rx="7.5" ry="5.0" fill="#ffffff" stroke="#c9b9a3" stroke-width="0.8" stroke-opacity=".35"/><ellipse class="ey" cx="-9.0" cy="-64.0" rx="4.6" ry="5.6" fill="#7ac77d"/><path class="shut" d="M-13.5,-64.0 q4.5,3.6 9.0,0" stroke="#3a3040" stroke-width="1.6" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.0" cy="-63.5" rx="2.2" ry="4.0" fill="#1b1b22"/><circle cx="-10.6" cy="-66.0" r="1.5" fill="#fff"/></g><ellipse class="ey" cx="9.0" cy="-64.0" rx="4.6" ry="5.6" fill="#7ac77d"/><path class="shut" d="M4.5,-64.0 q4.5,3.6 9.0,0" stroke="#3a3040" stroke-width="1.6" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.0" cy="-63.5" rx="2.2" ry="4.0" fill="#1b1b22"/><circle cx="7.4" cy="-66.0" r="1.5" fill="#fff"/></g><ellipse cx="-16.0" cy="-55.0" rx="4.0" ry="2.4" fill="#ff8fa8" opacity=".55"/><ellipse cx="16.0" cy="-55.0" rx="4.0" ry="2.4" fill="#ff8fa8" opacity=".55"/><path d="M-2.6,-56.5 L2.6,-56.5 L0.0,-53.5 Z" fill="#f08aa0"/><path d="M0.0,-53.5 q-2.0,3.0 -4.5,1.5 M0.0,-53.5 q2.0,3.0 4.5,1.5" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/><path d="M-10.0,-54.0 l-14.0,-3.0 M-10.0,-52.0 l-14.0,1.5" stroke="#fff" stroke-opacity=".75" stroke-width="0.9" stroke-linecap="round"/><path d="M10.0,-54.0 l14.0,-3.0 M10.0,-52.0 l14.0,1.5" stroke="#fff" stroke-opacity=".75" stroke-width="0.9" stroke-linecap="round"/></g></g><g class="pz stand"><g class="fw"><g transform="scale(1.25)"><g class="tail"><path d="M30,-27 C42,-30 46,-42 41,-52" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="9.4" fill="none" stroke-linecap="round"/><path d="M30,-27 C42,-30 46,-42 41,-52" stroke="#fbf6ee" stroke-width="7" fill="none" stroke-linecap="round"/><path d="M30,-27 C42,-30 46,-42 41,-52" stroke="#2b2b33" stroke-width="7" fill="none" stroke-linecap="round" stroke-dasharray="0 34 40"/></g><g opacity=".78"><g class="leg lb" transform="rotate(0 -12 -20)"><rect x="-16.0" y="-20" width="8" height="20" rx="4.0" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-13" cy="-2" rx="5.2" ry="3" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg la" transform="rotate(0 22 -20)"><rect x="18.0" y="-20" width="8" height="20" rx="4.0" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="21" cy="-2" rx="5.2" ry="3" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.1"/></g></g><ellipse cx="6" cy="-26" rx="28" ry="13.5" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6"/><defs><clipPath id="sb1"><ellipse cx="6" cy="-26" rx="28" ry="13.5" transform="rotate(0 6 -26)"/></clipPath></defs><g clip-path="url(#sb1)"><ellipse cx="18.6" cy="-30.725" rx="12.6" ry="10.8" fill="#e8913a"/><ellipse cx="-3.799999999999999" cy="-33.425" rx="8.4" ry="8.1" fill="#2b2b33"/></g><g class="leg la" transform="rotate(0 -18 -20)"><rect x="-22.0" y="-20" width="8" height="20" rx="4.0" fill="#ffffff" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-19" cy="-2" rx="5.2" ry="3" fill="#ffffff" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg lb" transform="rotate(0 16 -20)"><rect x="12.0" y="-20" width="8" height="20" rx="4.0" fill="#ffffff" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="15" cy="-2" rx="5.2" ry="3" fill="#ffffff" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.1"/></g><g class="hd"><g transform="translate(-22 -36) rotate(0) scale(0.78) translate(0 24)"><defs><clipPath id="st1h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#e8913a" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#2b2b33" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#st1h)"><ellipse cx="-15" cy="-38" rx="15" ry="12" fill="#e8913a"/><ellipse cx="17" cy="-36" rx="12" ry="11" fill="#2b2b33"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#ffffff"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#7ac77d"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#7ac77d"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/></g></g></g></g></g><g class="pz str"><g class="fw"><g transform="scale(1.25)"><path d="M24,-30 C34,-40 34,-52 28,-58" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="9.4" fill="none" stroke-linecap="round"/><path d="M24,-30 C34,-40 34,-52 28,-58" stroke="#fbf6ee" stroke-width="7" fill="none" stroke-linecap="round"/><path d="M24,-30 C34,-40 34,-52 28,-58" stroke="#2b2b33" stroke-width="7" fill="none" stroke-linecap="round" stroke-dasharray="0 34 40"/><g opacity=".78"><g class="leg " transform="rotate(0 -16 -24)"><rect x="-19.75" y="-24" width="7.5" height="24" rx="3.75" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-17" cy="-2" rx="4.95" ry="3" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg " transform="rotate(0 24 -24)"><rect x="20.25" y="-24" width="7.5" height="24" rx="3.75" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="23" cy="-2" rx="4.95" ry="3" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.1"/></g></g><path d="M-20,-24 Q2,-60 24,-24" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="22.4" fill="none" stroke-linecap="round"/><path d="M-20,-24 Q2,-60 24,-24" stroke="#fbf6ee" stroke-width="20" fill="none" stroke-linecap="round"/><path d="M-20,-24 Q2,-60 24,-24" stroke="#e8913a" stroke-width="20" fill="none" stroke-dasharray="0 30 18 100"/><path d="M-20,-24 Q2,-60 24,-24" stroke="#2b2b33" stroke-width="16" fill="none" stroke-dasharray="0 10 9 100"/><g class="leg " transform="rotate(0 -22 -24)"><rect x="-25.75" y="-24" width="7.5" height="24" rx="3.75" fill="#ffffff" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-23" cy="-2" rx="4.95" ry="3" fill="#ffffff" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg " transform="rotate(0 18 -24)"><rect x="14.25" y="-24" width="7.5" height="24" rx="3.75" fill="#ffffff" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="17" cy="-2" rx="4.95" ry="3" fill="#ffffff" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.1"/></g><g transform="translate(-28 -30) rotate(-12) scale(0.78) translate(0 24)"><defs><clipPath id="sr1h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#e8913a" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#2b2b33" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#fbf6ee" stroke="#c9b9a3" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#sr1h)"><ellipse cx="-15" cy="-38" rx="15" ry="12" fill="#e8913a"/><ellipse cx="17" cy="-36" rx="12" ry="11" fill="#2b2b33"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#ffffff"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#7ac77d"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#7ac77d"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/><ellipse cx="0" cy="-11.5" rx="4.2" ry="5.2" fill="#b8475f"/><ellipse cx="0" cy="-9.5" rx="2.4" ry="2" fill="#f08aa0"/></g><g class="puff"><circle cx="-33" cy="-24" r="2.6"/><circle cx="-40" cy="-29" r="4.2"/><circle cx="-47" cy="-33" r="6"/><circle cx="-54" cy="-31" r="5"/><circle cx="-51" cy="-38" r="5"/></g></g></g></g></g><g class="zz"><text x="24" y="-46" font-size="13" font-weight="800" fill="#cfc3ff" font-family="sans-serif">z</text><text x="33" y="-57" font-size="10" font-weight="800" fill="#cfc3ff" font-family="sans-serif">z</text></g></svg><svg data-p="lie" class="cat c2" viewBox="-54 -88 108 94" xmlns="http://www.w3.org/2000/svg"><ellipse cx="0" cy="1.5" rx="46" ry="3.5" fill="#000" opacity=".25"/><g class="pose"><g class="pz lie"><defs><clipPath id="lc2b"><path d="M-40.0,0.0 C-46.0,-22.0 -30.0,-40.0 -4.0,-41.0 C24.0,-42.0 48.0,-30.0 46.0,0.0 Z"/></clipPath><clipPath id="lc2h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M-40.0,0.0 C-46.0,-22.0 -30.0,-40.0 -4.0,-41.0 C24.0,-42.0 48.0,-30.0 46.0,0.0 Z" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6"/><path d="M-30.0,-34.0 C-16.0,-40.0 10.0,-41.0 28.0,-34.0" stroke="#fff" stroke-opacity=".18" stroke-width="5" fill="none" stroke-linecap="round"/><g clip-path="url(#lc2b)"><path d="M-27.0,-44.0 q3,10 1,18" stroke="#5d6670" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M-15.0,-44.0 q3,10 1,18" stroke="#5d6670" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M-3.0,-44.0 q3,10 1,18" stroke="#5d6670" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M9.0,-44.0 q3,10 1,18" stroke="#5d6670" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M21.0,-44.0 q3,10 1,18" stroke="#5d6670" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M31.0,-44.0 q3,10 1,18" stroke="#5d6670" stroke-width="3.4" fill="none" stroke-linecap="round"/></g><path d="M42.0,-10.0 C50.0,0.0 36.0,1.0 20.0,0.5" stroke="#5d6670" stroke-opacity=".45" stroke-width="11.4" fill="none" stroke-linecap="round"/><path d="M42.0,-10.0 C50.0,0.0 36.0,1.0 20.0,0.5" stroke="#9aa3ad" stroke-width="9" fill="none" stroke-linecap="round"/><path d="M44.0,-2.0 l4,3 M36.0,-2.5 l1,5 M28.0,-2.5 l0,5" stroke="#5d6670" stroke-width="2.6" stroke-linecap="round"/><g class="head" transform="rotate(0 0 -6)"><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#lc2h)"><path d="M-6,-45 L-4.800000000000001,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M0,-45 L0.0,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M6,-45 L4.800000000000001,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M-25,-24 l7,1 M-25,-18 l6,2 M25,-24 l-7,1 M25,-18 l-6,2" stroke="#5d6670" stroke-width="2.4" stroke-linecap="round"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#d9dde2"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#e6c44f"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#e6c44f"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/></g><ellipse cx="-10" cy="-3.5" rx="9" ry="5" fill="#9aa3ad" stroke="#5d6670" stroke-width=".9" stroke-opacity=".4"/><path d="M-13,-1.5 v-2.2 M-7,-1.5 v-2.2" stroke="#5d6670" stroke-opacity=".45" stroke-width=".9" stroke-linecap="round"/><ellipse cx="10" cy="-3.5" rx="9" ry="5" fill="#9aa3ad" stroke="#5d6670" stroke-width=".9" stroke-opacity=".4"/><path d="M7,-1.5 v-2.2 M13,-1.5 v-2.2" stroke="#5d6670" stroke-opacity=".45" stroke-width=".9" stroke-linecap="round"/><path d="M0 -62 c-3 -4.5 -9 -1.5 -7 3 c1.5 3 7 6 7 6 c0 0 5.5 -3 7 -6 c2 -4.5 -4 -7.5 -7 -3z" fill="#ff8fb3" opacity=".9"/></g><g class="pz sit"><g transform="scale(0.86)"><path d="M18.0,-6.0 C46.0,-4.0 52.0,-30.0 38.0,-44.0" stroke="#9aa3ad" stroke-width="9.0" fill="none" stroke-linecap="round"/><defs><clipPath id="clipsi2"><ellipse cx="0.0" cy="-26.0" rx="25.0" ry="28.0"/><circle cx="0.0" cy="-62.0" r="24.0"/></clipPath></defs><ellipse cx="0.0" cy="-26.0" rx="25.0" ry="28.0" fill="#9aa3ad"/><path d="M-8.0,-80.0 L-21.0,-94.0 L-23.0,-70.0 Z" fill="#9aa3ad" stroke-linejoin="round" stroke="#9aa3ad" stroke-width="3.0"/><path d="M-11.0,-80.0 L-19.0,-89.0 L-20.0,-74.0 Z" fill="#f6a8b8"/><path d="M8.0,-80.0 L21.0,-94.0 L23.0,-70.0 Z" fill="#9aa3ad" stroke-linejoin="round" stroke="#9aa3ad" stroke-width="3.0"/><path d="M11.0,-80.0 L19.0,-89.0 L20.0,-74.0 Z" fill="#f6a8b8"/><circle cx="0.0" cy="-62.0" r="24.0" fill="#9aa3ad"/><g clip-path="url(#clipsi2)"><path d="M-7.0,-86.0 L-5.6,-76.0" stroke="#5d6670" stroke-width="3.2" stroke-linecap="round"/><path d="M0.0,-86.0 L0.0,-76.0" stroke="#5d6670" stroke-width="3.2" stroke-linecap="round"/><path d="M7.0,-86.0 L5.6,-76.0" stroke="#5d6670" stroke-width="3.2" stroke-linecap="round"/><path d="M-26.0,-30.0 q8.0,-3.0 12.0,2.0 M26.0,-30.0 q-8.0,-3.0 -12.0,2.0" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M-26.0,-18.0 q8.0,-3.0 12.0,2.0 M26.0,-18.0 q-8.0,-3.0 -12.0,2.0" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M-26.0,-6.0 q8.0,-3.0 12.0,2.0 M26.0,-6.0 q-8.0,-3.0 -12.0,2.0" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M-24.0,-60.0 l7.0,1.0 M-24.0,-54.0 l6.0,2.0 M24.0,-60.0 l-7.0,1.0 M24.0,-54.0 l-6.0,2.0" stroke="#5d6670" stroke-width="2.6" stroke-linecap="round"/></g><ellipse cx="0.0" cy="-20.0" rx="13.0" ry="18.0" fill="#d9dde2" opacity=".95"/><ellipse cx="0.0" cy="-53.0" rx="11.0" ry="8.0" fill="#d9dde2"/><ellipse cx="-9.0" cy="-2.0" rx="7.5" ry="5.0" fill="#9aa3ad" stroke="#5d6670" stroke-width="0.8" stroke-opacity=".35"/><ellipse cx="9.0" cy="-2.0" rx="7.5" ry="5.0" fill="#9aa3ad" stroke="#5d6670" stroke-width="0.8" stroke-opacity=".35"/><ellipse class="ey" cx="-9.0" cy="-64.0" rx="4.6" ry="5.6" fill="#e6c44f"/><path class="shut" d="M-13.5,-64.0 q4.5,3.6 9.0,0" stroke="#3a3040" stroke-width="1.6" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.0" cy="-63.5" rx="2.2" ry="4.0" fill="#1b1b22"/><circle cx="-10.6" cy="-66.0" r="1.5" fill="#fff"/></g><ellipse class="ey" cx="9.0" cy="-64.0" rx="4.6" ry="5.6" fill="#e6c44f"/><path class="shut" d="M4.5,-64.0 q4.5,3.6 9.0,0" stroke="#3a3040" stroke-width="1.6" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.0" cy="-63.5" rx="2.2" ry="4.0" fill="#1b1b22"/><circle cx="7.4" cy="-66.0" r="1.5" fill="#fff"/></g><ellipse cx="-16.0" cy="-55.0" rx="4.0" ry="2.4" fill="#ff8fa8" opacity=".55"/><ellipse cx="16.0" cy="-55.0" rx="4.0" ry="2.4" fill="#ff8fa8" opacity=".55"/><path d="M-2.6,-56.5 L2.6,-56.5 L0.0,-53.5 Z" fill="#f08aa0"/><path d="M0.0,-53.5 q-2.0,3.0 -4.5,1.5 M0.0,-53.5 q2.0,3.0 4.5,1.5" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/><path d="M-10.0,-54.0 l-14.0,-3.0 M-10.0,-52.0 l-14.0,1.5" stroke="#fff" stroke-opacity=".75" stroke-width="0.9" stroke-linecap="round"/><path d="M10.0,-54.0 l14.0,-3.0 M10.0,-52.0 l14.0,1.5" stroke="#fff" stroke-opacity=".75" stroke-width="0.9" stroke-linecap="round"/></g></g><g class="pz stand"><g class="fw"><g transform="scale(1.25)"><g class="tail"><path d="M30,-27 C42,-30 46,-42 41,-52" stroke="#5d6670" stroke-opacity=".45" stroke-width="9.4" fill="none" stroke-linecap="round"/><path d="M30,-27 C42,-30 46,-42 41,-52" stroke="#9aa3ad" stroke-width="7" fill="none" stroke-linecap="round"/></g><g opacity=".78"><g class="leg lb" transform="rotate(0 -12 -20)"><rect x="-16.0" y="-20" width="8" height="20" rx="4.0" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-13" cy="-2" rx="5.2" ry="3" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg la" transform="rotate(0 22 -20)"><rect x="18.0" y="-20" width="8" height="20" rx="4.0" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="21" cy="-2" rx="5.2" ry="3" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.1"/></g></g><ellipse cx="6" cy="-26" rx="28" ry="13.5" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6"/><defs><clipPath id="sb2"><ellipse cx="6" cy="-26" rx="28" ry="13.5" transform="rotate(0 6 -26)"/></clipPath></defs><g clip-path="url(#sb2)"><path d="M-15.599999999999998,-41.5 q3,8.1 1,14.850000000000001" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M-7.1999999999999975,-41.5 q3,8.1 1,14.850000000000001" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M1.2000000000000028,-41.5 q3,8.1 1,14.850000000000001" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M9.600000000000001,-41.5 q3,8.1 1,14.850000000000001" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M18.000000000000004,-41.5 q3,8.1 1,14.850000000000001" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M26.400000000000002,-41.5 q3,8.1 1,14.850000000000001" stroke="#5d6670" stroke-width="3.2" fill="none" stroke-linecap="round"/></g><g class="leg la" transform="rotate(0 -18 -20)"><rect x="-22.0" y="-20" width="8" height="20" rx="4.0" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-19" cy="-2" rx="5.2" ry="3" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg lb" transform="rotate(0 16 -20)"><rect x="12.0" y="-20" width="8" height="20" rx="4.0" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="15" cy="-2" rx="5.2" ry="3" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.1"/></g><g class="hd"><g transform="translate(-22 -36) rotate(0) scale(0.7) translate(0 24)"><defs><clipPath id="st2h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#st2h)"><path d="M-6,-45 L-4.800000000000001,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M0,-45 L0.0,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M6,-45 L4.800000000000001,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M-25,-24 l7,1 M-25,-18 l6,2 M25,-24 l-7,1 M25,-18 l-6,2" stroke="#5d6670" stroke-width="2.4" stroke-linecap="round"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#d9dde2"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#e6c44f"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#e6c44f"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/></g></g></g></g></g><g class="pz str"><g class="fw"><g transform="scale(1.25)"><path d="M24,-30 C34,-40 34,-52 28,-58" stroke="#5d6670" stroke-opacity=".45" stroke-width="9.4" fill="none" stroke-linecap="round"/><path d="M24,-30 C34,-40 34,-52 28,-58" stroke="#9aa3ad" stroke-width="7" fill="none" stroke-linecap="round"/><g opacity=".78"><g class="leg " transform="rotate(0 -16 -24)"><rect x="-19.75" y="-24" width="7.5" height="24" rx="3.75" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-17" cy="-2" rx="4.95" ry="3" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg " transform="rotate(0 24 -24)"><rect x="20.25" y="-24" width="7.5" height="24" rx="3.75" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="23" cy="-2" rx="4.95" ry="3" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.1"/></g></g><path d="M-20,-24 Q2,-60 24,-24" stroke="#5d6670" stroke-opacity=".45" stroke-width="22.4" fill="none" stroke-linecap="round"/><path d="M-20,-24 Q2,-60 24,-24" stroke="#9aa3ad" stroke-width="20" fill="none" stroke-linecap="round"/><path d="M-20,-24 Q2,-60 24,-24" stroke="#5d6670" stroke-width="14" fill="none" stroke-dasharray="3 8" stroke-dashoffset="-14" opacity=".9"/><g class="leg " transform="rotate(0 -22 -24)"><rect x="-25.75" y="-24" width="7.5" height="24" rx="3.75" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-23" cy="-2" rx="4.95" ry="3" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg " transform="rotate(0 18 -24)"><rect x="14.25" y="-24" width="7.5" height="24" rx="3.75" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="17" cy="-2" rx="4.95" ry="3" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.1"/></g><g transform="translate(-28 -30) rotate(-12) scale(0.7) translate(0 24)"><defs><clipPath id="sr2h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#9aa3ad" stroke="#5d6670" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#sr2h)"><path d="M-6,-45 L-4.800000000000001,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M0,-45 L0.0,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M6,-45 L4.800000000000001,-36" stroke="#5d6670" stroke-width="3" stroke-linecap="round"/><path d="M-25,-24 l7,1 M-25,-18 l6,2 M25,-24 l-7,1 M25,-18 l-6,2" stroke="#5d6670" stroke-width="2.4" stroke-linecap="round"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#d9dde2"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#e6c44f"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#e6c44f"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/><ellipse cx="0" cy="-11.5" rx="4.2" ry="5.2" fill="#b8475f"/><ellipse cx="0" cy="-9.5" rx="2.4" ry="2" fill="#f08aa0"/></g><g class="puff"><circle cx="-33" cy="-24" r="2.6"/><circle cx="-40" cy="-29" r="4.2"/><circle cx="-47" cy="-33" r="6"/><circle cx="-54" cy="-31" r="5"/><circle cx="-51" cy="-38" r="5"/></g></g></g></g></g><g class="zz"><text x="24" y="-46" font-size="13" font-weight="800" fill="#cfc3ff" font-family="sans-serif">z</text><text x="33" y="-57" font-size="10" font-weight="800" fill="#cfc3ff" font-family="sans-serif">z</text></g></svg><svg data-p="lie" class="cat c3" viewBox="-54 -88 108 94" xmlns="http://www.w3.org/2000/svg"><ellipse cx="0" cy="1.5" rx="46" ry="3.5" fill="#000" opacity=".25"/><g class="pose"><g class="pz lie"><defs><clipPath id="lc3b"><path d="M-40.0,0.0 C-46.0,-22.0 -30.0,-40.0 -4.0,-41.0 C24.0,-42.0 48.0,-30.0 46.0,0.0 Z"/></clipPath><clipPath id="lc3h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M-40.0,0.0 C-46.0,-22.0 -30.0,-40.0 -4.0,-41.0 C24.0,-42.0 48.0,-30.0 46.0,0.0 Z" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6"/><path d="M-30.0,-34.0 C-16.0,-40.0 10.0,-41.0 28.0,-34.0" stroke="#fff" stroke-opacity=".18" stroke-width="5" fill="none" stroke-linecap="round"/><g clip-path="url(#lc3b)"><path d="M-27.0,-44.0 q3,10 1,18" stroke="#e2a35e" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M-15.0,-44.0 q3,10 1,18" stroke="#e2a35e" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M-3.0,-44.0 q3,10 1,18" stroke="#e2a35e" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M9.0,-44.0 q3,10 1,18" stroke="#e2a35e" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M21.0,-44.0 q3,10 1,18" stroke="#e2a35e" stroke-width="3.4" fill="none" stroke-linecap="round"/><path d="M31.0,-44.0 q3,10 1,18" stroke="#e2a35e" stroke-width="3.4" fill="none" stroke-linecap="round"/></g><path d="M42.0,-10.0 C50.0,0.0 36.0,1.0 20.0,0.5" stroke="#e2a35e" stroke-opacity=".45" stroke-width="11.4" fill="none" stroke-linecap="round"/><path d="M42.0,-10.0 C50.0,0.0 36.0,1.0 20.0,0.5" stroke="#f6c98b" stroke-width="9" fill="none" stroke-linecap="round"/><path d="M44.0,-2.0 l4,3 M36.0,-2.5 l1,5 M28.0,-2.5 l0,5" stroke="#e2a35e" stroke-width="2.6" stroke-linecap="round"/><g class="head" transform="rotate(-8 0 -6)"><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#lc3h)"><path d="M-6,-45 L-4.800000000000001,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M0,-45 L0.0,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M6,-45 L4.800000000000001,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M-25,-24 l7,1 M-25,-18 l6,2 M25,-24 l-7,1 M25,-18 l-6,2" stroke="#e2a35e" stroke-width="2.4" stroke-linecap="round"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#fff3df"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#5fb7e6"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#5fb7e6"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/></g><ellipse cx="-10" cy="-3.5" rx="9" ry="5" fill="#fff3df" stroke="#e2a35e" stroke-width=".9" stroke-opacity=".4"/><path d="M-13,-1.5 v-2.2 M-7,-1.5 v-2.2" stroke="#e2a35e" stroke-opacity=".45" stroke-width=".9" stroke-linecap="round"/><ellipse cx="10" cy="-3.5" rx="9" ry="5" fill="#fff3df" stroke="#e2a35e" stroke-width=".9" stroke-opacity=".4"/><path d="M7,-1.5 v-2.2 M13,-1.5 v-2.2" stroke="#e2a35e" stroke-opacity=".45" stroke-width=".9" stroke-linecap="round"/></g><g class="pz sit"><g transform="scale(0.86)"><path d="M18.0,-6.0 C46.0,-4.0 52.0,-30.0 38.0,-44.0" stroke="#f6c98b" stroke-width="9.0" fill="none" stroke-linecap="round"/><path d="M40.0,-20.0 l7.0,-2.0 M44.0,-31.0 l7.0,1.0" stroke="#e2a35e" stroke-width="3.0" stroke-linecap="round"/><defs><clipPath id="clipsi3"><ellipse cx="0.0" cy="-26.0" rx="25.0" ry="28.0"/><circle cx="0.0" cy="-62.0" r="24.0"/></clipPath></defs><ellipse cx="0.0" cy="-26.0" rx="25.0" ry="28.0" fill="#f6c98b"/><path d="M-8.0,-80.0 L-21.0,-94.0 L-23.0,-70.0 Z" fill="#f6c98b" stroke-linejoin="round" stroke="#f6c98b" stroke-width="3.0"/><path d="M-11.0,-80.0 L-19.0,-89.0 L-20.0,-74.0 Z" fill="#f6a8b8"/><path d="M8.0,-80.0 L21.0,-94.0 L23.0,-70.0 Z" fill="#f6c98b" stroke-linejoin="round" stroke="#f6c98b" stroke-width="3.0"/><path d="M11.0,-80.0 L19.0,-89.0 L20.0,-74.0 Z" fill="#f6a8b8"/><circle cx="0.0" cy="-62.0" r="24.0" fill="#f6c98b"/><g clip-path="url(#clipsi3)"><path d="M-7.0,-86.0 L-5.6,-76.0" stroke="#e2a35e" stroke-width="3.2" stroke-linecap="round"/><path d="M0.0,-86.0 L0.0,-76.0" stroke="#e2a35e" stroke-width="3.2" stroke-linecap="round"/><path d="M7.0,-86.0 L5.6,-76.0" stroke="#e2a35e" stroke-width="3.2" stroke-linecap="round"/><path d="M-26.0,-30.0 q8.0,-3.0 12.0,2.0 M26.0,-30.0 q-8.0,-3.0 -12.0,2.0" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M-26.0,-18.0 q8.0,-3.0 12.0,2.0 M26.0,-18.0 q-8.0,-3.0 -12.0,2.0" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M-26.0,-6.0 q8.0,-3.0 12.0,2.0 M26.0,-6.0 q-8.0,-3.0 -12.0,2.0" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M-24.0,-60.0 l7.0,1.0 M-24.0,-54.0 l6.0,2.0 M24.0,-60.0 l-7.0,1.0 M24.0,-54.0 l-6.0,2.0" stroke="#e2a35e" stroke-width="2.6" stroke-linecap="round"/></g><ellipse cx="0.0" cy="-20.0" rx="13.0" ry="18.0" fill="#fff3df" opacity=".95"/><ellipse cx="0.0" cy="-53.0" rx="11.0" ry="8.0" fill="#fff3df"/><ellipse cx="-9.0" cy="-2.0" rx="7.5" ry="5.0" fill="#fff3df" stroke="#e2a35e" stroke-width="0.8" stroke-opacity=".35"/><ellipse cx="9.0" cy="-2.0" rx="7.5" ry="5.0" fill="#fff3df" stroke="#e2a35e" stroke-width="0.8" stroke-opacity=".35"/><ellipse class="ey" cx="-9.0" cy="-64.0" rx="4.6" ry="5.6" fill="#5fb7e6"/><path class="shut" d="M-13.5,-64.0 q4.5,3.6 9.0,0" stroke="#3a3040" stroke-width="1.6" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.0" cy="-63.5" rx="2.2" ry="4.0" fill="#1b1b22"/><circle cx="-10.6" cy="-66.0" r="1.5" fill="#fff"/></g><ellipse class="ey" cx="9.0" cy="-64.0" rx="4.6" ry="5.6" fill="#5fb7e6"/><path class="shut" d="M4.5,-64.0 q4.5,3.6 9.0,0" stroke="#3a3040" stroke-width="1.6" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.0" cy="-63.5" rx="2.2" ry="4.0" fill="#1b1b22"/><circle cx="7.4" cy="-66.0" r="1.5" fill="#fff"/></g><ellipse cx="-16.0" cy="-55.0" rx="4.0" ry="2.4" fill="#ff8fa8" opacity=".55"/><ellipse cx="16.0" cy="-55.0" rx="4.0" ry="2.4" fill="#ff8fa8" opacity=".55"/><path d="M-2.6,-56.5 L2.6,-56.5 L0.0,-53.5 Z" fill="#f08aa0"/><path d="M0.0,-53.5 q-2.0,3.0 -4.5,1.5 M0.0,-53.5 q2.0,3.0 4.5,1.5" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/><path d="M-10.0,-54.0 l-14.0,-3.0 M-10.0,-52.0 l-14.0,1.5" stroke="#fff" stroke-opacity=".75" stroke-width="0.9" stroke-linecap="round"/><path d="M10.0,-54.0 l14.0,-3.0 M10.0,-52.0 l14.0,1.5" stroke="#fff" stroke-opacity=".75" stroke-width="0.9" stroke-linecap="round"/></g></g><g class="pz stand"><g class="fw"><g transform="scale(1.25)"><g class="tail"><path d="M30,-27 C42,-30 46,-42 41,-52" stroke="#e2a35e" stroke-opacity=".45" stroke-width="9.4" fill="none" stroke-linecap="round"/><path d="M30,-27 C42,-30 46,-42 41,-52" stroke="#f6c98b" stroke-width="7" fill="none" stroke-linecap="round"/></g><g opacity=".78"><g class="leg lb" transform="rotate(0 -12 -20)"><rect x="-16.0" y="-20" width="8" height="20" rx="4.0" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-13" cy="-2" rx="5.2" ry="3" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg la" transform="rotate(0 22 -20)"><rect x="18.0" y="-20" width="8" height="20" rx="4.0" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="21" cy="-2" rx="5.2" ry="3" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.1"/></g></g><ellipse cx="6" cy="-26" rx="28" ry="13.5" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6"/><defs><clipPath id="sb3"><ellipse cx="6" cy="-26" rx="28" ry="13.5" transform="rotate(0 6 -26)"/></clipPath></defs><g clip-path="url(#sb3)"><path d="M-15.599999999999998,-41.5 q3,8.1 1,14.850000000000001" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M-7.1999999999999975,-41.5 q3,8.1 1,14.850000000000001" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M1.2000000000000028,-41.5 q3,8.1 1,14.850000000000001" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M9.600000000000001,-41.5 q3,8.1 1,14.850000000000001" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M18.000000000000004,-41.5 q3,8.1 1,14.850000000000001" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/><path d="M26.400000000000002,-41.5 q3,8.1 1,14.850000000000001" stroke="#e2a35e" stroke-width="3.2" fill="none" stroke-linecap="round"/></g><g class="leg la" transform="rotate(0 -18 -20)"><rect x="-22.0" y="-20" width="8" height="20" rx="4.0" fill="#fff3df" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-19" cy="-2" rx="5.2" ry="3" fill="#fff3df" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg lb" transform="rotate(0 16 -20)"><rect x="12.0" y="-20" width="8" height="20" rx="4.0" fill="#fff3df" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="15" cy="-2" rx="5.2" ry="3" fill="#fff3df" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.1"/></g><g class="hd"><g transform="translate(-22 -36) rotate(0) scale(0.78) translate(0 24)"><defs><clipPath id="st3h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#st3h)"><path d="M-6,-45 L-4.800000000000001,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M0,-45 L0.0,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M6,-45 L4.800000000000001,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M-25,-24 l7,1 M-25,-18 l6,2 M25,-24 l-7,1 M25,-18 l-6,2" stroke="#e2a35e" stroke-width="2.4" stroke-linecap="round"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#fff3df"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#5fb7e6"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#5fb7e6"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/></g></g></g></g></g><g class="pz str"><g class="fw"><g transform="scale(1.25)"><path d="M24,-30 C34,-40 34,-52 28,-58" stroke="#e2a35e" stroke-opacity=".45" stroke-width="9.4" fill="none" stroke-linecap="round"/><path d="M24,-30 C34,-40 34,-52 28,-58" stroke="#f6c98b" stroke-width="7" fill="none" stroke-linecap="round"/><g opacity=".78"><g class="leg " transform="rotate(0 -16 -24)"><rect x="-19.75" y="-24" width="7.5" height="24" rx="3.75" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-17" cy="-2" rx="4.95" ry="3" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg " transform="rotate(0 24 -24)"><rect x="20.25" y="-24" width="7.5" height="24" rx="3.75" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="23" cy="-2" rx="4.95" ry="3" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.1"/></g></g><path d="M-20,-24 Q2,-60 24,-24" stroke="#e2a35e" stroke-opacity=".45" stroke-width="22.4" fill="none" stroke-linecap="round"/><path d="M-20,-24 Q2,-60 24,-24" stroke="#f6c98b" stroke-width="20" fill="none" stroke-linecap="round"/><path d="M-20,-24 Q2,-60 24,-24" stroke="#e2a35e" stroke-width="14" fill="none" stroke-dasharray="3 8" stroke-dashoffset="-14" opacity=".9"/><g class="leg " transform="rotate(0 -22 -24)"><rect x="-25.75" y="-24" width="7.5" height="24" rx="3.75" fill="#fff3df" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="-23" cy="-2" rx="4.95" ry="3" fill="#fff3df" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.1"/></g><g class="leg " transform="rotate(0 18 -24)"><rect x="14.25" y="-24" width="7.5" height="24" rx="3.75" fill="#fff3df" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.3"/><ellipse cx="17" cy="-2" rx="4.95" ry="3" fill="#fff3df" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.1"/></g><g transform="translate(-28 -30) rotate(-12) scale(0.78) translate(0 24)"><defs><clipPath id="sr3h"><ellipse cx="0" cy="-24" rx="25" ry="20.5"/></clipPath></defs><path d="M-8,-40 Q-17,-55 -22,-50 Q-25,-40 -21,-31 Z" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M-11,-40 Q-17,-50 -20,-47 Q-22,-40 -19,-34 Z" fill="#f6a8b8"/><path d="M8,-40 Q17,-55 22,-50 Q25,-40 21,-31 Z" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6" stroke-linejoin="round"/><path d="M11,-40 Q17,-50 20,-47 Q22,-40 19,-34 Z" fill="#f6a8b8"/><ellipse cx="0" cy="-24" rx="25" ry="20.5" fill="#f6c98b" stroke="#e2a35e" stroke-opacity=".45" stroke-width="1.6"/><g clip-path="url(#sr3h)"><path d="M-6,-45 L-4.800000000000001,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M0,-45 L0.0,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M6,-45 L4.800000000000001,-36" stroke="#e2a35e" stroke-width="3" stroke-linecap="round"/><path d="M-25,-24 l7,1 M-25,-18 l6,2 M25,-24 l-7,1 M25,-18 l-6,2" stroke="#e2a35e" stroke-width="2.4" stroke-linecap="round"/></g><ellipse cx="0" cy="-15" rx="11.5" ry="7.5" fill="#fff3df"/><ellipse class="ey" cx="-9.5" cy="-25" rx="4.4" ry="5" fill="#5fb7e6"/><path class="shut" d="M-14.1,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="-9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="-11.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="-16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M-10,-16 l-15,-3 M-10,-14 l-15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><ellipse class="ey" cx="9.5" cy="-25" rx="4.4" ry="5" fill="#5fb7e6"/><path class="shut" d="M4.9,-25 q4.6,3.4 9.2,0" stroke="#3a3040" stroke-width="1.7" fill="none" stroke-linecap="round"/><g class="pu"><ellipse cx="9.5" cy="-24.6" rx="2.1" ry="3.6" fill="#1b1b22"/><circle cx="8.0" cy="-26.8" r="1.4" fill="#fff"/></g><ellipse cx="16.5" cy="-16.5" rx="4" ry="2.3" fill="#ff8fa8" opacity=".55"/><path d="M10,-16 l15,-3 M10,-14 l15,1.5" stroke="#fff" stroke-opacity=".7" stroke-width=".9" stroke-linecap="round"/><path d="M-2.5,-18.6 L2.5,-18.6 L0,-15.8 Z" fill="#f08aa0"/><path d="M0,-15.8 q-2,2.8 -4.3,1.4 M0,-15.8 q2,2.8 4.3,1.4" stroke="#5a4a4a" stroke-width="1.1" fill="none" stroke-linecap="round"/><ellipse cx="0" cy="-11.5" rx="4.2" ry="5.2" fill="#b8475f"/><ellipse cx="0" cy="-9.5" rx="2.4" ry="2" fill="#f08aa0"/></g><g class="puff"><circle cx="-33" cy="-24" r="2.6"/><circle cx="-40" cy="-29" r="4.2"/><circle cx="-47" cy="-33" r="6"/><circle cx="-54" cy="-31" r="5"/><circle cx="-51" cy="-38" r="5"/></g></g></g></g></g><g class="zz"><text x="24" y="-46" font-size="13" font-weight="800" fill="#cfc3ff" font-family="sans-serif">z</text><text x="33" y="-57" font-size="10" font-weight="800" fill="#cfc3ff" font-family="sans-serif">z</text></g></svg></div><div class="beastbar"><button type="button" class="beastbtn" id="beastbtn">🐾 Unleash the beasts</button></div>
<button id="upd" onclick="doUpdate()">✨ Update available, click to install</button><div class="ver" id="ver"></div>
<div class="modal" id="smodal"><div class="card">
 <h3 style="margin:0 0 6px">⚙ Settings</h3>
 <label style="display:flex;gap:10px;align-items:center;margin:8px 0 4px;cursor:pointer"><input type="checkbox" id="crowdon" onchange="localStorage.crowdOff=this.checked?'':'1';torrents()"><span>👥 Show what others on a shared seedbox recently added <span class="muted">(only appears if your seedbox is shared)</span></span></label>
 <div class="lbl">🔍 Tracker search (Prowlarr)</div>
 <div class="pxbox"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><button class="btn go2 pxgo" onclick="pxSetup()">⚡ Set up Prowlarr for me</button><span class="muted pxhint">Finds Prowlarr on this PC, or installs it, and connects it. No keys to copy.</span></div>
 <div class="pxstat"></div>
 <details class="pxwhy"><summary>Running Prowlarr on this PC</summary><div class="muted">Prowlarr only talks to the indexer websites you add to it, over HTTPS, to search them. Downloads still happen on your seedbox, not on this PC. Prefer to keep it on a different computer? Enter its address and API key instead.</div></details></div>
 <div class="muted" style="margin:10px 0 6px">Or use a Prowlarr that's on another PC:</div>
 <div class="muted" style="margin-bottom:6px">Prowlarr address (we guessed your main PC's address)</div>
 <input id="s_url" style="width:100%;padding:9px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)">
 <div class="muted" style="margin:10px 0 6px">Prowlarr API key (Prowlarr → Settings → General → API Key) <span id="s_has"></span></div>
 <input id="s_key" type="password" placeholder="paste to set or change" style="width:100%;padding:9px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)">
 <div class="lbl">📥 Seedbox download folder per library</div>
 <div class="muted" style="margin-bottom:6px">Where Get and dropped torrents save on the seedbox (e.g. /files/Downloads/Movies). Empty = your torrent app's default.</div>
 <div id="s_dirs"></div>
 <div class="lbl">🛟 Keep Plex running</div>
 <label style="display:flex;gap:8px;align-items:center;cursor:pointer"><input type="checkbox" id="pw_on" onchange="setPlexWatch(this.checked)" style="accent-color:var(--plex)"> Restart Plex Media Server by itself if it crashes, closes or freezes</label>
 <div id="pw_stat" class="muted" style="margin:6px 0 2px"></div>
 <div id="pw_log" class="muted" style="font-size:12px"></div>
 <div class="lbl">✨ Automatic updates</div>
 <div class="muted" style="margin-bottom:6px">Update source (Claude will tell you what to put here)</div>
 <input id="s_upd" style="width:100%;padding:9px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)">
 <div id="s_msg" style="margin-top:10px"></div>
 <div class="acts"><button class="btn" onclick="$('smodal').classList.remove('show')">Close</button><button class="btn go2" onclick="saveSettings()">Save</button></div>
</div></div>
<div class="modal" id="fmodal" onclick="if(event.target==this)closeMMiss()"><div class="card">
 <div class="mhead"><h3>🎬 Missing movies</h3><span class="muted" id="fwhen"></span><button class="btn go2" id="frun" onclick="mmRun()">Check my collections</button><button class="btn" onclick="closeMMiss()">Close</button></div>
 <div class="frole" id="frole"></div>
 <div class="mpick"><input id="fq" placeholder="A series, franchise, director or actor..." autocomplete="off" onkeydown="if(event.key=='Enter')mmSearch()"><button class="btn" onclick="mmSearch()">Search</button></div>
 <div id="fbody"></div>
</div></div>
<div class="modal" id="mmodal" onclick="if(event.target==this)closeMissing()"><div class="card">
 <div class="mhead"><h3>📺 Missing episodes</h3><span class="muted" id="mwhen"></span><button class="btn go2" id="mrun" onclick="missRun()">Check all TV shows</button><button class="btn" onclick="closeMissing()">Close</button></div>
 <div class="mpick"><input id="mshow" list="mshows" placeholder="Or pick one show: type its name..." autocomplete="off" onkeydown="if(event.key=='Enter')missPick()"><datalist id="mshows"></datalist><button class="btn" onclick="missPick()">Check this show</button></div>
 <div id="mbody"></div>
</div></div>
<div class="modal" id="modal"><div class="card">
 <h3 style="margin:0">Ready to move to your Plex PC?</h3>
 <div class="fromto">
  <div class="box a"><h4>☁ From Seedbox</h4><div id="mfrom"></div></div>
  <div class="ar">➜</div>
  <div class="box b"><h4>🖥 To Plex PC</h4><div id="mto"></div></div>
 </div>
 <div id="mwarn"></div>
 <div class="muted">Copies only. Nothing on the seedbox is touched, and existing files on the Plex PC are skipped, never overwritten.</div>
 <div class="acts"><button class="btn" onclick="closeConfirm()">Cancel</button><button class="btn go2" id="mgo" onclick="doCopy()">➜ Copy to Plex PC</button></div>
</div></div>
<script>
let cur="",root="",picked=new Map(),libs=[],lib=null,folder="",tors=new Map(),lastEntries=null,showPaused=false,pendingCheck=null,openJ=new Set(),openM=new Set();
const fmt=n=>{const u=["B","KB","MB","GB","TB"];let i=0;while(n>=1024&&i<4){n/=1024;i++}return (i?n.toFixed(1):n)+" "+u[i]};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const $=id=>document.getElementById(id);
async function api(url,opt){let r=await fetch(url,opt);if(r.status==401){await askPin();r=await fetch(url,opt)}if(!r.ok){let t=await r.text();const m=t.match(/<p>(.*?)<\/p>/s);t=m?m[1]:t;const ta=document.createElement("textarea");ta.innerHTML=t;throw new Error(ta.value)}return r.json()}
async function askPin(){const pin=prompt("Access PIN");await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pin})})}
const libEmoji=n=>{n=n.toLowerCase();return n.includes("movie")?"🎬":n.includes("tv")||n.includes("show")?"📺":n.includes("anime")?"🍥":n.includes("audio")||n.includes("book")?"🎧":n.includes("music")?"🎵":"📁"};
async function init(){
 const c=await api("/api/config");root=c.root;libs=c.libraries;
 $("libs").innerHTML=libs.map((l,i)=>`<div class="lib" data-i="${i}" onclick="pickLib(${i})"><div class="e">${libEmoji(l.name)}</div><div class="t">${esc(l.name)}</div></div>`).join("");
 pickLib(0);
 load(c.start||root);setInterval(jobs,2000);jobs();
 if(false&&c.can_add){const d=$("drop");d.style.display="block";  /* drop zone retired: it couldn't confirm the destination folder */
  d.ondragover=e=>{if(window._dragPane)return;e.preventDefault();d.classList.add("over")};d.ondragleave=()=>d.classList.remove("over");
  d.ondrop=e=>{if(window._dragPane)return;e.preventDefault();d.classList.remove("over");sendTorrents(e.dataTransfer.files)}}
 torrents();setInterval(torrents,5000);
 try{const se=await api("/api/search_enabled");if(se.enabled){$("findpane").style.display="block";loadBrowse();loadIndexerNames()}else{$("nosearch").style.display="block";pxPoll(true)}}catch(e){}
 applyCols();try{paneInit()}catch(e){console.error("panel order",e)}if(localStorage.finOpen)$("findrawer").open=true;if(localStorage.wurl)$("wurl").value=localStorage.wurl;
 try{const w=JSON.parse(localStorage.wantLast||"null");if(w&&w.items){wantItems=w.items;wantD=w.d;wantSummary(wantItems.filter(i=>i.have).length)}}catch(e){}
 renderSortHead();autos();setInterval(autos,3000);
 checkUpdate();setInterval(checkUpdate,10*60*1000);plexPoll();setInterval(plexPoll,15000);
}
let lastResults=[];
const BCATS=[["movies","🎬","Movies"],["tv","📺","TV"],["anime","🍥","Anime"],["music","🎵","Music"],["audiobooks","🎧","Audiobooks"],["books","📚","Books"],["games","🎮","Games"],["apps","💾","Apps"]];
const BRANGES=[[1,"24 hrs"],[2,"2 days"],[3,"3 days"],[7,"1 week"],[14,"2 weeks"],[30,"1 month"]];
const BSORTS=[["seeders","Most seeded"],["grabs","Most snatched"],["new","Newest"]];
let bcat=localStorage.bcat||"movies",bdays=+(localStorage.bdays||1),bsort=localStorage.bsort||"seeders",browsing=true;
function renderDisc(){
 $("cats").innerHTML=BCATS.map(([k,e,n])=>`<button class="cat ${k==bcat?"on":""}" onclick="setB('cat','${k}')"><span class="o">${e}</span>${n}</button>`).join("");
 $("ranges").innerHTML=BRANGES.map(([d,n])=>`<button class="${d==bdays?"on":""}" onclick="setB('days',${d})">${n}</button>`).join("");
 $("sorts").innerHTML=BSORTS.map(([k,n])=>`<button class="${k==bsort?"on":""}" onclick="setB('sort','${k}')">${n}</button>`).join("");
 const c=BCATS.find(x=>x[0]==bcat),r=BRANGES.find(x=>x[0]==bdays);
 $("dtitle").textContent=(bsort=="new"?"Newest in ":"Top ")+c[2];$("dsub").textContent=`from the past ${r[1].replace("24 hrs","day").replace(/^1 /,"")}, on your trackers`;
}
function libForCat(k){const want={movies:"movie",tv:"tv",anime:"anime",music:"music",audiobooks:"audio",books:"book"}[k];if(!want)return -1;
 return libs.findIndex(l=>{const n=l.name.toLowerCase();return want=="tv"?(n.includes("tv")||n.includes("show")):want=="book"?n.includes("book")&&!n.includes("audio"):n.includes(want)})}
function setB(what,v){if(what=="cat"){bcat=v;localStorage.bcat=v;const i=libForCat(v);if(i>=0&&libs[i]!==lib)pickLib(i)}
 if(what=="days"){bdays=v;localStorage.bdays=v}if(what=="sort"){bsort=v;localStorage.bsort=v}renderDisc();loadBrowse()}
let browseSeq=0;
async function loadBrowse(refresh,quiet){
 browsing=true;$("disc").style.display="block";renderDisc();const my=++browseSeq;
 if(!quiet)$("sres").innerHTML=pixLoader("Pix is checking what's hot on your trackers…","Longer time ranges take a little longer",5);
 try{const d=await api("/api/browse?"+new URLSearchParams({cat:bcat,days:bdays,sort:bsort,...(refresh?{refresh:1}:{})}));if(my!=browseSeq||!browsing)return;
  showResults(d.results,true,d.note+(d.updating?(d.note?" · ":"")+"Showing results from "+Math.max(1,Math.round(d.age/60))+" min ago, updating…":""));
  clearTimeout(window._brT);if(d.updating&&(window._brN=(refresh?0:(window._brN||0))+1)<20)window._brT=setTimeout(()=>{if(my==browseSeq&&browsing)loadBrowse(false,true)},8000);else window._brN=0}
 catch(e){if(my==browseSeq)$("sres").innerHTML=`<div class="warn" style="padding:10px">${esc(e.message)}</div>`}
}
function ago(iso){let h=(Date.now()-new Date(iso))/36e5;if(isNaN(h))return"";h=Math.max(h,0);return h<1?Math.max(1,Math.round(h*60))+"m ago":h<48?Math.round(h)+"h ago":Math.round(h/24)+"d ago"}
function qual(n){const b=[],t=" "+n.replace(/[._]/g," ")+" ";
 if(/\b(2160p|4k|uhd)\b/i.test(t))b.push(["k4","4K"]);else if(/\b1080[pi]\b/i.test(t))b.push(["hd","1080p"]);else if(/\b720p\b/i.test(t))b.push(["hd7","720p"]);else if(/\b(480p|576p|dvdrip|sdtv)\b/i.test(t))b.push(["sd","SD"]);
 if(/\b(dv|dovi|dolby vision)\b/i.test(t))b.push(["fx","DV"]);else if(/\bhdr(10)?(\+|plus)?\b/i.test(t))b.push(["fx","HDR"]);
 if(/\bremux\b/i.test(t))b.push(["rx","REMUX"]);
 return b.length?`<span class="qb">${b.map(([c,x])=>`<i class="${c}">${x}</i>`).join("")}</span>`:""}
let wantItems=[],wantShow="missing";
function wantFile(f){if(!f)return;const r=new FileReader();r.onload=()=>{$("wtext").value=r.result;$("wurl").value="";wantCheck()};r.readAsText(f)}
async function wantCheck(){
 const text=$("wtext").value,useText=$("wtextwrap").style.display!="none"&&text.trim(),url=useText?"":$("wurl").value.trim();if(url)localStorage.wurl=url;
 $("wsum").innerHTML=pixLoader("Pix is reading your list and checking Plex…","Big lists take a minute",4);$("wres").innerHTML="";
 try{const d=await api("/api/wantlist",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url,text:useText?text:"",kind:$("wkind").value})});
  wantItems=d.items.map((x,i)=>({...x,n:i+1}));wantD={...d,items:null};wantSave();wantSummary(d.have);
 }catch(e){$("wsum").innerHTML=`<div class="warn" style="margin:10px 2px">${esc(e.message)}</div>`;if(/Ctrl\+A/.test(e.message)){$("wtextwrap").style.display="block";$("wtext").focus()}}
}
let wantD=null;
function wantSummary(have){const d=wantD;if(!d)return;const pct=d.total?Math.round(100*have/d.total):0;
  $("wsum").innerHTML=`<div class="wsum"><div class="wring" style="background:conic-gradient(var(--ok) ${pct}%,#253047 0)"><span>${pct}%</span></div>
   <div><b>You have ${have} of ${d.total}</b><div class="muted">${d.total-have} still to get · checked ${d.plex!=null?d.plex+" titles in Plex and ":""}${d.scanned} items in your Plex folders</div></div>
   <span style="flex:1"></span><div class="pills wtabs" id="wtabs"></div></div>`;renderWant()}
function wantSave(){try{localStorage.wantLast=JSON.stringify({items:wantItems,d:wantD})}catch(e){}}
function renderWant(){
 $("wtabs").innerHTML=[["missing","Missing"],["have","Have"],["all","All"]].map(([k,n])=>`<button class="${k==wantShow?"on":""}" onclick="wantShow='${k}';renderWant()">${n}</button>`).join("");
 const list=wantItems.filter(x=>wantShow=="all"||(wantShow=="have")==x.have);
 $("wres").innerHTML=list.length?`<div class="wlist">${list.map(x=>`<div class="wi ${x.have?"have":""}"><span class="n">${x.n}</span><span>${esc(x.title)} <span class="y">${x.year||""}</span>${x.close&&!x.have?`<span class="cl" title="Closest name in your library. If that's the same film, click Have it">≈ ${esc(x.close)}</span>`:""}</span>
  <span class="wb">${x.have?`<span class="badge inplex">🎬 ${x.manual?"Have it (marked)":x.where?"Have it · "+esc(x.where):"Have it"}</span><button class="btn sm mk" title="Not actually in Plex" onclick="wantMark(${x.n},false)">✕</button>`:`<button class="btn sm mk" title="I already have this" onclick="wantMark(${x.n},true)">✓ I have it</button><button class="btn sm cget" onclick='wantFind(${esc(JSON.stringify(x.title+(x.year?" "+x.year:"")))})'>🔍 Find</button>`}</span></div>`).join("")}</div>`:'<div class="muted" style="padding:8px">Nothing here.</div>'}
async function wantMark(n,have){const x=wantItems.find(i=>i.n==n);if(!x)return;
 try{await api("/api/wantlist/mark",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({title:x.title,year:x.year,have})});
  x.have=have;x.manual=true;wantSave();const h=wantItems.filter(i=>i.have).length;wantSummary(h)}catch(e){alert(e.message)}}
function wantFind(q){const st=colState();if(st.find){toggleCol("find")}
 const i=libForCat($("wkind").value=="tv"?"tv":"movies");if(i>=0&&libs[i]!==lib)pickLib(i);
 $("q").value=q;$("qcat").value=$("wkind").value=="tv"?"tv":"movies";doSearch();$("findpane").scrollIntoView({behavior:"smooth",block:"start"})}
let resSort="seeders",resRanked=false,resNote="";
const RSORT={seeders:(a,b)=>b.seeders-a.seeders||(b.grabs||0)-(a.grabs||0),grabs:(a,b)=>(b.grabs||0)-(a.grabs||0)||b.seeders-a.seeders,
 size:(a,b)=>b.size-a.size,new:(a,b)=>(b.date||"").localeCompare(a.date||"")};
let resDir=1;
function sortRes(k){if(k==resSort)resDir=-resDir;else resDir=1;resSort=k;if(browsing&&k!="size"){bsort=k;localStorage.bsort=k;renderDisc()}showResults(lastResults,resRanked,resNote,true)}
function showResults(list,ranked,note,keep){if(!keep&&browsing){resSort=bsort;resDir=1}resRanked=ranked;resNote=note||"";const cmp=RSORT[resSort]||RSORT.seeders;list=[...list].sort((a,b)=>cmp(a,b)*resDir);lastResults=list;
 const hd=[["size","Size"],["seeders","▲ Seeds"],["grabs","⤓ Snatched"]].map(([k,n])=>`<span class="${resSort==k?"on":""}" onclick="sortRes('${k}')" title="Click again to reverse">${n}${resSort==k?(resDir>0?" ▼":" ▲"):""}</span>`).join("");
 $("sres").innerHTML=(note?`<div class="muted" style="padding:6px 10px">${esc(note)}</div>`:"")+(list.length?`<div class="reshead ${ranked?"ranked":""}">${ranked?"<span class='l'>#</span>":""}<span class="l" style="cursor:pointer" onclick="sortRes('new')">${resSort=="new"?`<b style='color:var(--seed2)'>${resDir>0?"Newest first":"Oldest first"}</b>`:"Name · age"}</span>${hd}<span></span></div>`:"")+(list.length?list.map((r,i)=>`<div class="res ${ranked?"ranked":""}">${ranked?`<span class="rank">${i+1}</span>`:""}<div class="t"><div title="${esc(r.title)}">${qual(r.title)}${esc(r.title)}</div>
   <div class="meta"><span class="ix">${esc(r.indexer)}</span>${esc(r.cats.filter(Boolean).join(" · "))}${r.date?" · "+ago(r.date):""}</div></div>
   <span class="sz">${fmt(r.size)}</span><span class="seed" title="seeders / leechers">▲${r.seeders}</span><span class="grab" title="times snatched">⤓${r.grabs||0}</span>
   <span class="rget">${haveBadge(r.title)}<button class="get${haveDim(r.title)?" dim":""}" id="get${i}" onclick="grab(${i})" ${haveDim(r.title)?`title="${haveTip(r.title,"Get")}"`:""}>Get</button></span></div>`).join(""):'<div class="muted" style="padding:10px">Nothing here for that time range.</div>');
 qClearShow();checkInPlex(list.map(r=>r.title))}
function qClearShow(){$("qclear").style.display=($("q").value||!browsing)?"block":"none"}
function clearSearch(){$("q").value="";lastResults=[];loadBrowse();qClearShow();$("q").focus()}
function colState(){try{return JSON.parse(localStorage.collapsed||"{}")}catch(e){return{}}}
/* Panel order: drag the ⠿ handle or use ↑ ↓ to stack the left panels however you like */
function paneKey(el){return el.dataset.col||(el.id=="nosearch"?"find":el.id)}
function paneGroups(){const lc=document.querySelector(".leftcol");const g={},order=[];
 [...lc.children].forEach(el=>{if(el.tagName!="SECTION")return;const k=paneKey(el);if(!g[k]){g[k]=[];order.push(k)}g[k].push(el)});return {lc,g,order}}
function paneVisibleOrder(){return paneGroups().order}  /* Discover always shows one of its two panes */
function setPaneOrder(ord,flash){const {lc,g,order}=paneGroups();const full=ord.filter(k=>g[k]).concat(order.filter(k=>!ord.includes(k)));
 full.forEach(k=>g[k].forEach(el=>lc.appendChild(el)));localStorage.paneOrder=JSON.stringify(full);paneArrows();
 if(flash)(g[flash]||[]).forEach(el=>{el.classList.remove("moved");void el.offsetWidth;el.classList.add("moved")})}
function paneArrows(){const vis=paneVisibleOrder();document.querySelectorAll(".leftcol>section>.ph>.mv").forEach(m=>{const k=m.dataset.k,i=vis.indexOf(k);
 m.querySelector(".up").disabled=i<=0;m.querySelector(".dn").disabled=i<0||i>=vis.length-1})}
function paneMove(k,d){const vis=paneVisibleOrder(),i=vis.indexOf(k),j=i+d;if(i<0||j<0||j>=vis.length)return;
 const {order}=paneGroups();const a=order.indexOf(k),b=order.indexOf(vis[j]);order.splice(a,1);order.splice(b,0,k);setPaneOrder(order,k)}
function paneInit(){const {g}=paneGroups();
 Object.keys(g).forEach(k=>g[k].forEach(el=>{const ph=el.querySelector(":scope>.ph");if(!ph||ph.querySelector(".mv"))return;
  const m=document.createElement("span");m.className="mv";m.dataset.k=k;
  m.innerHTML='<button class="up" title="Move up">↑</button><button class="dn" title="Move down">↓</button><span class="grip" title="Drag to reorder" draggable="true">⠿</span>';
  m.addEventListener("click",e=>e.stopPropagation());
  m.querySelector(".up").onclick=()=>paneMove(k,-1);m.querySelector(".dn").onclick=()=>paneMove(k,1);
  const grip=m.querySelector(".grip");
  grip.addEventListener("dragstart",e=>{window._dragPane=k;e.dataTransfer.effectAllowed="move";try{e.dataTransfer.setData("text/plain",k);e.dataTransfer.setDragImage(el,30,20)}catch(_){}el.classList.add("dragging")});
  grip.addEventListener("dragend",()=>{window._dragPane=null;document.querySelectorAll(".leftcol>section").forEach(s=>s.classList.remove("dragging","dropbefore","dropafter"))});
  /* touch / pen: press the handle and slide */
  grip.addEventListener("pointerdown",e=>{if(e.pointerType=="mouse")return;e.preventDefault();window._dragPane=k;el.classList.add("dragging");
   const mv=ev=>paneHover(ev.clientY),up=ev=>{document.removeEventListener("pointermove",mv);document.removeEventListener("pointerup",up);paneDrop(ev.clientY)};
   document.addEventListener("pointermove",mv);document.addEventListener("pointerup",up)});
  ph.appendChild(m)}));
 const lc=document.querySelector(".leftcol");
 lc.addEventListener("dragover",e=>{if(!window._dragPane)return;e.preventDefault();e.dataTransfer.dropEffect="move";paneHover(e.clientY)});
 lc.addEventListener("drop",e=>{if(!window._dragPane)return;e.preventDefault();paneDrop(e.clientY)});
 let saved=[];try{saved=JSON.parse(localStorage.paneOrder||"[]")}catch(_){}
 if(saved.includes("seed")&&!saved.includes("act"))saved.splice(saved.indexOf("seed"),0,"act");
 setPaneOrder(saved)}
function paneTarget(y){const vis=[...document.querySelectorAll(".leftcol>section")].filter(s=>s.style.display!="none"&&paneKey(s)!=window._dragPane);
 for(const s of vis){const r=s.getBoundingClientRect();if(y<r.top+r.height/2)return {el:s,before:true}}
 return vis.length?{el:vis[vis.length-1],before:false}:null}
function paneHover(y){document.querySelectorAll(".leftcol>section").forEach(s=>s.classList.remove("dropbefore","dropafter"));
 const t=paneTarget(y);if(t)t.el.classList.add(t.before?"dropbefore":"dropafter")}
function paneDrop(y){const k=window._dragPane;const t=paneTarget(y);
 document.querySelectorAll(".leftcol>section").forEach(s=>s.classList.remove("dragging","dropbefore","dropafter"));window._dragPane=null;
 if(!k||!t)return;const {order}=paneGroups();order.splice(order.indexOf(k),1);let i=order.indexOf(paneKey(t.el));if(!t.before)i++;order.splice(i,0,k);setPaneOrder(order,k)}
function applyCols(){const st=colState();document.querySelectorAll("[data-col]").forEach(el=>el.classList.toggle("collapsed",!!st[el.dataset.col]))}
function toggleCol(k){const st=colState();st[k]=!st[k];localStorage.collapsed=JSON.stringify(st);applyCols()}
let indexers=null,searchSeq=0;
async function loadIndexerNames(){try{if(indexers===null)indexers=(await api("/api/indexers")).indexers;const n=indexers.map(i=>i.name).filter(Boolean);
 if(n.length)$("q").placeholder="🔍 Search "+(n.length<=3?n.join(" & "):n.slice(0,2).join(", ")+` + ${n.length-2} more`)+"..."}catch(e){}}
async function doSearch(){
 const q=$("q").value.trim();if(!q){clearSearch();return}
 browsing=false;browseSeq++;$("disc").style.display="none";const my=++searchSeq,cat=$("qcat").value;
 $("sres").innerHTML=pixLoader("Pix is searching your trackers…","",5);qClearShow();
 if(indexers===null){try{indexers=(await api("/api/indexers")).indexers}catch(e){indexers=[]}}
 const ixs=indexers.length>1?indexers:[{id:"",name:"your trackers"}];
 const st=Object.fromEntries(ixs.map(i=>[i.id,"⏳"]));let all=[],errs=[];const t0=Date.now();
 const status=()=>ixs.map(i=>`${esc(i.name)} ${st[i.id]}`).join(" · ");
 const paint=()=>{if(my!=searchSeq)return;showResults(all,false,status());if(!all.length&&Object.values(st).includes("⏳"))$("sres").innerHTML=`<div class="muted" style="padding:10px">🔎 ${status()}</div>`};
 await Promise.all(ixs.map(async i=>{
  try{const d=await api("/api/search?"+new URLSearchParams({q,cat,indexer:i.id}));all=all.concat(d.results);st[i.id]=`✓ ${d.results.length} (${d.cached?"instant":((Date.now()-t0)/1000).toFixed(1)+"s"})`}
  catch(e){st[i.id]="⚠";errs.push(`${i.name}: ${e.message}`)}
  paint()}));
 if(my==searchSeq&&!all.length&&errs.length)$("sres").innerHTML=`<div class="warn" style="padding:10px">${esc(errs.join(" · "))}</div>`;
}
const KIND_LABEL={movies:"a movie",tv:"a TV show",anime:"anime",music:"music",audiobooks:"an audiobook",books:"a book"};
function resultKind(r,rel){const c=(r.cats||[]).join(" ").toLowerCase();
 if(c.includes("anime"))return "anime";if(c.includes("audiobook"))return "audiobooks";if(c.includes("audio")||c.includes("music"))return "music";
 if(c.includes("tv"))return "tv";if(c.includes("movie"))return "movies";if(c.includes("book"))return "books";
 return rel?"tv":""}
async function grab(i){
 const r=lastResults[i];if(!folder){alert("Pick a drive on the Plex PC side first.");return}
 const rel=parseRelease(r.title),kc=resultKind(r,rel),kl=KIND_LABEL[kc]||"";
 let nolib="";if(kc){let ki=libForCat(kc);if(ki<0&&kc=="anime")ki=libForCat("tv");if(ki<0)nolib=`You don't have a ${kl} library, so it goes to ${lib.name}.`;else if(libs[ki]!==lib){pickLib(ki);await loadSubs()}}
 await autoPlace(r.title);
 const subfolder=subPath();
 const where=folder+(subfolder?"\\"+subfolder.replace(/\//g,"\\"):"");
 let sb="";try{const t=await api("/api/seedbox_target?"+new URLSearchParams({library:lib.name}));
  sb=t.kind=="folder"?`   ${t.where}`:t.kind=="default"?`   ${t.where||"your torrent app's default folder"} (no ${lib.name} folder set in ⚙ Settings)`:`   your torrent app's folder (sent via the watch folder ${t.where})`}catch(e){sb="   your torrent app's default folder"}
 const kind=nolib?`This looks like ${kl}. ${nolib}`:kc=="tv"&&rel?`This looks like a TV show (${rel.show}, season ${rel.season}), so it goes to ${lib.name}.`:kc?`This looks like ${kl}, so it goes to ${lib.name}.`:`This goes to your ${lib.name} library.`;
 if(!confirm(`Get "${r.title}" (${fmt(r.size)})?\n\n${kind}\n\n1. Downloads on your seedbox to:\n${sb}\n2. When finished, copies automatically to the Plex PC:\n   ${lib.name} → ${where}\n\nChange the library/drive on the right, or the seedbox folder in ⚙ Settings, if that's not right.`))return;
 const b=$("get"+i);b.disabled=true;b.textContent="...";$("mid").classList.add("dl");$("hubmsg").innerHTML="<b>⬇ Sending to the seedbox...</b>";hubLabel=["Sending to","seedbox"];updateGo();
 try{const d=await api("/api/grab",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url:r.url,title:r.title,library:lib.name,folder,subfolder})});
  b.textContent="✓";setTimeout(torrents,2000);autos();window.scrollTo({top:0,behavior:"smooth"});
 }catch(e){b.disabled=false;b.textContent="Get";alert(e.message)}
}
let lastJobs=[],lastAutos=[];
async function autos(){
 let d;try{d=await api("/api/auto")}catch(e){return}
 const sig=d.items.map(a=>a.id+a.status).join();const changed=window._autoSig!=null&&window._autoSig!=sig;window._autoSig=sig;
 lastAutos=d.items;renderNow();hub();if(changed)torrents();
}
function stepHtml(cls,ic,label,pct,mini){return `<div class="step ${cls}"><span class="ic">${ic}</span>${label}${mini?`<div class="mini"><div style="width:${pct||0}%"></div></div>`:""}</div>`}
function renderNow(){
 const cutoff=Date.now()/1000-6*3600,cards=[];
 const autoJobs=new Set(lastAutos.map(a=>a.job).filter(Boolean));
 for(const a of lastAutos){
  if(!(a.status=="downloading"||a.status=="copying"||a.added>cutoff))continue;
  const dl=a.status=="downloading",cp=a.status=="copying",ok=a.status=="copied",bad=a.status=="error",cx=a.status=="cancelled";
  const s1=dl?stepHtml("act","⬇",`On seedbox ${a.pct!=null?a.pct+"%":"(starting...)"}`+(a.down_rate?`<br><span class="muted">${fmt(a.down_rate)}/s</span>`:""),a.pct,true):stepHtml(cx?"":"ok","☁","Downloaded");
  const s2=cp?stepHtml("act cp","🚚",`Copying ${a.copy_pct||0}%`,a.copy_pct,true):ok?stepHtml("ok","🚚","Copied"):bad?stepHtml("bad","⚠️","Problem"):stepHtml("","🚚","Copy to Plex");
  const s3=ok?stepHtml("ok",libEmoji(a.library),"In Plex"):stepHtml("",libEmoji(a.library),a.library);
  cards.push({live:dl||cp,t:a.added,html:`<div class="nc ${dl||cp?"live":"fin"} ${cp?"cping":""}"><div class="tt" title="${esc(a.title||a.name)}">${dl?'<span class="livetag">DOWNLOADING</span>':cp?'<span class="livetag">COPYING</span>':""}${esc(a.name)}</div>
   <span class="x">${dl?`<span class="link" onclick="cancelAuto('${a.id}')">cancel</span>`:cx?'<span class="muted">cancelled</span>':""}</span>
   <div class="steps">${s1}<span class="ar">➜</span>${s2}<span class="ar">➜</span>${s3}</div>
   <div class="d">→ ${esc(a.dest)}${a.note&&!ok?" · "+esc(a.note):""}</div></div>`});
 }
 for(const j of lastJobs){
  if(autoJobs.has(j.id))continue;
  const live=j.status=="running"||j.status=="queued";if(!live&&(j.finished||0)<cutoff)continue;
  const pct=j.status=="done"?100:(j.bytes_total?Math.round(j.bytes_done/j.bytes_total*100):0);
  const name=j.items.length==1?j.items[0].split("/").pop():`${j.items.length} items`;
  const s2=live?stepHtml("act cp","🚚",`Copying ${pct}%`,pct,true):j.status=="done"?stepHtml("ok","🚚","Copied"):stepHtml("bad","⚠️","Problem");
  const s3=j.status=="done"?stepHtml("ok",libEmoji(j.library),"In Plex"):stepHtml("",libEmoji(j.library),j.library);
  cards.push({live,t:j.started,html:`<div class="nc ${live?"live cping":"fin"}"><div class="tt" title="${esc(name)}">${live?'<span class="livetag">COPYING</span>':""}${esc(name)}</div>
   <div class="steps">${stepHtml("ok","☁","On seedbox")}<span class="ar">➜</span>${s2}<span class="ar">➜</span>${s3}</div>
   <div class="d">→ ${esc(j.dest)}${j.current&&live?" · now: "+esc(j.current):""}</div></div>`});
 }
 cards.sort((a,b)=>(b.live-a.live)||(b.t-a.t));
 $("now").style.display=cards.length?"block":"none";
 const live=cards.filter(c=>c.live),fin=cards.filter(c=>!c.live).slice(0,12);
 $("nowcards").innerHTML=live.length?live.map(c=>c.html).join(""):'<div class="nonelive">Nothing moving right now.</div>';
 $("findrawer").style.display=fin.length?"block":"none";
 $("finsum").textContent=`Finished recently (${fin.length})`;
 $("fincards").innerHTML=fin.map(c=>c.html).join("");
 $("nowsum").textContent=live.length?`${live.length} moving now`+(fin.length?` · ${fin.length} finished`:""):`${fin.length} finished recently`;
}
async function cancelAuto(id){if(!confirm("Stop auto-copying this one? (The download on the seedbox is left alone.)"))return;
 await api("/api/auto/cancel",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id})});autos()}
function pxShow(st){document.querySelectorAll(".pxbox").forEach(b=>{
  b.querySelector(".pxgo").disabled=!!st.running;b.querySelector(".pxgo").textContent=st.found&&!st.running?"⚡ Connect the Prowlarr on this PC":"⚡ Set up Prowlarr for me";
  b.querySelector(".pxstat").innerHTML=st.error?`<div class="warn" style="margin-top:8px">${esc(st.error)}</div>`:st.running?`<div style="margin-top:8px"><span class="spin"></span> ${esc(st.step)}</div>`:st.done?`<div class="ok" style="margin-top:8px">${esc(st.step)} Next: open <a href="${esc(st.url.replace("127.0.0.1",location.hostname))}" target="_blank">Prowlarr</a> → Indexers → Add Indexer, pick your trackers and sign in to them there. They show up here by themselves.</div>`:""})}
async function pxPoll(once){try{const st=await api("/api/prowlarr/setup");pxShow(st);
  if(st.done&&!once){const se=await api("/api/search_enabled");if(se.enabled){$("nosearch").style.display="none";$("findpane").style.display="block";loadBrowse()}}
  if(st.running)setTimeout(()=>pxPoll(false),2000)}catch(e){}}
async function pxSetup(){try{await api("/api/prowlarr/setup",{method:"POST"});pxPoll(false)}catch(e){alert(e.message)}}
async function openSettings(){$("crowdon").checked=!localStorage.crowdOff;
 const s=await api("/api/settings");$("s_url").value=s.prowlarr_url;$("s_key").value="";$("s_upd").value=s.update_source;
 let opts="";try{const f=await api("/api/seedbox_folders");opts=f.folders.map(p=>`<option value="${esc(p)}">`).join("")}catch(e){}
 $("s_dirs").innerHTML=`<datalist id="sfolders">${opts}</datalist>`+Object.entries(s.seedbox_dirs).map(([n,d])=>`<div style="display:grid;grid-template-columns:130px 1fr;gap:8px;align-items:center;margin:4px 0"><span>${libEmoji(n)} ${esc(n)}</span><input class="sdir" list="sfolders" data-n="${esc(n)}" value="${esc(d)}" placeholder="/files/..." style="padding:8px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)"></div>`).join("");
 loadPlexWatch();$("s_has").innerHTML=s.has_key?'<span class="ok">(saved ✓)</span>':"";$("s_msg").innerHTML="";$("smodal").classList.add("show");pxPoll(true);
}
let plexBusy=false;
function plexPill(w){const p=$("plexpill");if(!p||plexBusy)return;
 const[c,t]=w.held_off?["off","Plex off"]:w.live?["ok","Plex running"]:w.state=="restarting"||w.state=="starting"?["wait","Plex starting..."]:
  w.state=="updating"?["upd","Plex updating"]:w.state=="hung"?["bad","Plex not responding"]:["bad","Plex down"];
 p.className="plexpill "+c+(w.can_power?"":" nopow");p.querySelector(".plab").textContent=t;
 p.title=w.msg+(w.enabled&&!w.held_off?" Auto-restart is on.":"");
 const a=$("arpill");if(a){a.style.display=w.state=="unsupported"?"none":"";a.className="plexpill arpill"+(w.enabled?" on":"")+(w.enabled&&w.held_off?" paused":"");
  a.querySelector(".plab").textContent="Auto-restart "+(w.enabled?(w.held_off?"paused":"on"):"off");$("arsw").checked=w.enabled;
  a.title=w.enabled?(w.held_off?"Auto-restart is on, but paused while you have Plex switched off.":"Auto-restart is on: Plex is started again by itself if it crashes, closes or freezes."):"Auto-restart is off: if Plex stops, it stays stopped."}$("plexsw").checked=!w.held_off&&(w.live||["restarting","starting","hung","updating"].includes(w.state))}
async function plexPoll(){try{plexPill(await api("/api/plexwatch"))}catch(e){}}
async function plexPower(cb){const on=cb.checked;
 if(!on&&!confirm("Switch off Plex Media Server?\n\nAnyone watching right now will be cut off, and auto-restart stays paused until you switch it back on."))
  {cb.checked=true;return}
 plexBusy=true;cb.disabled=true;const p=$("plexpill");p.className="plexpill wait";p.querySelector(".plab").textContent=on?"Starting Plex...":"Stopping Plex...";
 try{const w=await api("/api/plex/power",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({on})});plexBusy=false;plexPill(w)}
 catch(e){plexBusy=false;alert(e.message);plexPoll()}cb.disabled=false;
 if(on)[4,10,20,35,60].forEach(s=>setTimeout(plexPoll,s*1000))}
function showPlexWatch(w){plexPill(w);const dot={ok:"🟢",off:"⚪",down:"🔴",hung:"🟠",restarting:"🟡",updating:"🔵",gave_up:"🔴",error:"🔴",unsupported:"⚪",starting:"⚪",stopped:"⚪"}[w.state]||"⚪";
 $("pw_on").checked=w.enabled;$("pw_on").disabled=w.state=="unsupported";$("pw_stat").innerHTML=`${dot} ${esc(w.msg)}`;
 $("pw_log").innerHTML=w.events.length?"Recent: "+w.events.slice(0,5).map(e=>`<div>${esc(new Date(e.t*1000).toLocaleString([], {month:"short",day:"numeric",hour:"numeric",minute:"2-digit"}))}: ${esc(e.msg)}</div>`).join(""):""}
async function loadPlexWatch(){try{showPlexWatch(await api("/api/plexwatch"))}catch(e){$("pw_stat").textContent=""}}
async function setPlexWatch(on){try{showPlexWatch(await api("/api/plexwatch",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled:on})}));setTimeout(loadPlexWatch,4000)}catch(e){$("pw_stat").innerHTML=`<span class="warn">${esc(e.message)}</span>`;plexPoll()}}
async function saveSettings(){
 $("s_msg").innerHTML='<span class="muted">Saving...</span>';
 try{const r=await api("/api/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({prowlarr_url:$("s_url").value,prowlarr_api_key:$("s_key").value,update_source:$("s_upd").value,seedbox_dirs:Object.fromEntries([...document.querySelectorAll(".sdir")].map(i=>[i.dataset.n,i.value]))})});
  $("s_msg").innerHTML=`<span class="ok">Saved.</span> ${esc(r.prowlarr||"")}`;
  const se=await api("/api/search_enabled");if(se.enabled){$("findpane").style.display="block";autos();loadBrowse()}
  checkUpdate();
 }catch(e){$("s_msg").innerHTML=`<span class="warn">${esc(e.message)}</span>`}
}
async function checkUpdate(){
 try{const u=await api("/api/update/check");const rv=u.running||u.current;if(window._ver&&window._ver!=rv){location.reload();return}window._ver=rv;$("ver").textContent="v"+rv+(u.running&&u.current&&u.running!=u.current?" · restart to finish v"+u.current:"");$("upd").style.display=u.available?"block":"none";
  if(u.pending)updWaiting()}catch(e){}
}
function updWaiting(){
 $("upd").textContent="⏳ Update waits for the copy to finish, then installs";
 if(!window._updPoll)window._updPoll=setInterval(checkUpdate,8000);
}
async function doUpdate(){
 const busy=lastJobs.some(j=>j.status=="running"||j.status=="queued");
 if(!confirm(busy?"A copy is running. The update will wait until it finishes, then install and restart by itself (copies are never cut off). OK?":"Install the update now? The app restarts itself (takes ~20 seconds). Your settings and password are kept."))return;
 $("upd").textContent="Updating...";
 const waitBack=()=>{$("upd").textContent="Restarting... (about 20s)";
  const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);location.reload()}}catch(e){}},2500)};
 try{const r=await api("/api/update/apply",{method:"POST"});if(r.deferred){updWaiting();return}waitBack()}
 catch(e){if(e instanceof TypeError){waitBack()}else{alert(e.message);$("upd").textContent="✨ Update available, click to install"}}
}
function pickLib(i){
 lib=libs[i];document.querySelectorAll(".lib").forEach(el=>el.classList.toggle("on",+el.dataset.i==i));
 const best=lib.folders.filter(f=>f.ok).sort((a,b)=>b.free-a.free)[0];folder=best?best.path:"";
 renderDrives();clearSub();loadSubs();
}
function renderDrives(){
 $("drives").innerHTML=lib.folders.map((f,i)=>{const used=f.total?100*(1-f.free/f.total):0;
  return `<label class="drive ${f.ok?"":"off"} ${f.path==folder?"on":""}" ${f.ok?`onclick="pickDrive(${i})"`:""}>
   <input type="radio" name="drv" ${f.path==folder?"checked":""} ${f.ok?"":"disabled"}>
   <div><div class="p">💾 ${esc(f.path)}</div>${f.ok?`<div class="bar"><div style="width:${used}%"></div></div><div class="f">${fmt(f.free)} free of ${fmt(f.total)}</div>`:`<div class="f">Drive not available right now</div>`}</div></label>`}).join("");
 showDest();
}
function pickDrive(i){folder=lib.folders[i].path;renderDrives();clearSub();loadSubs()}
let shows=new Set(),seasons=new Set(),seasonEps={},seasonSeq=0;
const isTvLib=()=>{const n=(lib&&lib.name||"").toLowerCase();return n.includes("tv")||n.includes("show")||n.includes("anime")||n.includes("series")};
function clearSub(){$("show").value="";$("season").value="";seasons=new Set();$("seasons").innerHTML="";ddSeasons={};ddEps={};ddOpenShow=""}
function subPath(){return [$("show").value.trim(),isTvLib()?$("season").value.trim():""].filter(Boolean).join("/")}
async function loadSubs(){
 const tv=isTvLib();$("subgrid").classList.toggle("nos",!tv);
 $("sublbl").innerHTML=tv?'3 · Show &amp; season <span style="text-transform:none;letter-spacing:0">(picked for you from the name when possible)</span>':'3 · Subfolder <span style="text-transform:none;letter-spacing:0">(optional)</span>';
 $("show").placeholder=tv?"Show name (leave empty to drop it straight in)":"Leave empty to drop it straight in";
 shows=new Set();$("subs").innerHTML="";if(!folder){showDest();return}
 const q=new URLSearchParams({library:lib.name,folder});
 try{const d=await api("/api/subfolders?"+q);shows=new Set(d.folders);$("subs").innerHTML=d.folders.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}
 showDest();
}
async function loadSeasons(){
 const show=$("show").value.trim(),my=++seasonSeq;seasons=new Set();seasonEps={};$("seasons").innerHTML="";
 if(!show||!isTvLib()||!shows.has(show)){showDest();return}
 try{const d=await api("/api/subfolders?"+new URLSearchParams({library:lib.name,folder,in:show}));if(my!=seasonSeq)return;
  seasons=new Set(d.folders);seasonEps=d.eps||{};$("seasons").innerHTML=d.folders.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}
 showDest();
}
let showT;function showChanged(){showDest();clearTimeout(showT);showT=setTimeout(loadSeasons,250)}
let ddOpenShow="",ddSeasons={},ddEps={},ddKb=-1;
function ddEl(){return $("showdd")}
function ddPlace(){const d=ddEl();if(!d.classList.contains("show"))return;const r=$("show").getBoundingClientRect(),below=innerHeight-r.bottom-12,above=r.top-12;
 d.style.left=r.left+"px";d.style.width=r.width+"px";const h=Math.min(340,Math.max(below,above));d.style.maxHeight=h+"px";
 if(below>=Math.min(240,above)){d.style.top=(r.bottom+6)+"px";d.style.bottom=""}else{d.style.top="";d.style.bottom=(innerHeight-r.top+6)+"px"}}
addEventListener("scroll",ddPlace,true);addEventListener("resize",ddPlace);
function openDD(){if(!folder)return;ddEl().classList.add("show");renderDD();ddPlace()}
function closeDD(){ddEl().classList.remove("show");ddKb=-1}
function ddToggle(){ddEl().classList.contains("show")?closeDD():($("show").focus(),openDD())}
document.addEventListener("mousedown",e=>{if(!e.target.closest||!e.target.closest(".combo"))closeDD()});
function seasonNum(x){const k=String(x).match(/(?:season|series|staffel|saison|s)\s*0*(\d+)\s*$/i);return k?+k[1]:null}
function pickedEps(){const out=new Set();for(const p of picked.keys()){const m=String(p).split("/").pop().match(/S\d{1,2}[\s._-]?E(\d{1,3})(?![0-9])(?:[\s._]?-?[\s._]?E(\d{1,3}))?/i);if(m){out.add(+m[1]);if(m[2])out.add(+m[2])}}return [...out]}
function pickedSeason(){for(const p of picked.keys()){const r=parseRelease(String(p).split("/").pop());if(r)return r.season}return null}
async function ddLoadSeasons(show){if(ddSeasons[show])return ddSeasons[show];
 try{const d=await api("/api/subfolders?"+new URLSearchParams({library:lib.name,folder,in:show}));ddSeasons[show]=d.folders;ddEps[show]=d.eps||{}}catch(e){ddSeasons[show]=[]}
 return ddSeasons[show]}
function renderDD(){const tv=isTvLib(),q=$("show").value.trim(),ql=q.toLowerCase();
 const list=[...shows].filter(n=>!ql||n.toLowerCase().includes(ql)||n==ddOpenShow);
 let h="";
 if(q&&!shows.has(q))h+=`<div class="it new" data-a="newshow"><span class="car">＋</span><span class="nm">New ${tv?"show":""} folder “${esc(q)}”</span></div>`;
 if(!list.length&&!q)h+=`<div class="lbl2">No folders here yet. Type a name to make one.</div>`;
 for(const n of list){const open=tv&&n==ddOpenShow;
  h+=`<div class="it ${open?"open":""}" data-a="show" data-n="${esc(n)}"><span class="car">${tv?"▸":"📁"}</span><span class="nm">${esc(n)}</span>${tv&&ddSeasons[n]?`<span class="ct">${ddSeasons[n].length} folder${ddSeasons[n].length==1?"":"s"}</span>`:""}</div>`;
  if(open){const ss=ddSeasons[n];
   if(!ss)h+=`<div class="it se"><span class="nm muted">Loading seasons...</span></div>`;
   else{h+=`<div class="it se" data-a="season" data-n="${esc(n)}" data-s=""><span class="nm muted">Straight into “${esc(n)}”</span></div>`;
    for(const x of ss)h+=`<div class="it se ${$("show").value==n&&$("season").value==x?"on":""}" data-a="season" data-n="${esc(n)}" data-s="${esc(x)}"><span class="nm">📂 ${esc(x)}</span>${(ddEps[n]||{})[x]?`<span class="eps" title="Already here: ${esc(ddEps[n][x].runs)}">${ddEps[n][x].n} ep${ddEps[n][x].n==1?"":"s"} · ${esc(ddEps[n][x].runs)}</span>`:""}</div>`;
    const nums=ss.map(seasonNum).filter(v=>v!=null),ps=pickedSeason();
    const next=ps&&!nums.includes(ps)?ps:(nums.length?Math.max(...nums)+1:1),nm=seasonName(next,new Set(ss));
    h+=`<div class="it se new" data-a="newseason" data-n="${esc(n)}" data-s="${esc(nm)}"><span class="nm">＋ Add a folder…</span><span class="muted ddhint">type its name</span></div>`}}}
 ddEl().innerHTML=h;
 ddEl().querySelectorAll(".it[data-a]").forEach(el=>el.onclick=()=>ddPick(el))}
async function ddPick(el){const a=el.dataset.a,n=el.dataset.n,tv=isTvLib();
 if(a=="newshow"){closeDD();$("season").value="";await loadSeasons();if(tv){const ps=pickedSeason();if(ps)$("season").value=seasonName(ps,new Set())}showDest();return}
 if(a=="show"){$("show").value=n;if(!tv){closeDD();loadSeasons();return}
  if(ddOpenShow==n){ddOpenShow="";renderDD();return}ddOpenShow=n;$("season").value="";renderDD();await ddLoadSeasons(n);await loadSeasons();renderDD();return}
 if(a=="newseason"){
  el.dataset.a="";el.onclick=null;el.classList.add("editing");
  el.innerHTML=`<span class="nm">＋</span><input class="ddnew" value="${esc(el.dataset.s)}" placeholder="Folder name, e.g. Season 06" autocomplete="off"><button class="btn sm cget" type="button">Add</button>`;
  const inp=el.querySelector("input"),ok=async()=>{const v=inp.value.trim().replace(/[\\/:*?"<>|]+/g," ").trim();if(!v){inp.focus();return}
   $("show").value=n;await loadSeasons();$("season").value=v;closeDD();showDest()};
  inp.onkeydown=e=>{e.stopPropagation();if(e.key=="Enter"){e.preventDefault();ok()}else if(e.key=="Escape"){renderDD();$("show").focus()}};
  el.querySelector("button").onclick=e=>{e.stopPropagation();ok()};
  inp.focus();inp.select();return}
 if(a=="season"){$("show").value=n;await loadSeasons();$("season").value=el.dataset.s;closeDD();showDest()}}
function ddKey(e){const its=[...ddEl().querySelectorAll(".it[data-a]")];if(e.key=="Escape"){closeDD();return}
 if(!its.length)return;if(e.key=="ArrowDown"||e.key=="ArrowUp"){e.preventDefault();if(!ddEl().classList.contains("show"))openDD();ddKb=(ddKb+(e.key=="ArrowDown"?1:-1)+its.length)%its.length;its.forEach((x,i)=>x.classList.toggle("kb",i==ddKb));its[ddKb].scrollIntoView({block:"nearest"})}
 else if(e.key=="Enter"&&ddKb>=0){e.preventDefault();ddPick(its[ddKb])}}
function seasonName(n,existing){const m=[...existing].find(x=>{const k=x.match(/(?:season|series|s)\s*0*(\d+)\s*$/i);return k&&+k[1]==n});if(m)return m;
 const two=[...existing].some(x=>/season\s+0\d/i.test(x));const one=[...existing].some(x=>/season\s+[1-9]$/i.test(x));
 return "Season "+(one&&!two?n:String(n).padStart(2,"0"))}
function parseRelease(t){const m=t.match(/^(.*?)[\s._-]+(?:S(\d{1,2})(?:E\d{1,3}|[\s._-]|$)|Season[\s._-]*(\d{1,2}))/i);
 if(!m)return null;let name=m[1].replace(/[._]+/g," ").replace(/\s+(19|20)\d{2}$/,"").replace(/\s+\((19|20)\d{2}\)$/,"").trim();return name?{show:name,season:+(m[2]||m[3])}:null}
async function autoPlace(title){
 if(!isTvLib())return false;const r=parseRelease(title);if(!r)return false;
 let match=null;try{const d=await api("/api/find_show?"+new URLSearchParams({library:lib.name,name:r.show}));match=d.matches.find(m=>lib.folders.some(f=>f.path==m.folder&&f.ok))}catch(e){}
 if(match){folder=match.folder;renderDrives();await loadSubs();$("show").value=match.show;await loadSeasons();$("season").value=seasonName(r.season,new Set(match.seasons))}
 else{$("show").value=r.show;await loadSeasons();$("season").value=seasonName(r.season,new Set())}
 showDest();return true}
let miss=null,missHidden=[],missT=0,missOnly=null,missSt={};
const p2=n=>String(n).padStart(2,"0");
function missName(t){return String(t).replace(/\s*\((19|20)\d{2}\)\s*$/,"")}
let missNames=null;
async function missLoadNames(){if(missNames)return;try{const d=await api("/api/missing/shows");missNames=d.shows;$("mshows").innerHTML=missNames.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}}
function missPick(){const v=$("mshow").value.trim();if(!v){$("mshow").focus();return}
 const hit=(missNames||[]).find(n=>n.toLowerCase()==v.toLowerCase())||(missNames||[]).find(n=>n.toLowerCase().includes(v.toLowerCase()));missShow(hit||v)}
async function openMissing(){missOnly=null;$("mmodal").classList.add("show");missLoadNames();await missLoad()}
function closeMissing(){$("mmodal").classList.remove("show");clearTimeout(missT)}
async function missLoad(){clearTimeout(missT);
 try{const d=await api("/api/missing");miss=d.result;missHidden=d.hidden||[];missSt=d.status;missRender();
  if(d.status.running&&$("mmodal").classList.contains("show"))missT=setTimeout(missLoad,1500)}
 catch(e){$("mbody").innerHTML=`<div class="mempty">${esc(e.message)}</div>`}}
async function missRun(){missOnly=null;try{const d=await api("/api/missing/run",{method:"POST"});missSt=d.status;missRender();missT=setTimeout(missLoad,1200)}catch(e){alert(e.message)}}
async function missShow(name){missOnly={loading:name};$("mmodal").classList.add("show");$("mshow").value=name;missLoadNames();missRender();
 try{const d=await api("/api/missing/show?name="+encodeURIComponent(name));missOnly=d.result}catch(e){missOnly={error:e.message}}
 if(!miss){try{const d=await api("/api/missing");miss=d.result;missHidden=d.hidden||[];missSt=d.status}catch(e){}}
 missRender()}
async function missHide(k,unhide){try{const d=await api("/api/missing/hide",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({key:k,unhide:!!unhide})});missHidden=d.hidden;missRender()}catch(e){alert(e.message)}}
function missFind(t,s,e){closeMissing();const st=colState();if(st.find)toggleCol("find");
 const i=libForCat("tv");if(i>=0&&libs[i]!==lib)pickLib(i);
 $("q").value=missName(t)+" S"+p2(s)+(e?"E"+p2(e):"");$("qcat").value="tv";doSearch();$("findpane").scrollIntoView({behavior:"smooth",block:"start"})}
function missAgo(t){const m=Math.round((Date.now()/1000-t)/60);return m<1?"just now":m<60?m+" min ago":m<1440?Math.round(m/60)+" h ago":Math.round(m/1440)+" days ago"}
function missDate(d){if(!d)return"";const x=new Date(d+"T12:00:00");return x.toLocaleDateString(undefined,{month:"short",day:"numeric",year:x.getFullYear()==new Date().getFullYear()?undefined:"numeric"})}
function missRuns(m){const out=[];let i=0;while(i<m.length){let j=i;while(j+1<m.length&&m[j+1].e==m[j].e+1)j++;out.push(m.slice(i,j+1));i=j+1}return out}
function missView(r,whole){const seasons=r.seasons.filter(x=>x.missing.length&&(whole||x.have>0));
 return {...r,show:seasons,miss:seasons.reduce((a,x)=>a+x.missing.length,0)}}
function missCard(r,open){const t=esc(JSON.stringify(r.title));
 const done=r.seasons.filter(x=>!x.missing.length).map(x=>"S"+p2(x.s));
 const pct=r.aired?Math.round(100*r.have/r.aired):0;
 const rows=r.show.map(x=>{
  if(!x.have)return `<div class="mse none"><b>S${p2(x.s)}</b><span class="of">0 / ${x.total}</span><span class="chips">You have none of this season</span><button class="btn sm" onclick="missFind(${t},${x.s})">🔍 Find season</button></div>`;
  const chips=missRuns(x.missing).map(run=>run.length==1
   ?`<button class="mep" title="${esc((run[0].name?"“"+run[0].name+"” · ":"")+"aired "+missDate(run[0].date))}" onclick="missFind(${t},${x.s},${run[0].e})">E${p2(run[0].e)}</button>`
   :`<button class="mep" title="${run.length} episodes in a row, aired ${esc(missDate(run[0].date))} to ${esc(missDate(run[run.length-1].date))}. Searches the season." onclick="missFind(${t},${x.s})">E${p2(run[0].e)}–E${p2(run[run.length-1].e)}</button>`).join("");
  return `<div class="mse"><b>S${p2(x.s)}</b><span class="of">${x.have} / ${x.total}</span><span class="chips">${chips}</span><button class="btn sm" onclick="missFind(${t},${x.s})" title="Search for a pack of the whole season">🔍 Season</button></div>`}).join("");
 const nx=r.next?`<span>Next: S${p2(r.next.s)}E${p2(r.next.e)}${r.next.name?" “"+esc(r.next.name)+"”":""} on ${esc(missDate(r.next.date))}</span>`:"";
 return `<details class="msh"${open?" open":""}><summary><span class="mt">${esc(missName(r.title))}${r.year?` <small>(${r.year})</small>`:""}</span><span class="mstat${r.status=="Running"?" run":""}">${r.status=="Running"?"● Still airing":esc(r.status||"")}</span><span class="mbar" title="You have ${r.have} of ${r.aired} aired episodes"><i style="width:${pct}%"></i></span><span class="mcount">${r.miss?r.miss+" missing":"✓ complete"}</span></summary>
  <div class="msb">${rows}<div class="mfoot">${done.length?`<span>✓ Complete: ${done.join(", ")}</span>`:""}${nx}<span style="flex:1"></span>${r.url?`<a href="${esc(r.url)}" target="_blank" rel="noopener">Episode list ↗</a>`:""}<button class="lnk" onclick="missHide(${esc(JSON.stringify(r.key))})">Don't list this show</button></div></div></details>`}
function missRender(){
 const st=missSt||{},run=st.running;
 $("mrun").disabled=!!run;$("mrun").textContent=run?"Checking…":miss?"↻ Check all TV shows again":"Check all TV shows";
 $("mwhen").textContent=miss&&!run?"Last checked "+missAgo(miss.at):"";
 const b=$("mbody");
 if(missOnly){
  if(missOnly.loading){b.innerHTML=pixLoader("Checking "+missOnly.loading+"…","Comparing your files with the full episode list",3,true);return}
  if(missOnly.error){b.innerHTML=`<div class="mempty"><b>Couldn't check that show</b>${esc(missOnly.error)}</div>`;return}
  const r=missOnly.shows[0];
  b.innerHTML=(r?missCard(missView(r,true),true):`<div class="mempty"><b>${esc(missOnly.only)}</b>${missOnly.unmatched.length?"Couldn't find this show on TVmaze, so there's no episode list to compare with.":"Couldn't read episode numbers from the file names (they need something like S01E05)."}</div>`)+
   `<div class="muted" style="margin-top:10px">Want the whole library? <button class="lnk" style="background:none;border:0;color:var(--seed2);cursor:pointer;text-decoration:underline" onclick="missOnly=null;$('mshow').value='';missRender()">See all shows</button></div>`;return}
 let prog="";
 if(run){const pc=st.total?Math.round(100*st.done/st.total):3;
  prog=`<div class="mprog"><i style="width:${pc}%"></i></div><div class="muted" style="font-size:12.5px;margin-bottom:10px">${st.total?`Checking ${st.done+1} of ${st.total}: ${esc(st.show||"")}`:esc(st.show||"Starting")}… <span style="opacity:.7">(about a second per show the first time, quicker after)</span></div>`}
 if(st.error&&!run)prog+=`<div class="warn" style="margin-bottom:8px">The last check stopped: ${esc(st.error)}</div>`;
 if(!miss){b.innerHTML=prog+(run?pixLoader("Reading your shows…","Looking at every TV and anime folder and what Plex lists",3,true):`<div class="mempty"><b>Which episodes are you missing?</b><b style="font-size:14px;font-weight:400;color:var(--mut)">Click <span style="color:var(--plex2)">Check all TV shows</span> to go through your whole library, or type a show name above to check just that one.</b>Each show is compared with its full list of aired episodes (from TVmaze), and the gaps are listed season by season. Upcoming episodes and specials aren't counted.</div>`);return}
 const whole=localStorage.missWhole!="0",q=(localStorage.missQ||"").toLowerCase(),sort=localStorage.missSort||"most";
 const hid=new Set(missHidden);
 let all=miss.shows.filter(r=>!hid.has(r.key)).map(r=>missView(r,whole));
 const gaps=all.filter(r=>r.miss),complete=all.filter(r=>!r.miss);
 let list=gaps.filter(r=>!q||r.title.toLowerCase().includes(q));
 list.sort(sort=="az"?(a,b)=>missName(a.title).localeCompare(missName(b.title)):sort=="pct"?(a,b)=>b.have/b.aired-a.have/a.aired||b.miss-a.miss:(a,b)=>b.miss-a.miss||missName(a.title).localeCompare(missName(b.title)));
 const total=gaps.reduce((a,r)=>a+r.miss,0),cant=miss.unmatched.length+miss.unreadable.length;
 b.innerHTML=prog+`<div class="msum"><span class="w"><b>${total}</b> episodes missing</span><span class="w"><b>${gaps.length}</b> show${gaps.length==1?"":"s"} with gaps</span><span class="g"><b>${complete.length}</b> complete</span>${cant?`<span><b>${cant}</b> couldn't check</span>`:""}</div>
 <div class="mctl"><input type="search" placeholder="Filter shows…" value="${esc(localStorage.missQ||"")}" oninput="localStorage.missQ=this.value;clearTimeout(missT2);missT2=setTimeout(missRender,200)"><label>Sort <select onchange="localStorage.missSort=this.value;missRender()"><option value="most"${sort=="most"?" selected":""}>Most missing</option><option value="pct"${sort=="pct"?" selected":""}>Nearly complete first</option><option value="az"${sort=="az"?" selected":""}>A–Z</option></select></label><label style="cursor:pointer"><input type="checkbox"${whole?" checked":""} onchange="localStorage.missWhole=this.checked?'1':'0';missRender()"> Include seasons I have none of</label></div>`+
 (list.length?list.map((r,i)=>missCard(r,list.length<=3)).join(""):`<div class="mempty"><b>${q?"No show matches that filter":"🎉 Nothing missing"}</b>${q?"":"Every aired episode of every show is there."}</div>`)+
 (complete.length?`<details class="mmore"><summary>✓ Complete (${complete.length})</summary><div class="lst">${complete.map(r=>esc(missName(r.title))).join(" · ")}</div></details>`:"")+
 (cant?`<details class="mmore"><summary>❔ Couldn't check (${cant})</summary><div class="lst">${miss.unmatched.length?`<div><b>Not found on TVmaze:</b> ${miss.unmatched.map(esc).join(" · ")}</div>`:""}${miss.unreadable.length?`<div><b>No episode numbers in the file names</b> (they need something like S01E05): ${miss.unreadable.map(esc).join(" · ")}</div>`:""}</div></details>`:"")+
 (hid.size?`<details class="mmore"><summary>🙈 Not listed (${miss.shows.filter(r=>hid.has(r.key)).length})</summary><div class="lst">${miss.shows.filter(r=>hid.has(r.key)).map(r=>`${esc(missName(r.title))} <button class="lnk" style="background:none;border:0;color:var(--seed2);cursor:pointer" onclick="missHide(${esc(JSON.stringify(r.key))},1)">list again</button>`).join(" · ")}</div></details>`:"")}
let missT2=0;
// ---- missing movies ----
let mm=null,mmHidden=[],mmSt={},mmT=0,mmView=null;
const MM_ROLES=[["","Any"],["series","Series"],["franchise","Franchise"],["director","Director"],["actor","Actor"]];
const MM_ROLE_NAME={series:"film series",franchise:"franchise",director:"director",actor:"actor"};
function mmRoleBar(){const r=localStorage.mmRole||"";$("frole").innerHTML=MM_ROLES.map(([k,n])=>`<button class="${k==r?"on":""}" onclick="localStorage.mmRole='${k}';mmRoleBar();if($('fq').value.trim())mmSearch()">${n}</button>`).join("")}
async function openMMiss(){mmView=null;$("fmodal").classList.add("show");mmRoleBar();await mmLoad()}
function closeMMiss(){$("fmodal").classList.remove("show");clearTimeout(mmT)}
async function mmLoad(){clearTimeout(mmT);
 try{const d=await api("/api/mmissing");mm=d.result;mmHidden=d.hidden||[];mmSt=d.status;mmRender();
  if(d.status.running&&$("fmodal").classList.contains("show"))mmT=setTimeout(mmLoad,1500)}
 catch(e){$("fbody").innerHTML=`<div class="mempty">${esc(e.message)}</div>`}}
async function mmRun(){mmView=null;try{const d=await api("/api/mmissing/run",{method:"POST"});mmSt=d.status;mmRender();mmT=setTimeout(mmLoad,1200)}catch(e){alert(e.message)}}
async function mmSearch(){const q=$("fq").value.trim();if(!q)return;const role=localStorage.mmRole||"";
 mmView={loading:"Looking for “"+q+"”…"};mmRender();
 try{const d=await api("/api/mmissing/search?"+new URLSearchParams({q,role}));mmView={q,role,cands:d.results};
  if(d.results.length==1){const c=d.results[0],k=role||mmBestRole(c);return mmOpen(c.qid,k,c.name,c.desc)}}
 catch(e){mmView={error:e.message}}
 mmRender()}
function mmBestRole(c){const n=c.counts||{};return ["series","director","actor","franchise"].sort((a,b)=>(n[b]||0)-(n[a]||0))[0]}
async function mmOpen(qid,role,name,desc){const back=mmView&&mmView.cands?mmView:null;
 mmView={loading:"Reading every film of "+name+"…",back};mmRender();
 try{const d=await api("/api/mmissing/list?"+new URLSearchParams({qid,role}));mmView={list:d,qid,role,name,desc,back,tab:d.missing?"missing":"all"}}
 catch(e){mmView={error:e.message,back}}
 mmRender()}
async function mmHide(k,unhide){try{const d=await api("/api/mmissing/hide",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({key:k,unhide:!!unhide})});mmHidden=d.hidden;mmRender()}catch(e){alert(e.message)}}
function mmFind(t,y){closeMMiss();const st=colState();if(st.find)toggleCol("find");
 const i=libForCat("movies");if(i>=0&&libs[i]!==lib)pickLib(i);
 $("q").value=t.replace(/[:]/g," ").replace(/\s+/g," ").trim()+(y?" "+y:"");$("qcat").value="movies";doSearch();$("findpane").scrollIntoView({behavior:"smooth",block:"start"})}
const MM_ST={have:"✓ Have",missing:"Missing",soon:"Coming soon"};
function mmFilm(f,i,numbered){const t=esc(JSON.stringify(f.title));
 return `<div class="ffilm ${f.state}"><span class="no">${numbered?(f.ord||i+1):""}</span><span class="yr">${f.year||"—"}</span><span class="tt" title="${esc(f.title)}${f.date?" · released "+esc(missDate(f.date)):""}">${esc(f.title)}</span><span class="fst ${f.state}">${MM_ST[f.state]}</span>${f.state=="have"?`<span></span>`:`<button class="btn sm" onclick="mmFind(${t},${f.year||0})" title="Search for this movie">🔍 Find</button>`}</div>`}
function mmCount(have,total){const pct=total?Math.round(100*have/total):0;return `<span class="mbar" title="You have ${have} of ${total}"><i style="width:${pct}%"></i></span>`}
function mmListView(){const v=mmView,d=v.list,tab=v.tab||"all";
 const films=d.films.filter(f=>tab=="all"||f.state==tab||(tab=="missing"&&f.state=="soon"));
 const tabs=[["missing",`Missing (${d.missing+d.soon})`],["have",`Have (${d.have})`],["all",`All (${d.films.length})`]];
 return `<div class="fhead"><h4>${esc(v.name)}</h4><span class="muted" style="font-size:12.5px">${esc(MM_ROLE_NAME[v.role])}${v.desc?" · "+esc(v.desc):""}</span><span style="flex:1"></span>${v.back?`<button class="lnk" onclick="mmView=mmView.back;mmRender()">← Other matches</button>`:""}</div>
 <div class="msum"><span class="g"><b>${d.have}</b> of ${d.films.length} in your library</span><span class="w"><b>${d.missing}</b> missing</span>${d.soon?`<span><b>${d.soon}</b> not out yet</span>`:""}</div>
 <div class="ftabs">${tabs.map(([k,n])=>`<button class="${k==tab?"on":""}" onclick="mmView.tab='${k}';mmRender()">${n}</button>`).join("")}</div>`+
 (films.length?films.map((f,i)=>mmFilm(f,d.films.indexOf(f),v.role=="series")).join(""):`<div class="mempty"><b>${tab=="missing"?"🎉 You have them all":"Nothing here"}</b></div>`)+
 `<div class="muted" style="font-size:12px;margin-top:10px">Film lists come from Wikidata. Short films aren't listed.</div>`}
function mmCandView(){const v=mmView;
 if(!v.cands.length)return `<div class="mempty"><b>No ${v.role?MM_ROLE_NAME[v.role]:"match"} found for “${esc(v.q)}”</b>Try the full name, or a different type above.</div>`;
 return `<div class="fsec">Which one do you mean?</div>`+v.cands.map(c=>{const n=c.counts||{};
  const roles=(v.role?[v.role]:["series","franchise","director","actor"]).filter(k=>n[k]);
  return `<div class="fcand"><div style="min-width:0;flex:1"><div class="nm">${esc(c.name)}</div><div class="ds">${esc(c.desc)}</div></div><div class="rl">${roles.map(k=>`<button class="btn sm" onclick="mmOpen('${c.qid}','${k}',${esc(JSON.stringify(c.name))},${esc(JSON.stringify(c.desc))})">${{series:"🎞️",franchise:"🌐",director:"🎬",actor:"🎭"}[k]} ${n[k]} film${n[k]==1?"":"s"} as ${MM_ROLE_NAME[k]}</button>`).join("")}</div></div>`}).join("")}
function mmCard(c,open){const k=esc(JSON.stringify(c.key));
 return `<details class="msh"${open?" open":""}><summary><span class="mt">${esc(c.title)}</span><span class="mstat">${c.have} of ${c.total}</span>${mmCount(c.have,c.total)}<span class="mcount">${c.missing?c.missing+" missing":"✓ complete"}</span></summary>
  <div class="msb">${c.films.map((f,i)=>mmFilm(f,i,true)).join("")}<div class="mfoot"><span style="flex:1"></span><a href="https://www.wikidata.org/wiki/${esc(c.key)}" target="_blank" rel="noopener">Series on Wikidata ↗</a><button class="lnk" onclick="mmHide(${k})">Don't list this series</button></div></div></details>`}
function mmRender(){
 const st=mmSt||{},run=st.running;
 $("frun").disabled=!!run;$("frun").textContent=run?"Checking…":mm?"↻ Check again":"Check my collections";
 $("fwhen").textContent=mm&&!run&&!mmView?"Last checked "+missAgo(mm.at):"";
 const b=$("fbody");
 if(mmView){
  if(mmView.loading){b.innerHTML=pixLoader(mmView.loading,"Asking Wikidata and comparing with your movies",3,true);return}
  if(mmView.error){b.innerHTML=`<div class="mempty"><b>Couldn't get that list</b>${esc(mmView.error)}</div>`+(mmView.back?`<div style="text-align:center"><button class="btn sm" onclick="mmView=mmView.back;mmRender()">← Back</button></div>`:"");return}
  b.innerHTML=(mmView.list?mmListView():mmCandView())+`<div class="muted" style="margin-top:12px;font-size:12.5px">Want the whole library? <button class="lnk" style="background:none;border:0;color:var(--seed2);cursor:pointer;text-decoration:underline" onclick="mmView=null;mmRender()">See my collections</button></div>`;return}
 let prog="";
 if(run){const pc=st.total?Math.round(100*st.done/st.total):3;
  prog=`<div class="mprog"><i style="width:${pc}%"></i></div><div class="muted" style="font-size:12.5px;margin-bottom:10px">${esc(st.step||"Starting")}… <span style="opacity:.7">(a minute or two the first time, quicker after)</span></div>`}
 if(st.error&&!run)prog+=`<div class="warn" style="margin-bottom:8px">The last check stopped: ${esc(st.error)}</div>`;
 if(!mm){b.innerHTML=prog+(run?pixLoader("Reading your movies…","Finding the series and sequels of every movie you have",3,true):`<div class="mempty"><b>Which movies are you missing?</b>Search above for a series, franchise, director or actor to see every film and which ones you have.<br>Or check your whole library: for every movie you have, it finds the rest of its series and its sequels and prequels.</div>`);return}
 const hid=new Set(mmHidden),q=(localStorage.mmQ||"").toLowerCase(),sort=localStorage.mmSort||"most";
 const all=mm.collections.filter(c=>!hid.has(c.key)),gaps=all.filter(c=>c.missing),complete=all.filter(c=>!c.missing);
 let list=gaps.filter(c=>!q||c.title.toLowerCase().includes(q)||c.films.some(f=>f.title.toLowerCase().includes(q)));
 list.sort(sort=="az"?(a,b)=>a.title.localeCompare(b.title):sort=="pct"?(a,b)=>b.have/b.total-a.have/a.total||a.missing-b.missing:(a,b)=>b.missing-a.missing||a.title.localeCompare(b.title));
 const seq=mm.sequels.filter(s=>!q||s.film.title.toLowerCase().includes(q)||s.of.toLowerCase().includes(q));
 const total=gaps.reduce((a,c)=>a+c.missing,0);
 b.innerHTML=prog+`<div class="msum"><span class="w"><b>${total}</b> movies missing from series</span><span class="w"><b>${gaps.length}</b> series with gaps</span><span class="w"><b>${mm.sequels.length}</b> sequels or prequels</span><span class="g"><b>${complete.length}</b> complete</span></div>
 <div class="mctl"><input type="search" placeholder="Filter series or movies…" value="${esc(localStorage.mmQ||"")}" oninput="localStorage.mmQ=this.value;clearTimeout(mmT2);mmT2=setTimeout(mmRender,200)"><label>Sort <select onchange="localStorage.mmSort=this.value;mmRender()"><option value="most"${sort=="most"?" selected":""}>Most missing</option><option value="pct"${sort=="pct"?" selected":""}>Nearly complete first</option><option value="az"${sort=="az"?" selected":""}>A–Z</option></select></label></div>`+
 (list.length?`<div class="fsec">🎞️ Series you've started</div>`+list.map(c=>mmCard(c,list.length<=3)).join(""):"")+
 (seq.length?`<div class="fsec">➡️ Sequels and prequels you don't have</div>`+seq.map(s=>{const f=s.film;return `<div class="fseq"><span><b>${esc(f.title)}</b>${f.year?` <span class="muted">(${f.year})</span>`:""}<br><span class="of">${s.rel=="sequel"?"Sequel to":"Prequel to"} ${esc(s.of)}</span></span><span class="fst ${f.state}">${MM_ST[f.state]}</span><button class="btn sm" onclick="mmFind(${esc(JSON.stringify(f.title))},${f.year||0})">🔍 Find</button></div>`}).join(""):"")+
 (!list.length&&!seq.length?`<div class="mempty"><b>${q?"Nothing matches that filter":"🎉 Nothing missing"}</b>${q?"":"Every series you've started is complete."}</div>`:"")+
 (complete.length?`<details class="mmore"><summary>✓ Complete series (${complete.length})</summary><div class="lst">${complete.map(c=>esc(c.title)).join(" · ")}</div></details>`:"")+
 (mm.unmatched?`<details class="mmore"><summary>❔ Couldn't check (${mm.unmatched})</summary><div class="lst">${mm.unmatched} of your ${mm.movies} movies have no IMDb or TMDB match in Plex, so their series can't be looked up. Fix the match in Plex to include them.</div></details>`:"")+
 (hid.size?`<details class="mmore"><summary>🙈 Not listed (${mm.collections.filter(c=>hid.has(c.key)).length})</summary><div class="lst">${mm.collections.filter(c=>hid.has(c.key)).map(c=>`${esc(c.title)} <button class="lnk" style="background:none;border:0;color:var(--seed2);cursor:pointer" onclick="mmHide(${esc(JSON.stringify(c.key))},1)">list again</button>`).join(" · ")}</div></details>`:"")}
let mmT2=0;
let psT,psData=[],psSeq=0;
function psClear(){const i=$("psq");i.value="";clearTimeout(psT);psSeq++;$("psres").innerHTML="";i.focus()}
function psChanged(){clearTimeout(psT);psT=setTimeout(()=>psRun(false),220)}
async function psRun(refresh){const q=$("psq").value.trim(),my=++psSeq;
 if(!q&&!refresh){$("psres").innerHTML="";return}
 if(refresh&&!q){$("psres").innerHTML=`<div class="psnote">Rescanning the drives...</div>`}
 else if(!psData.length||refresh)$("psres").innerHTML=`<div class="psnote">Searching every drive...</div>`;
 let d;try{d=await api("/api/plex_search?"+new URLSearchParams({q,refresh:refresh?"1":""}))}catch(e){if(my==psSeq)$("psres").innerHTML=`<div class="psnote">${esc(e.message)}</div>`;return}
 if(my!=psSeq)return;psData=d.groups;
 const off=d.offline.length?`<div class="psnote"><span class="new">Skipped (not available): ${d.offline.map(esc).join(", ")}</span></div>`:"";
 if(!q){$("psres").innerHTML=`<div class="psnote">Drives rescanned.</div>`+off;return}
 if(!psData.length){$("psres").innerHTML=`<div class="psnote">Nothing called “${esc(q)}” on the Plex PC yet.</div>`+off;return}
 $("psres").innerHTML=psData.map((g,gi)=>{const drives=new Set(g.places.map(p=>p.folder.slice(0,2).toUpperCase()));
  return `<div class="psg"><div class="pt"><span>${g.tv?"📺":"🎬"}</span><span class="nm" title="${esc(g.title)}">${esc(g.title)}</span>${drives.size>1?`<span class="pl split">split over ${drives.size} drives</span>`:""}<span class="pl">${esc(g.library)}</span>${g.tv?`<button class="psmiss" title="Which episodes of this show are you missing?" onclick="event.stopPropagation();missShow(${esc(JSON.stringify(g.title))})">missing eps?</button>`:""}</div>`+
  g.places.map((p,pi)=>{const full=p.folder.replace(/[\\\/]+$/,"")+"\\"+p.name;
   const cnt=p.files!=null?`<span class="c">${p.files} file${p.files==1?"":"s"}</span>`:"";
   const ss=g.tv&&p.subs.length?`<div class="ss">${p.subs.map((x,si)=>`<span onclick="event.stopPropagation();psUse(${gi},${pi},${si})" title="Send new downloads into ${esc(full+"\\"+x.name)}">${esc(x.name)}${x.files!=null?`<i>· ${x.files}</i>`:""}</span>`).join("")}</div>`:"";
   return `<div class="psp" onclick="psUse(${gi},${pi},-1)" title="${esc(full)}"><div class="pp"><span>💾</span><span class="w">${esc(full)}</span>${cnt}<span class="use">${g.tv&&p.dir?"use this":"pick drive"}</span></div>${ss}</div>`}).join("")+`</div>`}).join("")+off}
async function psUse(gi,pi,si){const g=psData[gi],p=g&&g.places[pi];if(!p)return;
 const li=libs.findIndex(l=>l.name==g.library);if(li<0)return;
 if(lib!==libs[li])pickLib(li);
 const f=lib.folders.find(x=>x.path==p.folder);if(f&&!f.ok)f.ok=true;
 folder=p.folder;renderDrives();clearSub();await loadSubs();
 if(g.tv&&p.dir){$("show").value=p.name;await loadSeasons();if(si>=0)$("season").value=p.subs[si].name;else{const ps=pickedSeason();if(ps)$("season").value=seasonName(ps,new Set(p.subs.map(x=>x.name)))}}
 showDest();const d=$("dest");if(d){d.scrollIntoView({block:"nearest",behavior:"smooth"});d.animate([{boxShadow:"0 0 0 3px rgba(229,160,13,.7)"},{boxShadow:"0 0 0 0 rgba(229,160,13,0)"}],{duration:900})}}
function showDest(){
 const sub=subPath().replace(/\//g,"\\");
 const show=$("show").value.trim(),season=$("season").value.trim(),tv=isTvLib();
 let hint="";
 if(show){if(!shows.has(show))hint=`<span class="new">📁 New folder "${esc(show)}" will be created on this drive</span>`;
  else if(tv&&season&&!seasons.has(season))hint=`<span class="hit">✓ Found "${esc(show)}"</span> · <span class="new">📁 new season folder "${esc(season)}"</span>`;
  else{hint=`<span class="hit">✓ Found "${esc(show)}"${tv&&season?" / "+esc(season):""} on this drive</span>`;
   const se=tv&&season&&seasonEps[season];
   if(se){const dup=pickedEps().filter(e=>se.eps.includes(e));
    hint+=` · <span class="hasep" title="Episodes already in this folder">has ${esc(se.runs)}</span>`;
    if(dup.length)hint+=` · <span class="dupep">⚠ already has ${dup.map(e=>"E"+String(e).padStart(2,"0")).join(", ")}</span>`}}}
 $("subhint").innerHTML=hint;
 $("dest").innerHTML=folder?`<b>Lands in:</b> ${esc(folder+(sub?(folder.endsWith("\\")?"":"\\")+sub:""))}`:`<span class="warn">No drive available for this library</span>`;
}
function pixLoader(msg,sub,rows,compact){return `<div class="pixload${compact?" compact":""}"><div class="pl-top"><img src="/pix.svg" alt="" class="pl-pix"><div><div class="pl-msg">${esc(msg)}<span class="pl-dots"><i></i><i></i><i></i></span></div>${sub?`<div class="muted pl-sub">${esc(sub)}</div>`:""}</div></div>`+
 Array.from({length:rows||0},(_,i)=>`<div class="sk"><span class="sk-a" style="width:${[62,48,71,55,66][i%5]}%"></span><span class="sk-b"></span><span class="sk-c"></span></div>`).join("")+`</div>`}
let loadSeq=0;
async function load(path){
 const box=$("rows").closest(".list"),my=++loadSeq,first=!lastEntries;
 if(first)$("rows").innerHTML=pixLoader("Opening your seedbox…","",4,true);
 const h0=box.getBoundingClientRect().height;box.classList.add("loading");
 const done=()=>{if(my!=loadSeq)return;box.classList.remove("loading");
  // keep the old height, then glide to the new one
  box.style.height=h0+"px";box.scrollTop=0;const sh=box.querySelector(".sorthead"),h1=Math.min((sh?sh.offsetHeight:0)+$("rows").offsetHeight+2,window.innerHeight*0.56);
  requestAnimationFrame(()=>{box.style.transition="height .28s ease";box.style.height=h1+"px";
   setTimeout(()=>{if(my==loadSeq){box.style.transition="";box.style.height=""}},320)})};
 try{
  const d=await api("/api/list?path="+encodeURIComponent(path));cur=d.path;
  const rel=cur.slice(root.length).split("/").filter(Boolean);let acc=root;
  let html=`<span data-p="${esc(root)}" onclick="load(this.dataset.p)">☁ Seedbox</span>`;
  for(const p of rel){acc+=(acc.endsWith("/")?"":"/")+p;html+=` / <span data-p="${esc(acc)}" onclick="load(this.dataset.p)">${esc(p)}</span>`}
  if(my!=loadSeq)return;
  $("crumbs").innerHTML=html;lastEntries=d.entries;renderRows();done();
 }catch(err){if(my!=loadSeq)return;$("rows").innerHTML=`<div class="row"><span></span><span class="warn">${esc(err.message)}</span></div>`;done()}
}
let sortKey=localStorage.getItem("sortKey")||"mtime",sortDir=+(localStorage.getItem("sortDir")||-1);
function renderSortHead(){
 const col=(k,l,cls="")=>`<span class="${cls} ${sortKey==k?"on":""}" onclick="setSort('${k}')">${l}${sortKey==k?(sortDir>0?" ▲":" ▼"):""}</span>`;
 $("sorthead").innerHTML=`<span></span>${col("name","Name")}${col("size","Size","r")}${col("mtime","Added","r")}<span></span>`;
}
function setSort(k){if(sortKey==k)sortDir=-sortDir;else{sortKey=k;sortDir=k=="name"?1:-1}
 localStorage.setItem("sortKey",sortKey);localStorage.setItem("sortDir",sortDir);renderSortHead();renderRows()}
function entrySize(e){const t=tors.get(e.name);return e.dir?(t?t.size:0):e.size}
function sorted(list){return [...list].sort((a,b)=>{let v;
 if(sortKey=="name")v=a.name.localeCompare(b.name,undefined,{numeric:true,sensitivity:"base"});
 else if(sortKey=="size")v=entrySize(a)-entrySize(b);
 else v=(a.mtime||0)-(b.mtime||0);
 return v*sortDir||a.name.localeCompare(b.name)})}
const fdate=t=>{if(!t)return"";const d=new Date(t*1000),now=new Date();return d.toDateString()==now.toDateString()?d.toLocaleTimeString([],{hour:"numeric",minute:"2-digit"}):d.toLocaleDateString([],{month:"short",day:"numeric",year:d.getFullYear()==now.getFullYear()?undefined:"2-digit"})};
function renderRows(){
 if(!lastEntries)return;
 $("rows").innerHTML=sorted(lastEntries).map(e=>{const t=tors.get(e.name),busy=t&&!t.complete;
  const badge=t?(t.complete?'<span class="badge done">✓ ready</span>':`<span class="badge dl">⬇ ${t.pct}%</span>`):"";
  const hv=e.dir&&!inEps[e.name]?"":inPlex[e.name],hb=hv?haveBadge(e.name):"";
  if(busy&&picked.has(e.path))picked.delete(e.path);const on=picked.has(e.path);
  return `<div class="row ${on?"sel":""}"><input type=checkbox data-p="${esc(e.path)}" ${on?"checked":""} ${busy?'disabled title="Still downloading"':""} onchange="pick(this)">
   <span class="n">${e.dir?`<span class="dir" data-p="${esc(e.path)}" onclick="load(this.dataset.p)">📁 ${qual(e.name)}${esc(e.name)}</span>`:"📄 "+qual(e.name)+esc(e.name)}</span>
   <span class="sz">${e.dir?(t?fmt(t.size):""):fmt(e.size)}</span><span class="dt" title="${e.mtime?new Date(e.mtime*1000).toLocaleString():""}">${fdate(e.mtime)}</span>
   <span class="rx">${hb&&!busy?hb:badge}${busy||e.dir?"":`<button class="btn sm cget rowget${hv&&haveDim(e.name)?" dim":""}" title="${hv&&haveDim(e.name)?haveTip(e.name,"Copy"):"Copy just this to your Plex PC"}" onclick="getOne(${esc(JSON.stringify(e.path))})">Get</button>`}</span></div>`}).join("")||'<div class="row"><span></span><span class="muted">Empty folder</span></div>';
 updateGo();checkInPlex();
}
let inPlex={},inPlexAsked=new Set(),inEps={};
function sxe(s,e){return (s>=0?"S"+String(s).padStart(2,"0"):"")+(e!=null?"E"+String(e).padStart(2,"0"):"")}
function haveDim(n){return inPlex[n]=="movie"||inPlex[n]=="ep"}
function haveTip(n,verb){const v=inPlex[n],x=inEps[n];if(v=="movie")return `You already have this. ${verb} it anyway?`;
 if(v=="ep")return `You already have ${x&&x.e.length>1?"these episodes":sxe(x.s,x.e[0])}. ${verb} it anyway?`;return ""}
function haveBadge(n){const v=inPlex[n],x=inEps[n];if(!v)return "";
 if(v=="movie")return '<span class="badge inplex" title="Already in your Plex library">🎬 Have it</span>';
 const sn=x&&x.s>=0?`Season ${x.s}`:"this show",runs=x&&x.runs?` (${x.runs})`:"";
 if(v=="ep"){const lbl=x.e.length>1?`Have ${sxe(x.s,x.e[0])}–${sxe(-1,x.e[x.e.length-1])}`:`Have ${sxe(x.s,x.e[0])}`;
  return `<span class="badge inplex" title="Already on your Plex PC. You have ${x.have} episode${x.have==1?"":"s"} of ${esc(sn)}${esc(runs)}">✅ ${lbl}</span>`}
 if(v=="season")return `<span class="badge inplex" title="On your Plex PC: ${esc(sn)}${esc(runs)}. This pack may still have episodes you're missing.">📺 Have ${x.have} ep${x.have==1?"":"s"} of ${x.s>=0?"S"+x.s:"it"}</span>`;
 if(x&&x.e.length){const miss=x.missing||x.e,part=miss.length<x.e.length;
  return `<span class="badge newep" title="You have this show${x.have?", "+esc(sn)+esc(runs):""}, but not ${miss.map(e=>sxe(x.s,e)).join(", ")}">🆕 ${part?`${miss.length} of ${x.e.length} eps new`:"New episode"}</span>`}
 if(x)return `<span class="badge newep" title="You have this show, but nothing from ${esc(sn)} yet">🆕 New season</span>`;
 return '<span class="badge inplex" title="This show is already in Plex (check you have these episodes)">📺 Have show</span>'}
async function checkInPlex(extra){const names=(extra||(lastEntries||[]).map(e=>e.name)).filter(n=>!inPlexAsked.has(n)&&!/^\./.test(n));if(!names.length)return;
 names.forEach(n=>inPlexAsked.add(n));
 try{const d=await api("/api/inplex",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({names})});if(d.pending){names.forEach(n=>inPlexAsked.delete(n));clearTimeout(window._inpT);window._inpT=setTimeout(()=>{checkInPlex();if(lastResults&&lastResults.length)checkInPlex(lastResults.map(r=>r.title));if(window._lastTorD)checkInPlex(window._lastTorD.torrents.filter(t=>t.complete).map(t=>t.name).slice(0,80))},4000);return}
  Object.assign(inPlex,d.have);Object.assign(inEps,d.eps||{});
  if(Object.values(d.have).some(Boolean)){renderRows();if(window._lastTorD)renderDl(window._lastTorD);if(lastResults&&lastResults.length&&lastResults.some(r=>d.have[r.title]))showResults(lastResults,resRanked,resNote,true)}}catch(e){names.forEach(n=>inPlexAsked.delete(n))}}
async function getOne(path){
 picked.clear();picked.set(path,1);renderRows();
 const name=path.split("/").pop(),k=crowdKind(name)[1];
 const want=k=="kan"?/anime/i:k=="ktv"?/tv|show|series/i:k=="kmu"?/music/i:/movie|film/i,li=libs.findIndex(l=>want.test(l.name));if(li>=0&&libs[li]!==lib)pickLib(li);
 try{await autoPlace(name)}catch(e){}
 openConfirm()}
function pick(cb){cb.checked?picked.set(cb.dataset.p,1):picked.delete(cb.dataset.p);cb.closest(".row").classList.toggle("sel",cb.checked);updateGo();
 if(cb.checked&&picked.size==1)autoPlace(cb.dataset.p.split("/").pop())}
let hubLabel=null;
function updateGo(){const n=picked.size;$("go").disabled=!n;$("go").classList.toggle("pulse",n>0);
 const busy=!n&&hubLabel;$("go").classList.toggle("talk",!!busy);
 $("gocount").textContent=n?`Send ${n}`:busy?hubLabel[0]:"Pick files";$("gosub").textContent=n?"to Plex PC":busy?hubLabel[1]:"to Plex PC"}
async function sendTorrents(files){
 if(!files||!files.length)return;
 const fd=new FormData();for(const f of files)fd.append("torrents",f);fd.append("library",lib?lib.name:"");
 $("dropmsg").innerHTML="Sending...";
 try{const d=await api("/api/add_torrent",{method:"POST",body:fd});
  $("dropmsg").innerHTML=d.results.map(r=>`<div class="${r.ok?"ok":"warn"}">${r.ok?"🚀":"✗"} ${esc(r.name)}: ${esc(r.msg)}</div>`).join("");
  setTimeout(torrents,1500);
 }catch(e){$("dropmsg").innerHTML=`<div class="warn">${esc(e.message)}</div>`}
}
function crowdGet(i,src){const t=((src=="r"?window._recent:window._crowd)||[])[i];if(!t||!t.ftp_path)return;
 const k=crowdKind(t.name)[1],want=k=="kan"?/anime/i:k=="ktv"?/tv|show|series/i:k=="kmu"?/music/i:k=="kmv"?/movie|film/i:null;
 const li=want?libs.findIndex(l=>want.test(l.name)):-1;if(li>=0&&libs[li]!==lib)pickLib(li);
 picked.clear();document.querySelectorAll("#rows input[type=checkbox]").forEach(cb=>{cb.checked=false;const r=cb.closest(".row");if(r)r.classList.remove("sel")});
 picked.set(t.ftp_path,1);updateGo();if(k=="ktv"&&!$("show").value){const m=t.name.match(/^(.*?)[ ._-]+(S\d{1,2}|Season)/i);if(m){$("show").value=m[1].replace(/[._]+/g," ").trim();showChanged()}}
 setTimeout(openConfirm,k=="ktv"?600:0)}
function crowdKind(n){
 if(/^\[[^\]]+\]/.test(n)||/\s-\s\d{1,4}(v\d)?\s*[\[(]/.test(n)||/\b(anime|fansub)\b/i.test(n))return["🍥 Anime","kan"];
 if(/\bS\d{1,2}(E\d{1,3})?\b|\bseason[ ._-]?\d|\bcomplete[ ._-]series\b|\b\d{1,2}x\d{2}\b/i.test(n))return["📺 TV","ktv"];
 if(/\b(flac|mp3|320kbps|discography|album)\b/i.test(n))return["🎵 Music","kmu"];
 if(/\b(19|20)\d{2}\b/.test(n))return["🎬 Movie","kmv"];
 return["📁 Other","kot"]}
async function torrents(){
 let d;try{d=await api("/api/torrents")}catch(e){return}
 tors=new Map(d.torrents.map(t=>[t.name,t]));window._lastTorD=d;renderDl(d);
 checkInPlex(d.torrents.filter(t=>t.complete).sort((x,y)=>(y.added||0)-(x.added||0)).slice(0,80).map(t=>t.name))}
function renderDl(d){
 const allActive=d.torrents.filter(t=>!t.complete),active=allActive.filter(t=>t.mine!==false),others=allActive.filter(t=>t.mine===false);
 const running=active.filter(t=>t.active),paused=active.filter(t=>!t.active);
 const shown=showPaused?active:running;let html="";
 if(d.waiting.length)html+=`<div class="muted">⏳ Waiting for the seedbox to pick up: ${d.waiting.map(esc).join(", ")}</div>`;
 if(active.length){html+=`<div class="dlh">⬇ Downloading on seedbox</div>`+(shown.length?"":'<div class="muted">Nothing downloading right now.</div>')+
  shown.map(t=>`<div class="tor"><span class="nm" title="${esc(t.name)}">${esc(t.name)}<span class="muted cmeta">${fmt(t.size)}${t.down_rate?" · "+fmt(t.down_rate)+"/s":""}${t.active?"":" · paused"}</span></span>
   <div class="bar"><div style="width:${t.pct}%"></div></div><span class="badge dl">⬇ ${Math.round(t.pct)}%</span></div>`).join("")+
  (paused.length?`<div class="link" onclick="showPaused=!showPaused;torrents()">${showPaused?"Hide":"Show"} ${paused.length} paused</div>`:"")}
 try{
 const crowd=localStorage.crowdOff?[]:d.torrents.filter(t=>t.mine===false).sort((x,y)=>(y.added||0)-(x.added||0)||(x.complete-y.complete));
 window._crowd=crowd;
 if(crowd.length){const nNew=crowd.filter(t=>t.added&&Date.now()/1000-t.added<86400).length,oRun=crowd.filter(t=>!t.complete&&t.active).length;
  const f=localStorage.crowdF||"all",cnt={};crowd.forEach(t=>{const k=crowdKind(t.name)[1];cnt[k]=(cnt[k]||0)+1});
  const chips=[["all","All",crowd.length],["kmv","🎬 Movies",cnt.kmv],["ktv","📺 TV",cnt.ktv],["kan","🍥 Anime",cnt.kan],["kmu","🎵 Music",cnt.kmu],["kot","📁 Other",cnt.kot]].filter(c=>c[2]);
  const q=(window._crowdQ||"").toLowerCase().split(/\s+/).filter(Boolean),norm=n=>n.toLowerCase().replace(/[._]+/g," ");
  const flt=crowd.filter(t=>(f=="all"||crowdKind(t.name)[1]==f)&&q.every(w=>norm(t.name).includes(w)||(t.who||"").toLowerCase()==w)),list=flt.slice(0,window._crowdAll||q.length?300:12);
  html+=`<details class="cap crowd"${localStorage.crowdOpen?" open":""} ontoggle="localStorage.crowdOpen=this.open?1:''"><summary><span class="ct">👥 On this seedbox</span><span class="muted"> what others are adding${nNew?` · <b>${nNew} new today</b>`:""}${oRun?` · ${oRun} downloading`:""}</span><span class="crowdx" title="Turn this off (you can turn it back on in ⚙ Settings)" onclick="event.preventDefault();event.stopPropagation();localStorage.crowdOff='1';torrents()">✕</span></summary>`+
  `<div class="cchips">${chips.map(c=>`<button class="cchip${f==c[0]?" on":""}" onclick="localStorage.crowdF='${c[0]}';torrents()">${c[1]} <span>${c[2]}</span></button>`).join("")}<input id="crowdq" class="crowdq" placeholder="🔍 Search..." value="${esc(window._crowdQ||"")}" oninput="window._crowdQ=this.value;clearTimeout(window._cqT);window._cqT=setTimeout(torrents,200)" autocomplete="off"></div>`+
  (q.length&&!flt.length?'<div class="muted" style="padding:6px 0">Nothing matches.</div>':"")+
  list.map(t=>{const i=crowd.indexOf(t),k=crowdKind(t.name);const st=t.complete?'<span class="badge done">✓ ready</span>':`<span class="badge dl">⬇ ${Math.round(t.pct)}%</span>`;
   const when=t.added?ago(new Date(t.added*1000)):"";
   const hp=inPlex[t.name];
   return `<div class="crow"><span class="who" title="Their folder">${esc(t.who||"?")}</span><span class="kind ${k[1]}">${k[0]}</span>`+
    `<span class="nm" title="${esc(t.name)}">${esc(t.name)}<span class="muted cmeta">${fmt(t.size)}${when?" · "+when:""}</span></span>${hp&&t.complete?haveBadge(t.name):st}`+
    `<span class="cbtns">`+(t.ftp_dir?`<button class="btn sm" title="Show it in the seedbox list" onclick="load(${esc(JSON.stringify(t.ftp_dir))})">Open</button>`:"")+
    (t.ftp_path&&t.complete?`<button class="btn sm cget${haveDim(t.name)?" dim":""}" title="${haveDim(t.name)?haveTip(t.name,"Copy"):"Copy it to your Plex PC"}" onclick="crowdGet(${i})">Get</button>`:"")+`</span></div>`}).join("")+
  (flt.length>12?`<div class="link" onclick="window._crowdAll=!window._crowdAll;torrents()">${window._crowdAll?"Show fewer":"Show all "+flt.length}</div>`:"")+`</details>`}
 const recent=d.torrents.filter(t=>t.mine!==false&&t.complete).sort((x,y)=>(y.added||0)-(x.added||0)).slice(0,window._recAll?40:6);
 window._recent=recent;
 if(recent.length){const nMine=d.torrents.filter(t=>t.mine!==false&&t.complete).length;html+=`<details class="cap mineRec"${localStorage.mineOpen?" open":""} ontoggle="localStorage.mineOpen=this.open?1:''"><summary><span class="ct">✨ Your recent downloads</span><span class="muted"> · ${nMine} finished, newest first</span></summary>`+recent.map((t,i)=>{const k=crowdKind(t.name),when=t.added?ago(new Date(t.added*1000)):"";
   return `<div class="crow mine"><span class="kind ${k[1]}">${k[0]}</span><span class="nm" title="${esc(t.name)}">${esc(t.name)}<span class="muted cmeta">${fmt(t.size)}${when?" · "+when:""}</span></span>${haveBadge(t.name)||'<span class="badge done">✓ ready</span>'}`+
   `<span class="cbtns">`+(t.ftp_dir?`<button class="btn sm" title="Show it in Seedbox files" onclick="load(${esc(JSON.stringify(t.ftp_dir))})">Open</button>`:"")+
   (t.ftp_path?`<button class="btn sm cget${haveDim(t.name)?" dim":""}" title="${haveDim(t.name)?haveTip(t.name,"Copy"):"Copy it to your Plex PC"}" onclick="crowdGet(${i},'r')">Get</button>`:"")+`</span></div>`}).join("")+
  (d.torrents.filter(t=>t.mine!==false&&t.complete).length>6?`<div class="link" onclick="window._recAll=!window._recAll;torrents()">${window._recAll?"Show fewer":"Show more"}</div>`:"")+`</details>`}
 }catch(e){console.error("seedbox feed",e)}
 if(!d.available&&d.error)html+=`<div class="muted">Download progress unavailable: ${esc(d.error)}</div>`;
 const ae=document.activeElement,cqF=ae&&ae.id=="crowdq",cqS=cqF?[ae.selectionStart,ae.selectionEnd]:null;
 $("dlpanel").innerHTML=html;
 if(cqF&&$("crowdq")){const c=$("crowdq");c.focus();try{c.setSelectionRange(cqS[0],cqS[1])}catch(_){}}renderRows();hub();
}
function hub(){
 const run=lastJobs.filter(j=>j.status=="running"||j.status=="queued");
 const dl=[...tors.values()].filter(t=>!t.complete&&t.active&&t.mine!==false);
 // grabs: from the moment Get is clicked until the copy to Plex is done
 const g=lastAutos.filter(a=>a.status=="downloading"||a.status=="copying");
 const gReady=g.filter(a=>a.status=="downloading"&&a.pct>=100),gWait=g.filter(a=>a.status=="downloading"&&(a.pct==null||a.pct<100));
 const cpOn=run.length>0||gReady.length>0,dlOn=!cpOn&&(dl.length>0||gWait.length>0);
 const m=$("mid");m.classList.toggle("cp",cpOn);m.classList.toggle("dl",dlOn);m.classList.toggle("flowing",cpOn);
 let h="";
 if(run.length){const tot=run.reduce((a,j)=>a+(j.bytes_total||0),0),done=run.reduce((a,j)=>a+(j.bytes_done||0),0),pct=tot?Math.round(100*done/tot):0;
  const cur=run.find(j=>j.current);h=`<b>🚚 Copying to Plex ${pct}%</b>${cur?esc(cur.current).slice(0,40):""}<div class="bar"><div style="width:${pct}%"></div></div>`}
 else if(gReady.length){h=`<b>📦 Downloaded!</b>Getting the copy to Plex ready...`}
 else if(!dl.length&&gWait.length){const a=gWait[0];h=`<b>⬇ ${a.pct!=null?"Seedbox downloading "+a.pct+"%":"Sending to the seedbox..."}</b>${esc(a.name).slice(0,40)}<div class="bar"><div style="width:${a.pct||0}%"></div></div>`}
 else if(dl.length){const rate=dl.reduce((a,t)=>a+(t.down_rate||0),0),sz=dl.reduce((a,t)=>a+t.size,0),dn=dl.reduce((a,t)=>a+t.size*t.pct/100,0),pct=sz?Math.round(100*dn/sz):0;
  h=`<b>⬇ Seedbox downloading ${pct}%</b>${dl.length} item${dl.length>1?"s":""}${rate?" · "+fmt(rate)+"/s":""}<div class="bar"><div style="width:${pct}%"></div></div>`}
 $("hubmsg").innerHTML=h;
 const cpPct=run.length?(()=>{const t=run.reduce((a,j)=>a+(j.bytes_total||0),0),d=run.reduce((a,j)=>a+(j.bytes_done||0),0);return t?Math.round(100*d/t):0})():0;
 // The Now bar only follows what you started here (Get, or copies). Other downloads on the seedbox show in the Seedbox panel.
 const mine=gWait.filter(a=>a.pct!=null),dlPct=mine.length?Math.round(mine.reduce((x,a)=>x+a.pct,0)/mine.length):null;
 hubLabel=run.length?["Moving to server",cpPct+"%"]:gReady.length?["Getting ready","to move"]:gWait.length?(dlPct==null?["Sending to","seedbox"]:["Downloading to seedbox",dlPct+"%"]):null;
 const nowName=(run.find(j=>j.current)||{}).current||(g[0]||{}).name||"";
 const nw=$("now"),isCp=run.length>0||gReady.length>0;nw.classList.toggle("live",!!hubLabel);nw.classList.toggle("cp",!!hubLabel&&isCp);nw.classList.toggle("dl",!!hubLabel&&!isCp);
 if(hubLabel){nw.style.display="block";$("nowmini").innerHTML=`<span class="dot"></span>${esc(hubLabel[0])}${hubLabel[1]=="to move"?"":" "+esc(hubLabel[1])}<span class="nm">${esc(nowName)}</span>`;
  $("nowline").firstElementChild.style.width=(run.length?cpPct:gReady.length?100:(dlPct??8))+"%"}
 updateGo();
}
async function openConfirm(){
 if(!folder){alert("No available drive for this library.");return}
 const subfolder=subPath(),paths=[...picked.keys()];
 const q=new URLSearchParams({library:lib.name,folder,subfolder});paths.forEach(p=>q.append("path",p));
 let chk;try{chk=await api("/api/check?"+q)}catch(e){alert(e.message);return}
 pendingCheck={paths,subfolder};
 $("mfrom").innerHTML=paths.map(p=>`<div>${tors.get(p.split("/").pop())?"🎞":"📄"} ${esc(p.split("/").pop())}</div>`).join("");
 $("mto").innerHTML=`<div>${libEmoji(lib.name)} <b>${esc(lib.name)}</b></div><div style="font-family:Consolas,monospace;margin-top:6px;word-break:break-all">${esc(chk.dest)}</div><div class="muted" style="margin-top:6px">${fmt(chk.free)} free on this drive</div>`;
 const ex=chk.items.filter(i=>i.exists);
 $("mwarn").innerHTML=ex.length?`<div class="warn" style="margin-bottom:8px">⚠ Already on the Plex PC (will be skipped, not overwritten): ${ex.map(i=>esc(i.target)).join(", ")}</div>`:"";
 $("modal").classList.add("show");
}
function closeConfirm(){$("modal").classList.remove("show")}
async function doCopy(){
 const {paths,subfolder}=pendingCheck;$("mgo").disabled=true;
 try{await api("/api/copy",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({library:lib.name,folder,subfolder,paths})});
  picked.clear();closeConfirm();renderRows();jobs();
 }catch(e){alert(e.message)}finally{$("mgo").disabled=false}
}
function baseName(p){p=String(p||"").replace(/[\\/]+$/,"");return p.split(/[\\/]/).pop()||p}
function jobNames(j,badge){const n=(j.items||[]).map(baseName);
 const first=`<div class="h"><div class="jname" title="${esc(n.join("\n"))}">${n.length?esc(n[0]):esc(j.library)}</div>${badge||""}</div>`;
 if(n.length==1)return first;
 return `${first}<details class="jmore" data-m="${j.id}" ${openM.has(j.id)?"open":""} ontoggle="this.open?openM.add(this.dataset.m):openM.delete(this.dataset.m)"><summary class="muted">and ${n.length-1} more</summary><ul>${n.slice(1).map(x=>`<li>${esc(x)}</li>`).join("")}</ul></details>`}
function plexScanLine(j){const s=j.plex_scan;if(!s)return"";
 const cls=s.ok===true?"ok":s.ok===false?"bad":"wait",ic=s.ok===true?"📺":s.ok===false?"⚠️":"⏳";
 return `<div class="pscan ${cls}">${ic} ${esc(s.msg)}${s.ok!==null&&j.status=="done"?` <button class="btn mini" onclick="plexRescan('${j.id}')">${s.ok?"Scan again":"Try again"}</button>`:""}</div>`}
async function plexRescan(id){try{await api("/api/jobs/"+id+"/plex_scan",{method:"POST"})}catch(e){}jobs();setTimeout(jobs,2500)}
async function jobs(){
 let d;try{d=await api("/api/jobs")}catch(e){return}
 lastJobs=d.jobs;renderNow();
 hub();
 if(!d.jobs.length)return;
 $("jobs").innerHTML=d.jobs.map(j=>{const pct=j.status=="done"?100:(j.bytes_total?Math.min(100,j.bytes_done/j.bytes_total*100):0);
  const n=j.items.length,err=j.status=="error"?(j.log.filter(l=>/ERROR:/.test(l)).pop()||"").replace(/^.*?ERROR:\s*/,""):"";
  const badge=`<span class="badge ${j.status=="done"?"done":j.status=="error"?"err":j.status=="running"?"inplex":""}">${{queued:"Waiting",running:`Copying ${pct.toFixed(0)}%`,done:"✓ Done",error:"⚠ Problem"}[j.status]||esc(j.status)}</span>`;
  const size=j.status=="done"?`${fmt(j.bytes_total)} copied`:j.status=="queued"?"Waiting to start":`${fmt(j.bytes_done)} of ${fmt(j.bytes_total)}`;
  return `<div class="job ${esc(j.status)}">${jobNames(j,badge)}
  <div class="jmeta" title="${esc(j.dest)}"><span>${libEmoji(j.library)} ${esc(j.library)}${n>1?` · ${n} items`:""}</span><span>→</span><span class="jp"><bdi dir="ltr">${esc(j.dest)}</bdi></span></div>
  ${j.status=="running"&&j.current&&!(n==1&&baseName(j.current)==baseName(j.items[0]))?`<div class="jnow" title="${esc(j.current)}">Now: ${esc(baseName(j.current))}</div>`:""}
  <div class="bar"><div style="width:${pct}%"></div></div>
  ${err?`<div class="jerr">⚠ ${esc(err)}</div>`:""}
  ${plexScanLine(j)}
  <div class="jfoot"><span>${size}</span><details data-j="${j.id}" ${openJ.has(j.id)?"open":""} ontoggle="this.open?openJ.add(this.dataset.j):openJ.delete(this.dataset.j)"><summary>${openJ.has(j.id)?"Hide log ▴":"Show log ▾"}</summary><pre>${esc(j.log.join("\n"))}</pre></details></div></div>`}).join("");
}
document.addEventListener("keydown",e=>{if(e.key=="Escape"){closeConfirm();$("smodal").classList.remove("show")}});
/* The house cats watch your mouse, and trot over to wherever you click */
(function(){const box=$("housecats");if(!box)return;const btn=$("beastbtn"),cats=[...box.querySelectorAll(".cat")],gap=[-64,0,66];
 let tx=null,busyUntil=0,leaving=false;const out=()=>!box.classList.contains("off")&&!leaving;
 const rnd=(a,b)=>a+Math.random()*(b-a),pick=a=>a[Math.floor(Math.random()*a.length)],yarnEl=box.querySelector(".yarn"),sched=(f,ms)=>setTimeout(f,ms);
 const W=()=>box.clientWidth,cw=c=>c.getBoundingClientRect().width||80,X=c=>parseFloat(c.style.left)||0;
 /* poses: lie (loaf), sit, stand (walks), str (stretch) */
 function P(c,p){if(p!="stand"){if(leaving)return;c._gid=(c._gid||0)+1;if(c.classList.contains("run")||c.style.transition.indexOf("left")>=0){const cur=getComputedStyle(c).left;c.style.transition="none";c.style.left=cur;c.classList.remove("run")}}clearTimeout(c._st);c.dataset.p=p}
 function settle(c,ms){clearTimeout(c._st);c._st=setTimeout(()=>{if(c.dataset.p=="stand"&&!c.classList.contains("run"))P(c,Math.random()<.55?"sit":"lie")},ms)}
 const face=(c,right)=>c.classList.toggle("r",!!right);
 const clear=c=>c.classList.remove("sleep","groom","lean-l","lean-r","wiggle","pounce","run","side","curl","roll");
 function wake(){cats.forEach(clear);gap.splice(0,3,-64,0,66)}
 /* keep off the app: the parts of the strip covered by panels or buttons are off-limits */
 function free(){const r=box.getBoundingClientRect(),top=r.bottom-130,bot=r.bottom,w=W(),bl=[];
  document.querySelectorAll("section,#go,#hubmsg:not(:empty)").forEach(el=>{if(box.contains(el))return;const q=el.getBoundingClientRect();if(!q.width||!q.height||q.bottom<top||q.top>bot)return;bl.push([q.left-r.left-8,q.right-r.left+8])});
  bl.sort((a,b)=>a[0]-b[0]);const fr=[];let x=0;for(const [a,b] of bl){if(a>x)fr.push([x,Math.min(a,w)]);x=Math.max(x,b)}if(x<w)fr.push([x,w]);return fr}
 function spot(c,x,anyZone){const fr=free(),n=cw(c),fits=fr.filter(z=>z[1]-z[0]>=n+8);if(!fits.length)return null;
  const cx=X(c)+n/2,home=fits.find(z=>cx>=z[0]&&cx<=z[1]);const pool=(!anyZone&&home)?[home]:fits;
  let best=null,bd=1e9;for(const z of pool){const lo=z[0]+4,hi=z[1]-n-4,l=Math.max(lo,Math.min(hi,x-n/2)),d=Math.abs(l+n/2-x);if(d<bd){bd=d;best=l}}return best}
 const tgt=(c,x)=>{const sp=spot(c,x);return sp==null?X(c):sp},bigZone=()=>{const fr=free();let z=[0,0];fr.forEach(f=>{if(f[1]-f[0]>z[1]-z[0])z=f});return z},eta=(c,x,spd)=>Math.max(350,Math.abs(tgt(c,x)-X(c))/(spd||80)*1000);
 /* walk (or trot when spd is high) to x at spd px/s; legs and bob match the pace */
 function go(c,x,spd,delay){spd=spd||80;delay=delay||0;const gid=c._gid=(c._gid||0)+1;
  sched(()=>{if(c._gid!==gid||leaving)return;const nx=tgt(c,x),old=X(c),ms=Math.max(350,Math.abs(nx-old)/spd*1000),up=c.dataset.p=="stand"?0:240;clear(c);P(c,"stand");
   if(Math.abs(nx-old)>3)face(c,nx>old);c.style.setProperty("--tilt",(nx<old?-2:2)+"deg");c.style.setProperty("--step",(spd>=150?.34:spd>=110?.44:.6)+"s");
   c.style.transition=`left ${ms}ms cubic-bezier(.3,.05,.6,.95) ${up}ms`;c.classList.add("run");c.style.left=nx+"px";
   sched(()=>{if(c._gid!==gid)return;c.classList.remove("run");c.style.transition="none";settle(c,rnd(1200,3500))},ms+up)},delay)}
 function snap(x){cats.forEach((c,i)=>{c.style.transition="none";c.style.left=Math.max(4,Math.min(W()-cw(c)-4,x+gap[i]-cw(c)/2))+"px"})}
 function place(x){let t=0;cats.forEach((c,i)=>{t=Math.max(t,eta(c,x+gap[i],95)+i*150);go(c,x+gap[i],95,i*150)});return t+300}
 function blinkLoop(){cats.forEach(c=>{if(Math.random()<.5&&!c.classList.contains("sleep")){c.classList.add("blink");setTimeout(()=>c.classList.remove("blink"),160)}});setTimeout(blinkLoop,rnd(2500,5000))}
 blinkLoop();
 function lieDown(c,cls,d){clear(c);P(c,"lie");if(cls){void c.offsetWidth;c.classList.add(cls);if(d)sched(()=>c.classList.remove(cls),d)}}
 function hopUp(c){clear(c);P(c,"stand");void c.offsetWidth;c.classList.add("roll");sched(()=>{c.classList.remove("roll");settle(c,rnd(1500,3000))},950)}
 function doStretch(c){clear(c);P(c,"str");sched(()=>{if(c.dataset.p=="str")P(c,"sit")},2300)}
 function doGroom(c){clear(c);P(c,"sit");void c.offsetWidth;c.classList.add("groom");sched(()=>c.classList.remove("groom"),1900)}
 const acts={
  wander(){let t=0;cats.forEach((c,i)=>{const x=X(c)+cw(c)/2+rnd(-220,220),d=i*rnd(200,700);t=Math.max(t,eta(c,x,70)+d);go(c,x,70,d)});return t+800},
  chase(){const o=[0,1,2].sort(()=>Math.random()-.5),bz=bigZone();if(bz[1]-bz[0]<360)return 500;let t=0;
   for(let k=0;k<3;k++){const x=Math.max(bz[0]+70,Math.min(bz[1]-70,X(cats[o[0]])+rnd(-300,300)));o.forEach((ci,j)=>go(cats[ci],x+(j-1)*40,170,t+j*260));t+=2200}
   return t+900},
  pounce(){const [a,b]=[0,1,2].sort(()=>Math.random()-.5);const ca=cats[a],cb=cats[b];clear(ca);clear(cb);P(ca,"stand");P(cb,"stand");face(cb,X(ca)>X(cb));cb.classList.add("wiggle");
   sched(()=>{go(ca,X(cb)+cw(cb)/2+(X(ca)<X(cb)?-30:30),260,0);sched(()=>{ca.classList.remove("run");ca.classList.add("pounce")},20)},700);
   sched(()=>{ca.classList.add("wiggle");cb.classList.add("wiggle")},1300);sched(()=>{clear(ca);clear(cb);settle(ca,800);settle(cb,1500)},2900);return 3200},
  yarn(){const bz=bigZone();if(bz[1]-bz[0]<300)return 500;let x=rnd(bz[0]+40,bz[1]-40),rot=0,t=0;yarnEl.style.transition="none";yarnEl.style.left=(Math.random()<.5?-30:W()+10)+"px";void yarnEl.offsetWidth;yarnEl.style.transition="";yarnEl.classList.add("on");
   const bounces=3+Math.floor(Math.random()*3);
   for(let k=0;k<bounces;k++){const tx=k==0?x:Math.max(bz[0]+40,Math.min(bz[1]-40,x+rnd(-260,260)));sched(()=>{const from=parseFloat(yarnEl.style.left)||0;rot+=(tx-from)*3;yarnEl.style.left=(tx-12)+"px";yarnEl.querySelector(".spin").style.transform=`rotate(${rot}deg)`;
     cats.forEach((c,i)=>go(c,tx+(i-1)*44,140,350+i*230));
     sched(()=>{const c=pick(cats);if(!c.classList.contains("run"))c.classList.add("pounce")},2000)},t);t+=2600}
   sched(()=>yarnEl.classList.remove("on"),t+400);return t+900},
  stretch(){doStretch(pick(cats));return 2200},
  groom(){doGroom(pick(cats));return 2200},
  sit(){const c=pick(cats);clear(c);P(c,"sit");return 1500},
  cuddle(){const bz=bigZone();if(bz[1]-bz[0]<300)return 500;wake();const m=Math.max(bz[0]+140,Math.min(bz[1]-140,X(cats[1])+cw(cats[1])/2+rnd(-200,200)));let t=0;cats.forEach((c,i)=>{t=Math.max(t,eta(c,m+gap[i],80)+i*200+240);go(c,m+gap[i],80,i*200)});
   sched(()=>{cats.forEach(c=>lieDown(c));cats[0].classList.add("lean-r");cats[2].classList.add("lean-l")},t+200);
   sched(()=>cats.forEach((c,i)=>sched(()=>c.classList.add("sleep"),i*700)),t+1500);
   const d=t+rnd(11000,16000);sched(()=>{wake();cats.forEach(c=>{if(c.dataset.p=="lie"&&Math.random()<.5)doStretch(c)})},d);return d+300},
  nap(){const c=pick(cats);lieDown(c,"sleep",rnd(7000,11000));return 1500},
  side(){const c=pick(cats);lieDown(c,"side",rnd(6000,10000));return 1500},
  curl(){const c=pick(cats);lieDown(c,"curl",rnd(7000,12000));return 1500},
  roll(){hopUp(pick(cats));return 1200},
  meow(c){c=c||pick(cats);const m=box.querySelector(".meow"),r=c.getBoundingClientRect(),b=box.getBoundingClientRect();
   if(c.dataset.p=="lie"&&!c.classList.contains("sleep"))P(c,"sit");
   m.textContent=pick(["meow!","mrrp?","mew!","purrr…","mrow!","nya~"]);m.style.left=(r.left-b.left+r.width*.35)+"px";m.style.bottom=Math.min(r.height-14,140)+"px";
   m.classList.add("on");clearTimeout(m._t);m._t=setTimeout(()=>m.classList.remove("on"),1400);c.classList.add("blink");setTimeout(()=>c.classList.remove("blink"),300);return 1500}};
 /* each cat lives its own life (explore, nap, groom, stretch, sit, meow, hop); now and then they get together to chase, play with yarn, pounce or cuddle */
 const solo={
  explore(c){const x=rnd(60,W()-60),spd=rnd(55,90);if(Math.abs(tgt(c,x)-X(c))<20)return 1500;go(c,x,spd,0);return eta(c,x,spd)+800},
  nap(c){const d=rnd(6000,14000);lieDown(c,"sleep",d);return d},
  curl(c){const d=rnd(6000,12000);lieDown(c,"curl",d);return d},
  side(c){const d=rnd(5000,9000);lieDown(c,"side",d);return d},
  groom(c){doGroom(c);return 2200},stretch(c){doStretch(c);return 2700},
  sit(c){clear(c);P(c,"sit");return rnd(2500,5000)},meow(c){acts.meow(c);return 1600},hop(c){hopUp(c);return 1300}};
 const sw=[["explore",7],["nap",3],["curl",1],["side",1],["groom",2],["stretch",2],["sit",3],["meow",1],["hop",1]],stot=sw.reduce((a,w)=>a+w[1],0);
 const gw=[["chase",3],["yarn",3],["pounce",3],["cuddle",3]],gtot=gw.reduce((a,w)=>a+w[1],0);
 const wpick=(ws,tot)=>{let r=Math.random()*tot;for(const [k,w] of ws){if((r-=w)<0)return k}return ws[0][0]};
 function soloLoop(){const now=Date.now();if(now>=busyUntil&&!document.hidden&&out())cats.forEach(c=>{if(now>=(c._busy||0)){
   if(c.classList.contains("sleep")&&Math.random()<.5){c._busy=now+rnd(2000,5000);return}
   c._busy=now+solo[wpick(sw,stot)](c)+rnd(600,3000)}});setTimeout(soloLoop,700)}
 function groupLoop(){const now=Date.now();if(now>=busyUntil&&!document.hidden&&out()&&Math.random()<.3){wake();busyUntil=now+acts[wpick(gw,gtot)]();cats.forEach(c=>c._busy=busyUntil+rnd(0,2000))}
  setTimeout(groupLoop,rnd(8000,15000))}
 setTimeout(soloLoop,3000);setTimeout(groupLoop,12000);
 function blockedRects(){const r=box.getBoundingClientRect(),top=r.bottom-130;return [...document.querySelectorAll("section,#go,#hubmsg:not(:empty)")].map(el=>box.contains(el)?null:el.getBoundingClientRect()).filter(q=>q&&q.width&&q.height&&q.bottom>=top&&q.top<=r.bottom)}
 function onApp(c,bl){const r=c.getBoundingClientRect();if(!r.width)return false;const L=r.left+r.width*.1,R=r.right-r.width*.1,T=r.bottom-r.height*.7,B=r.bottom-2;return bl.some(q=>L<q.right+4&&R>q.left-4&&T<q.bottom&&B>q.top)}
 function openSpot(c){const fr=free(),n=cw(c),fits=fr.filter(z=>z[1]-z[0]>=n+8);if(!fits.length)return null;const cx=X(c)+n/2,others=cats.filter(o=>o!==c).map(o=>X(o)+cw(o)/2);
  let best=null,bs=1e9;fits.forEach(z=>{for(let l=z[0]+4;l<=z[1]-n-4;l+=12){const m=l+n/2;const s=Math.abs(m-cx)+others.reduce((a,o)=>a+(Math.abs(o-m)<70?400:0),0);if(s<bs){bs=s;best=l}}});return best}
 function guard(){if(!out())return;const bl=blockedRects(),fr=free();cats.forEach(c=>{const l=X(c),rr=l+cw(c);if(rr<=0||l>=W())return;const targetOk=fr.some(z=>l>=z[0]-2&&rr<=z[1]+2);
   if(targetOk&&!onApp(c,bl)){c.classList.remove("tuck");return}
   if(c._esc)return;const sp=openSpot(c);c._gid=(c._gid||0)+1;c.classList.remove("run");c.classList.add("tuck");if(sp==null)return;
   /* slip away under the panel and pop out in an open spot, never walking across the app */
   c._esc=1;c._busy=Date.now()+3000;setTimeout(()=>{c.style.transition="none";c.style.left=sp+"px";clear(c);P(c,Math.random()<.5?"sit":"lie");void c.offsetWidth;c.classList.remove("tuck");c._esc=0},450)})}
 setInterval(guard,400);window.addEventListener("scroll",()=>{clearTimeout(guard._t);guard._t=setTimeout(guard,80)},{passive:true});
 /* unleash: trot in from the left edge; put away: stand up and trot off the right edge */
 function label(on){btn.textContent=on?"🧺 Put them away":"🐾 Unleash the beasts"}
 function setOut(on,quiet){try{localStorage.catsOn=on?"1":"0"}catch(e){}if(on||quiet)label(on);
  if(on){leaving=false;box.classList.remove("off");document.body.classList.add("catsout");wake();tx=null;
   if(quiet){snap(W()/2);cats.forEach((c,i)=>{const sp=openSpot(c);if(sp==null)c.classList.add("tuck");else c.style.left=sp+"px";P(c,"lie");sched(()=>c.classList.add("sleep"),400+i*500)});return}
   /* walk in from a screen edge only through open space; a cat whose open spot is boxed in by panels just pops up there */
   let t=0;const fits=free().filter(z=>z[1]-z[0]>=140),wsum=fits.reduce((a,z)=>a+z[1]-z[0],0);
   cats.forEach((c,i)=>{const d=60+(2-i)*260;c.style.transition="none";P(c,"stand");
    if(!fits.length){c.classList.add("tuck");return}
    let r=Math.random()*wsum,z=fits[0];for(const f of fits){if((r-=f[1]-f[0])<0){z=f;break}}
    const x=rnd(z[0]+70,z[1]-70);
    if(z[0]<=1){c.style.left=(-150-i*60)+"px";face(c,true)}
    else if(z[1]>=W()-1){c.style.left=(W()+40+i*60)+"px";face(c,false)}
    else{c.style.left=Math.max(z[0]+4,Math.min(z[1]-cw(c)-4,x-cw(c)/2))+"px";c.classList.add("tuck");sched(()=>{c.classList.remove("tuck");P(c,"sit")},d+300);t=Math.max(t,d+800);return}
    void c.offsetWidth;t=Math.max(t,Math.abs(x-X(c))/150*1000+d+240);go(c,x,150,d)});
   sched(()=>acts.meow(cats[1]),t+200);busyUntil=Date.now()+t+4000;return}
  if(quiet){box.classList.add("off");document.body.classList.remove("catsout");return}
  /* leave by the nearest screen edge that can be reached through open space; otherwise slip away in place */
  leaving=true;btn.disabled=true;let tt=0;const fr=free();
  cats.slice().sort((a,b)=>X(b)-X(a)).forEach((c,i)=>{const l=X(c),n=cw(c),z=fr.find(f=>l>=f[0]-2&&l+n<=f[1]+2),d=150+i*300;
   const toR=z&&z[1]>=W()-1,toL=z&&z[0]<=1,right=toR&&(!toL||l+n/2>W()/2);
   if(!toR&&!toL){sched(()=>{c._gid=(c._gid||0)+1;clear(c);c.classList.add("tuck")},d);tt=Math.max(tt,d+500);return}
   const dest=right?W()+40:-n-150,ms=Math.max(800,Math.abs(dest-l)/170*1000),up=c.dataset.p=="stand"?0:240;tt=Math.max(tt,d+ms+up);
   sched(()=>{c._gid=(c._gid||0)+1;clear(c);P(c,"stand");face(c,right);c.style.setProperty("--step",".36s");c.classList.add("run");
    c.style.transition=`left ${ms}ms cubic-bezier(.4,0,.9,.7) ${up}ms`;c.style.left=dest+"px"},d)});
  sched(()=>{box.classList.add("off");document.body.classList.remove("catsout");leaving=false;btn.disabled=false;label(false);cats.forEach(c=>{clear(c);c.classList.remove("tuck");P(c,"lie")})},tt+150)}
 btn.addEventListener("click",e=>{e.stopPropagation();if(!leaving)setOut(box.classList.contains("off"))});
 setOut(localStorage.catsOn==="1",true);
 window.addEventListener("resize",()=>out()&&snap(tx==null?W()/2:tx));
 document.addEventListener("click",e=>{if(!out())return;const r=box.getBoundingClientRect();
  if(e.clientY>=r.top-30&&e.clientY<=r.bottom+10){ // clicked down by the cats: do something fun
   const near=cats.slice().sort((a,b)=>Math.abs(a.getBoundingClientRect().left+cw(a)/2-e.clientX)-Math.abs(b.getBoundingClientRect().left+cw(b)/2-e.clientX))[0];
   const act=pick(["pounce","roll","meow","chase","yarn","side","curl","stretch","groom","meow","sit"]);
   if(act=="meow")acts.meow(near);else if(act=="stretch")doStretch(near);else if(act=="groom")doGroom(near);else if(act=="sit"){clear(near);P(near,"sit")}
   else if(act=="roll")hopUp(near);else if(["side","curl"].includes(act)){cats.forEach(c=>{if(c!==near)c.classList.remove("side","curl")});lieDown(near,act,rnd(4000,7000))}
   else{acts[act]();busyUntil=Date.now()+5000}near._busy=Date.now()+5000;return}
  tx=e.clientX-r.left;wake();busyUntil=Date.now()+place(tx)+2500;cats.forEach(c=>c._busy=busyUntil+rnd(500,4000))});
 let raf=0,mx=0,my=0;
 document.addEventListener("mousemove",e=>{mx=e.clientX;my=e.clientY;if(!raf)raf=requestAnimationFrame(look)});
 function look(){raf=0;if(!out())return;cats.forEach(c=>{const r=c.getBoundingClientRect();if(!r.width)return;
   const cx=r.left+r.width*.4,cy=r.top+r.height*.35,dx=mx-cx,dy=my-cy,d=Math.hypot(dx,dy)||1,k=Math.min(1,d/200);
   const ox=(dx/d)*2.2*k,oy=(dy/d)*1.8*k;c.querySelectorAll(".pu").forEach(p=>p.setAttribute("transform",`translate(${ox.toFixed(2)} ${oy.toFixed(2)})`))})}
})();
init();
</script></body></html>
"""


# --------------------------------------------------------------------------
# First-run setup: when there's no config.json yet, serve a setup page on this
# PC only (127.0.0.1), test each connection, then write config.json and the
# saved passwords. An existing config.json is never touched by this.
# --------------------------------------------------------------------------

setup_app = Flask("seedbox_picker_setup")
SETUP_PORTS = {"ftps": 21, "ftp": 21, "sftp": 22}


def _setup_cfg(b, proto=None, port=None):
    """Build a config dict from the setup form (no passwords in it)."""
    proto = (proto or b.get("protocol") or "ftps").lower()
    if proto not in SETUP_PORTS:
        abort(400, "Connection type must be FTPS, SFTP or FTP")
    host = (b.get("host") or "").strip()
    host = host.split("://")[-1].split("@")[-1].strip("/").split("/")[0]
    if ":" in host:
        host = host.split(":")[0]
    if not host or " " in host:
        abort(400, "Enter your seedbox's server address, e.g. yourname.seedbox.example")
    try:
        port = int(port or b.get("port") or SETUP_PORTS[proto])
    except ValueError:
        abort(400, "The port must be a number")
    user = (b.get("username") or "").strip()
    if not user:
        abort(400, "Enter your seedbox username")
    return {"seedbox": {"protocol": proto, "host": host, "port": port, "username": user, "remote_root": "/",
                        "allow_untrusted_certificate": bool(b.get("untrusted")),
                        "downloads_dir": (b.get("downloads_dir") or "").strip() or "/",
                        "watch_dir": (b.get("watch_dir") or "").strip(),
                        "home": (b.get("home") or "").strip(),
                        "seedbox_base": (b.get("seedbox_base") or "").strip()},
            "libraries": {}, "rutorrent": {}, "prowlarr": {}}


def _try_connect(b, proto, port):
    global CFG, PASSWORD
    CFG = _setup_cfg(b, proto, port)
    PASSWORD = b.get("password") or ""
    return connect()


def _friendly_conn_error(ex, host, proto, port):
    t = str(ex)
    if t.startswith("530") or "Login incorrect" in t or "Authentication failed" in t or type(ex).__name__ == "AuthenticationException":
        return "login", "The seedbox said the username or password isn't right. Check them (they're case-sensitive)."
    if "CERTIFICATE_VERIFY_FAILED" in t or "certificate" in t.lower():
        return "cert", ("Connected, but the seedbox uses its own security certificate (common for seedboxes). "
                        "Tick “Trust my seedbox’s own security certificate” below if this is your seedbox.")
    if "timed out" in t or "getaddrinfo" in t or "Name or service" in t or "refused" in t.lower():
        return "reach", f"Couldn't reach {host} on port {port} ({proto.upper()}). Check the address and port."
    return "other", f"{proto.upper()} on port {port}: {t}"


def _setup_connect(b):
    """Connect with what the form says; with protocol "auto", try FTPS, SFTP and FTP in turn."""
    if not (b.get("password") or ""):
        abort(400, "Enter your seedbox password")
    proto = (b.get("protocol") or "auto").lower()
    tries = [(proto, b.get("port"))] if proto != "auto" else (
        [("ftps", b.get("port") or 21), ("sftp", b.get("port") or 22), ("ftp", b.get("port") or 21)]
        if b.get("port") else [("ftps", 21), ("sftp", 22), ("ftp", 21)])
    errors = []
    for pr, pt in tries:
        try:
            r = _try_connect(b, pr, pt)
            r.list("/")
            return r
        except Exception as ex:
            kind, msg = _friendly_conn_error(ex, CFG["seedbox"]["host"] if CFG else "", pr, CFG["seedbox"]["port"] if CFG else pt)
            if kind in ("login", "cert"):
                abort(400, json.dumps({"kind": kind, "msg": msg}))
            errors.append(msg)
    abort(400, json.dumps({"kind": "reach", "msg": errors[0] if len(errors) == 1 else
                           "Couldn't connect with FTPS, SFTP or FTP. Check the server address (and the port, if your provider gave one)."}))


def _seedbox_folders(r, depth2=40):
    top = [e for e in r.list("/") if e["dir"] and not e["name"].startswith(".")]
    folders = [e["path"] for e in top]
    for e in top[:30]:
        try:
            folders += [c["path"] for c in r.list(e["path"]) if c["dir"] and not c["name"].startswith(".")][:depth2]
        except Exception:
            pass
    return sorted(folders, key=str.lower)


@setup_app.errorhandler(Exception)
def setup_error(ex):
    from werkzeug.exceptions import HTTPException
    if isinstance(ex, HTTPException):
        return jsonify(error=ex.description), ex.code
    print(f"[setup] {ex!r}")
    return jsonify(error=f"Something went wrong: {ex}"), 500


@setup_app.get("/pix.svg")
def setup_pix():
    return Response(PIX_SVG, mimetype="image/svg+xml")


@setup_app.get("/icon.svg")
def setup_icon():
    return Response(ICON_SVG, mimetype="image/svg+xml")


@setup_app.get("/")
def setup_page():
    return Response(SETUP_PAGE, mimetype="text/html")


def _lan_ip():
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; this just picks the LAN interface
            return s.getsockname()[0]
    except OSError:
        return ""


def _plex_libraries():
    """Plex Media Server on this PC: its libraries and their folders."""
    tok = _plex_token()
    req = urllib.request.Request("http://127.0.0.1:32400/library/sections",
                                 headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            secs = json.loads(r.read().decode("utf-8", "replace")).get("MediaContainer", {}).get("Directory", [])
    except Exception:
        return None
    out = []
    for s_ in secs:
        paths = [loc.get("path") for loc in s_.get("Location") or [] if loc.get("path")]
        if paths and s_.get("type") in ("movie", "show", "artist"):
            out.append({"name": s_.get("title") or "Library", "type": s_.get("type"), "paths": paths,
                        "section": str(s_.get("key") or ""), "ok": [os.path.isdir(real_path(p)) for p in paths]})
    return out


@setup_app.get("/api/setup/detect")
def setup_detect():
    key, port = _prowlarr_local()
    plex = _plex_libraries()
    return jsonify(windows=IS_WINDOWS, lan_ip=_lan_ip(), plex=plex,
                   prowlarr={"found": bool(key), "url": f"http://127.0.0.1:{port}" if key else ""})


@setup_app.post("/api/setup/seedbox")
def setup_seedbox():
    r = _setup_connect(request.get_json(force=True) or {})
    try:
        folders = _seedbox_folders(r)
    finally:
        r.close()
    sd = CFG["seedbox"]
    low = {f.lower(): f for f in folders}
    downloads = next((low[k] for k in ("/files", "/downloads", "/data", "/torrents") if k in low), "/")
    watch = next((f for f in folders if posixpath.basename(f).lower() in ("watch", "torrents_blackhole", "blackhole", "autoadd")), "")
    return jsonify(ok=True, protocol=sd["protocol"], port=sd["port"], host=sd["host"], folders=folders,
                   downloads_dir=downloads, watch_dir=watch)


def _guess_home(default_dir, folders):
    """The torrent app saves to e.g. /home/bob/files/Movies; over FTP that's /files/Movies, so home is /home/bob."""
    d = (default_dir or "").rstrip("/")
    for f in sorted(folders, key=len, reverse=True):
        if f != "/" and d.endswith(f.rstrip("/")):
            return d[: len(d) - len(f.rstrip("/"))] or "/"
    return ""


def _client_default_dir():
    t = client_type()
    try:
        if t == "qbittorrent":
            return _qbit("/api/v2/app/defaultSavePath").decode().strip()
        if t == "deluge":
            return (_deluge("core.get_config_value", "download_location") or "").strip()
        if t == "transmission":
            return (_transmission("session-get", {}).get("download-dir") or "").strip()
    except Exception:
        pass
    return ""


def _pick_scheme(host_path):
    """'myseedbox.example/rutorrent' -> https:// if that answers, else http://."""
    for scheme in ("https://", "http://"):
        try:
            urllib.request.urlopen(urllib.request.Request(scheme + host_path, method="HEAD"), timeout=6).close()
            return scheme + host_path
        except urllib.error.HTTPError:
            return scheme + host_path  # it answered (maybe asking for a login): right scheme
        except Exception:
            continue
    return "https://" + host_path


def _detect_client_type(url):
    """Work out which torrent app lives at this address."""
    u = url.lower()
    if "rutorrent" in u:
        return "rutorrent"
    for t, path in (("qbittorrent", "/api/v2/app/webapiVersion"), ("transmission", "/transmission/rpc"),
                    ("deluge", "/json"), ("rutorrent", "/plugins/httprpc/action.php")):
        try:
            req = urllib.request.Request(url.rstrip("/") + path, method="POST" if t in ("deluge", "rutorrent") else "GET",
                                         data=b"{}" if t == "deluge" else (b"mode=list" if t == "rutorrent" else None))
            with urllib.request.urlopen(req, timeout=6) as r:
                body = r.read(400)
            if t == "deluge" and b'"id"' not in body:
                continue
            return t
        except urllib.error.HTTPError as ex:
            if t == "transmission" and ex.code == 409:
                return t
            if t == "qbittorrent" and ex.code == 403:
                return t
            if t == "rutorrent" and ex.code == 401:
                return t
        except Exception:
            continue
    return ""


@setup_app.post("/api/setup/client")
def setup_client():
    global RUTORRENT_PASSWORD
    b = request.get_json(force=True) or {}
    t = (b.get("client_type") or "").lower()
    url = (b.get("rt_url") or "").strip().rstrip("/")
    if t == "none" or not url:
        return jsonify(ok=True, msg="Skipped", type="none")
    if not url.startswith(("http://", "https://")):
        url = _pick_scheme(url)
    r = _setup_connect(b)
    try:
        folders = _seedbox_folders(r)
    finally:
        r.close()
    if t in ("", "auto"):
        t = _detect_client_type(url)
        if not t:
            abort(400, json.dumps({"kind": "detect", "msg": "Couldn't tell which torrent app that is. Pick it from the list."}))
    if t not in CLIENT_NAMES:
        abort(400, "Unknown torrent app")
    CFG["rutorrent"] = {"type": t, "url": url, "username": (b.get("rt_user") or "").strip()}
    RUTORRENT_PASSWORD = b.get("rt_password") or None
    _CLIENT_SESSION.update(key=None)
    _TORRENT_CACHE.update(at=0, data=None)
    torrents, err = rutorrent_list()
    if err:
        abort(400, json.dumps({"kind": "client", "msg": err + (". If it uses a different login than the seedbox, tick that box."
                                                                   if "login" in err or "401" in err or "403" in err else "")}))
    home = ""
    for d in [_client_default_dir()] + [posixpath.dirname(x.get("path") or "") for x in torrents[:50]]:
        home = _guess_home(d, folders)
        if home:
            break
    return jsonify(ok=True, type=t, name=CLIENT_NAMES[t], url=url, count=len(torrents), home=home,
                   msg=f"Connected to {CLIENT_NAMES[t]} ✓ {len(torrents)} torrent{'s' if len(torrents) != 1 else ''} on your seedbox")


@setup_app.get("/api/setup/browse")
def setup_browse():
    """Folders on this PC, for picking Plex library folders."""
    path = request.args.get("path") or ""
    if not path:
        if IS_WINDOWS:
            roots = [f"{c}:\\" for c in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.isdir(f"{c}:\\")]
        else:
            roots = ["/"]
        return jsonify(path="", parent=None, folders=roots)
    if not os.path.isdir(path):
        abort(400, f"Folder not found: {path}")
    try:
        names = sorted((e.name for e in os.scandir(path) if e.is_dir() and not e.name.startswith(("$", "."))),
                       key=str.lower)
    except OSError as ex:
        abort(400, f"Can't open {path}: {ex}")
    parent = os.path.dirname(path.rstrip("\\/")) if path.rstrip("\\/") not in ("", "/") and not (
        IS_WINDOWS and len(path.rstrip("\\")) == 2) else ""
    if parent and IS_WINDOWS and len(parent) == 2:
        parent += "\\"
    return jsonify(path=path, parent=parent, folders=[os.path.join(path, n) for n in names])


@setup_app.get("/api/setup/prowlarr")
def setup_prowlarr_status():
    key, port = _prowlarr_local()
    return jsonify(dict(PROWLARR_SETUP, found=bool(key), windows=IS_WINDOWS, url=f"http://127.0.0.1:{port}" if key else ""))


@setup_app.post("/api/setup/prowlarr")
def setup_prowlarr_install():
    if not PROWLARR_SETUP["running"]:
        PROWLARR_SETUP.update(running=True, step="Starting...", error="", done=False)
        threading.Thread(target=_prowlarr_install, daemon=True).start()
    return jsonify(ok=True)


@setup_app.post("/api/setup/prowlarr/test")
def setup_prowlarr_test():
    b = request.get_json(force=True) or {}
    url = (b.get("prowlarr_url") or "").strip().rstrip("/")
    key = (b.get("prowlarr_key") or "").strip()
    if not url.startswith(("http://", "https://")):
        abort(400, "The address should look like http://192.168.1.20:9696")
    try:
        raw, _ = prowlarr_get(f"{url}/api/v1/indexer", key, timeout=8)
        n = len([i for i in json.loads(raw) if i.get("enable")])
    except urllib.error.HTTPError as ex:
        abort(400, "Prowlarr didn't accept that API key." if ex.code == 401 else f"Prowlarr said {ex.code} {ex.reason}")
    except Exception as ex:
        abort(400, f"Couldn't reach Prowlarr at {url} ({ex}). Is it running, and is that the right address?")
    return jsonify(ok=True, msg=f"Connected to Prowlarr ✓ {n} tracker{'s' if n != 1 else ''} set up")


@setup_app.post("/api/setup/save")
def setup_save():
    b = request.get_json(force=True) or {}
    if os.path.exists(CONFIG_PATH):
        abort(409, "Setup was already finished (config.json exists); not overwriting it.")
    r = _setup_connect(b)
    r.close()
    cfg = CFG
    libs = {}
    for lib in b.get("libraries") or []:
        name = (lib.get("name") or "").strip()
        paths = [p.strip() for p in lib.get("paths") or [] if p.strip()]
        if not name or not paths or lib.get("off"):
            continue
        for p in paths:
            if not os.path.isdir(real_path(p)):
                abort(400, f"{name}: this PC can't open {p} right now. Plug in or open that drive, or remove the folder.")
        libs[name] = {"paths": paths, "plex_section_id": str(lib.get("section") or ""),
                      "seedbox_dir": (lib.get("seedbox_dir") or "").strip()}
    if not libs:
        abort(400, "Add at least one Plex library with a folder.")
    cfg["libraries"] = libs
    t = (b.get("client_type") or "none").lower()
    url = (b.get("rt_url") or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    if t not in CLIENT_NAMES or not url:
        cfg["rutorrent"] = {}
    else:
        cfg["rutorrent"] = {"type": t, "url": url, "separate_login": bool(b.get("rt_password")),
                            "username": (b.get("rt_user") or "").strip()}
    mode = b.get("prowlarr_mode") or "skip"
    if mode == "local":
        key, port = _prowlarr_local()
        cfg["prowlarr"] = {"url": f"http://127.0.0.1:{port}", "api_key": key} if key else {}
    elif mode == "remote":
        purl = (b.get("prowlarr_url") or "").strip().rstrip("/")
        cfg["prowlarr"] = {"url": purl, "api_key": (b.get("prowlarr_key") or "").strip()} if purl else {}
    else:
        cfg["prowlarr"] = {}
    cfg["plex"] = {"url": "http://127.0.0.1:32400", "token": ""}
    cfg.update(listen_host="0.0.0.0", listen_port=8765, access_pin="",
               update_source=DEFAULT_UPDATE_SOURCE if b.get("auto_update", True) else "")
    try:
        import keyring
        sd = cfg["seedbox"]
        keyring.set_password(KEYRING_SERVICE, f"{sd['username']}@{sd['host']}", PASSWORD)
        if cfg["rutorrent"].get("separate_login"):
            keyring.set_password(KEYRING_SERVICE, f"{cfg['rutorrent']['username'] or sd['username']}@{url}",
                                 b["rt_password"])
    except Exception as ex:
        abort(500, f"Couldn't save the password in Windows Credential Manager: {ex}")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    print("Setup saved. Starting Seedbox Picker...")
    threading.Timer(1.0, lambda: os._exit(RESTART_CODE)).start()
    return jsonify(ok=True, lan_ip=_lan_ip(), port=8765)


def run_setup():
    if is_hidden():
        print("No config.json yet: run start.bat to set things up.")
        return
    port = 8765
    if port_in_use(port):
        sys.exit(f"Something else is using port {port}. Run stop.bat, then start.bat again.")
    url = f"http://localhost:{port}/"
    print("\n=== First-time setup ===")
    print(f"Your browser should open the setup page. If not, open {url}")
    print("Keep this window open until setup says it's done.\n")
    try:
        import webbrowser
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    except Exception:
        pass
    from waitress import serve
    serve(setup_app, host="127.0.0.1", port=port, threads=4)


SETUP_PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Set up Seedbox Picker with Pix</title><link rel="icon" href="/icon.svg" type="image/svg+xml">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0b0e14;--panel:#131826;--panel2:#171d2c;--line:#232b3d;--txt:#e8ecf4;--mut:#8b95a9;--seed:#7c5cff;--seed2:#4cc9f0;--plex:#e5a00d;--plex2:#ffcd57;--ok:#3ddc97;--warn:#ff9f43}
*{box-sizing:border-box}html,body{margin:0}
body{font-family:"Segoe UI",system-ui,sans-serif;color:var(--txt);min-height:100vh;background:var(--bg);overflow-x:hidden}
.sky{position:fixed;inset:0;z-index:-1;background:radial-gradient(1100px 600px at 0% 0%,#22184d 0%,transparent 60%),radial-gradient(900px 600px at 100% 10%,#3a2a08 0%,transparent 55%),radial-gradient(800px 500px at 50% 110%,#0b3140 0%,transparent 60%),var(--bg)}
.sky i{position:absolute;width:3px;height:3px;border-radius:50%;background:#fff;opacity:.5;animation:tw 3s ease-in-out infinite}
@keyframes tw{50%{opacity:.05}}
.shell{display:grid;grid-template-columns:260px 1fr;min-height:100vh;max-width:1180px;margin:0 auto}
.rail{padding:28px 18px;position:sticky;top:0;height:100vh}
.brand{display:flex;gap:10px;align-items:center;font-weight:800;font-size:17px;margin-bottom:26px}
.brand img{width:34px;height:34px}
.brand b{background:linear-gradient(90deg,var(--seed2),var(--seed),var(--plex2));-webkit-background-clip:text;background-clip:text;color:transparent}
.steps{list-style:none;margin:0;padding:0;position:relative}
.steps:before{content:"";position:absolute;left:17px;top:18px;bottom:18px;width:2px;background:#232b3d}
.steps li{display:flex;gap:12px;align-items:center;padding:9px 0;color:var(--mut);position:relative;cursor:default;font-size:14.5px}
.steps li .d{width:36px;height:36px;border-radius:50%;display:grid;place-items:center;background:#1a2030;border:2px solid #2c3550;font-size:16px;z-index:1;transition:.3s}
.steps li.on{color:var(--txt);font-weight:700}.steps li.on .d{border-color:var(--seed);box-shadow:0 0 0 5px rgba(124,92,255,.18),0 0 24px rgba(124,92,255,.5);background:#221a48}
.steps li.done{color:#cfd6e4;cursor:pointer}.steps li.done .d{background:var(--ok);border-color:var(--ok);color:#0b0e14}
.steps li .s{font-size:12px;font-weight:400;color:var(--mut);display:block}
.prog{margin-top:24px;height:6px;border-radius:9px;background:#1a2030;overflow:hidden}.prog div{height:100%;width:0;background:linear-gradient(90deg,var(--seed2),var(--seed),var(--plex2));transition:width .6s}
.safe{margin-top:22px;font-size:12px;color:var(--mut);line-height:1.5;background:rgba(61,220,151,.06);border:1px solid rgba(61,220,151,.2);border-radius:12px;padding:10px 12px}
main{padding:30px 34px 80px}
.pane{display:none;animation:in .45s ease}.pane.on{display:block}
@keyframes in{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
.hero{display:grid;grid-template-columns:220px 1fr;gap:26px;align-items:center;margin-bottom:12px}
.pix{width:100%;filter:drop-shadow(0 18px 30px rgba(124,92,255,.35))}
.pixs{display:flex;gap:14px;align-items:flex-start;margin-bottom:16px}.pixs img{width:84px;flex:0 0 auto;filter:drop-shadow(0 8px 16px rgba(124,92,255,.35));transition:transform .3s}
.pixs.happy img{animation:hop .6s ease 2}@keyframes hop{50%{transform:translateY(-12px) rotate(-4deg)}}
.bubble{background:var(--panel2);border:1px solid #2c3550;border-radius:18px;padding:14px 16px;position:relative;line-height:1.5;font-size:15px;flex:1}
.bubble:before{content:"";position:absolute;left:-9px;top:22px;width:16px;height:16px;background:var(--panel2);border-left:1px solid #2c3550;border-bottom:1px solid #2c3550;transform:rotate(45deg)}
.bubble b.g{color:var(--plex2)}.bubble b.b{color:var(--seed2)}
h1{font-size:34px;margin:0 0 8px;line-height:1.15}h1 span{background:linear-gradient(90deg,var(--seed2),var(--seed),var(--plex2));-webkit-background-clip:text;background-clip:text;color:transparent}
h2{font-size:24px;margin:0 0 6px}.lead{color:var(--mut);font-size:15px;line-height:1.55;margin:0 0 16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:18px 20px;margin:14px 0}
.need{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:18px 0}
.need div{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:14px;font-size:13.5px;color:var(--mut);line-height:1.45}.need div b{display:block;color:var(--txt);font-size:14.5px;margin:6px 0 2px}.need .e{font-size:24px}
label{display:block;font-size:13px;color:var(--mut);margin:12px 0 5px;font-weight:600}
input,select,textarea{width:100%;padding:11px 13px;border-radius:12px;border:1px solid #2a3348;background:#0e121b;color:var(--txt);font-size:14.5px;font-family:inherit;transition:.2s}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--seed);box-shadow:0 0 0 4px rgba(124,92,255,.18)}
textarea{min-height:84px;resize:vertical;font-size:13px}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:12px}.g3{display:grid;grid-template-columns:2fr 1fr 1fr;gap:12px}
.chk{display:flex;gap:9px;align-items:center;font-size:14px;margin-top:12px;cursor:pointer}.chk input{width:18px;height:18px;accent-color:var(--seed)}
button{border:0;border-radius:13px;padding:12px 20px;font-weight:700;cursor:pointer;font-size:15px;font-family:inherit;transition:transform .12s,filter .2s}
button:hover{filter:brightness(1.08)}button:active{transform:scale(.97)}button:disabled{opacity:.55;cursor:wait}
.go{background:linear-gradient(90deg,var(--seed),var(--seed2));color:#0b0e14;box-shadow:0 8px 24px rgba(124,92,255,.3)}
.gold{background:linear-gradient(90deg,var(--plex),var(--plex2));color:#1a1203;box-shadow:0 8px 24px rgba(229,160,13,.3)}
.ghost{background:#1e2536;color:var(--txt);font-weight:600}
.link{background:none;color:var(--seed2);padding:6px 0;font-weight:600;font-size:13.5px}
.acts{display:flex;gap:10px;align-items:center;margin-top:20px;flex-wrap:wrap}.acts .sp{flex:1}
.res{margin-top:14px;border-radius:14px;padding:12px 14px;font-size:14.5px;line-height:1.5;display:none}
.res.show{display:block;animation:in .3s}
.res.ok{background:rgba(61,220,151,.09);border:1px solid rgba(61,220,151,.35)}.res.ok b{color:var(--ok)}
.res.bad{background:rgba(255,159,67,.08);border:1px solid rgba(255,159,67,.35)}.res.bad b{color:var(--warn)}
.res.wait{background:rgba(76,201,240,.06);border:1px solid rgba(76,201,240,.25)}
.spin{display:inline-block;width:15px;height:15px;border:2.5px solid var(--seed2);border-right-color:transparent;border-radius:50%;animation:sp .8s linear infinite;vertical-align:-3px;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
.tips{margin-top:12px;font-size:13.5px;color:var(--mut)}.tips summary{cursor:pointer;color:var(--seed2);font-weight:600}.tips div{margin-top:8px;line-height:1.6;background:var(--panel2);border-radius:12px;padding:10px 14px}
.tips code{background:#0e121b;padding:1px 6px;border-radius:6px;color:var(--plex2)}
.opts{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:10px 0}
.opt{background:var(--panel2);border:2px solid #252d40;border-radius:16px;padding:13px;cursor:pointer;transition:.2s;text-align:left;color:var(--txt);font-weight:600;font-size:14px}
.opt small{display:block;color:var(--mut);font-weight:400;font-size:12px;margin-top:3px;line-height:1.35}
.opt .e{font-size:22px;display:block;margin-bottom:4px}
.opt:hover{border-color:#3b4562}.opt.on{border-color:var(--seed);background:#1d1a3a;box-shadow:0 0 22px rgba(124,92,255,.25)}
.lib{background:var(--panel2);border:1px solid #252d40;border-radius:14px;padding:12px 14px;margin:10px 0;transition:.2s}
.lib.off{opacity:.45}
.lib .top{display:flex;gap:10px;align-items:center}.lib .top input[type=text]{flex:1;padding:8px 11px}
.lib .em{font-size:22px}
.path{display:flex;gap:8px;margin-top:7px;align-items:center;font-family:Consolas,monospace;font-size:13px}
.path span{flex:1;background:#0e121b;border-radius:9px;padding:7px 10px;word-break:break-all}.path .st{flex:0 0 auto;background:none;padding:0;font-family:inherit}
.x{background:none;color:var(--mut);padding:4px 8px;font-size:14px}.x:hover{color:var(--warn)}
.found{display:inline-block;font-size:11px;font-weight:800;letter-spacing:.6px;padding:3px 8px;border-radius:99px;background:rgba(61,220,151,.15);color:var(--ok);margin-left:8px;vertical-align:3px}
.sum{display:grid;gap:8px}.sum div{display:flex;gap:12px;align-items:center;background:var(--panel2);border-radius:12px;padding:11px 14px;font-size:14.5px}.sum .e{font-size:20px}.sum .v{color:var(--mut);margin-left:auto;text-align:right;font-size:13px}
.addr{font-family:Consolas,monospace;font-size:17px;color:var(--plex2);background:#0e121b;padding:10px 14px;border-radius:12px;display:inline-block;margin:4px 0;user-select:all}
.modal{position:fixed;inset:0;background:rgba(5,7,12,.8);display:none;align-items:center;justify-content:center;z-index:9}
.modal.show{display:flex}.mcard{background:var(--panel);border:1px solid var(--line);border-radius:18px;width:min(640px,94vw);padding:20px}
.fl{max-height:50vh;overflow:auto;border:1px solid var(--line);border-radius:12px;margin:10px 0}
.fl div{padding:9px 13px;border-bottom:1px solid #1b2232;cursor:pointer;font-size:14px}.fl div:hover{background:#1a2030}
.cur{font-family:Consolas,monospace;font-size:13px;color:var(--plex2);word-break:break-all}
.confetti{position:fixed;inset:0;pointer-events:none;z-index:20}
.confetti i{position:absolute;top:-12px;width:9px;height:14px;border-radius:2px;animation:fall 2.6s ease-in forwards}
@keyframes fall{to{transform:translateY(110vh) rotate(720deg);opacity:.4}}
@media (max-width:860px){.shell{grid-template-columns:1fr}.rail{position:static;height:auto;padding-bottom:0}.steps{display:flex;gap:6px;overflow:auto}.steps:before,.steps li .t,.safe{display:none}.hero{grid-template-columns:1fr}.hero .pix{max-width:200px;margin:0 auto}.need,.opts{grid-template-columns:1fr}.g2,.g3{grid-template-columns:1fr}main{padding:20px 16px 60px}}
</style></head><body>
<div class="sky" id="sky"></div>
<div class="shell">
<aside class="rail">
 <div class="brand"><img src="/pix.svg" alt=""><b>Seedbox Picker</b></div>
 <ol class="steps" id="steps"></ol>
 <div class="prog"><div id="prog"></div></div>
 <div class="safe">🔒 Passwords stay on this PC, in Windows Credential Manager. They're never written to a file or sent anywhere except your own seedbox.</div>
</aside>
<main>

<section class="pane on" id="p0">
 <div class="hero"><img class="pix" src="/pix.svg" alt="Pix the Plex Wizard">
  <div><h1>Hi! I'm <span>Pix</span>,<br>your Plex wizard.</h1>
  <p class="lead">I'll connect your seedbox to your Plex library, so you can pick a download and I'll copy it into Plex for you. It takes about three minutes, and I'll test everything as we go.</p>
  <button class="go" onclick="go(1)">Let's go ✨</button></div></div>
 <div class="need">
  <div><span class="e">☁</span><b>Your seedbox login</b>The server address, username and password. They're in your seedbox provider's welcome email.</div>
  <div><span class="e">🧲</span><b>Your torrent app (optional)</b>The web address you open to see your torrents (ruTorrent, qBittorrent, Deluge or Transmission).</div>
  <div><span class="e">🎬</span><b>Your Plex folders</b>Where your movies and shows live. If Plex runs on this PC, I'll find them for you.</div>
 </div>
</section>

<section class="pane" id="p1">
 <div class="pixs" id="pix1"><img src="/pix.svg" alt=""><div class="bubble">First, your <b class="b">seedbox</b>. Paste the login part of your provider's welcome email below and I'll fill in the boxes, or type them yourself.</div></div>
 <div class="card">
  <label>Paste from your welcome email (optional)</label>
  <textarea id="paste" placeholder="e.g.&#10;Hostname: yourname.seedbox.example&#10;Username: yourname&#10;Password: ••••••&#10;FTP port: 21" oninput="parsePaste()"></textarea>
  <div class="g3"><div><label>Server address</label><input id="host" placeholder="yourname.seedbox.example" autocomplete="off"></div>
  <div><label>Connection</label><select id="protocol"><option value="auto">Figure it out ✨</option><option value="ftps">FTPS</option><option value="sftp">SFTP</option><option value="ftp">FTP</option></select></div>
  <div><label>Port <span style="font-weight:400">(optional)</span></label><input id="port" placeholder="auto"></div></div>
  <div class="g2"><div><label>Username</label><input id="username" autocomplete="off"></div>
  <div><label>Password</label><input id="password" type="password" autocomplete="new-password"></div></div>
  <label class="chk" id="certrow" style="display:none"><input type="checkbox" id="untrusted"><span>Trust my seedbox's own security certificate (seedboxes often use one; FileZilla asks about it too)</span></label>
  <details class="tips"><summary>Where do I find these?</summary><div>
   • Look in the welcome email from your seedbox provider, or their control panel, for a section called <b>FTP</b>, <b>SFTP</b> or <b>file access</b>.<br>
   • Already use FileZilla? Open <b>File → Site Manager</b> and copy the Host, Port, User and Password from there.<br>
   • Not sure about the connection type? Leave it on <b>Figure it out</b> and I'll try FTPS, SFTP and FTP for you.</div></details>
  <div class="res" id="r1"></div>
 </div>
 <div class="acts"><button class="ghost" onclick="go(0)">Back</button><span class="sp"></span><button class="go" id="b1" onclick="testSeedbox()">Connect to my seedbox</button></div>
</section>

<section class="pane" id="p2">
 <div class="pixs" id="pix2"><img src="/pix.svg" alt=""><div class="bubble">Which <b class="b">torrent app</b> runs on your seedbox? With it, I can show download progress, send torrents straight from search, and copy them to Plex when they finish. You can skip this.</div></div>
 <div class="opts" id="clients"></div>
 <div class="card" id="clientform">
  <label>Its web address (what you open in your browser to see your torrents)</label><input id="rt_url" placeholder="https://yourname.seedbox.example/rutorrent">
  <label class="chk"><input type="checkbox" id="rt_sep" onchange="$('rtsep').style.display=this.checked?'grid':'none'"><span>It uses a different login than the seedbox</span></label>
  <div class="g2" id="rtsep" style="display:none"><div><label>Username</label><input id="rt_user" autocomplete="off"></div><div><label>Password</label><input id="rt_password" type="password" autocomplete="new-password"></div></div>
  <details class="tips"><summary>Advanced: where things go on the seedbox</summary><div>
   <label style="margin-top:0">Folder for new downloads (as seen over FTP)</label><input id="seedbox_base" list="sfolders" placeholder="/files"><datalist id="sfolders"></datalist>
   <label>Seedbox home folder (the full server path of your FTP root)</label><input id="home" placeholder="detected automatically when possible, e.g. /home/yourname">
   <label>Watch folder (if your seedbox picks up .torrent files dropped in a folder)</label><input id="watch_dir" list="sfolders" placeholder="optional"></div></details>
  <div class="res" id="r2"></div>
 </div>
 <div class="acts"><button class="ghost" onclick="go(1)">Back</button><span class="sp"></span><button class="link" onclick="skipClient()">Skip this</button><button class="go" id="b2" onclick="testClient()">Connect</button></div>
</section>

<section class="pane" id="p3">
 <div class="pixs" id="pix3"><img src="/pix.svg" alt=""><div class="bubble" id="plexsay">Now, your <b class="g">Plex libraries</b>. I'm looking for Plex on this PC...</div></div>
 <div id="libs"></div>
 <div class="acts" style="margin-top:6px"><button class="ghost" onclick="addLib('')">+ Add a library</button><button class="ghost" onclick="addLib('Movies')">+ Movies</button><button class="ghost" onclick="addLib('TV Shows')">+ TV Shows</button><button class="ghost" onclick="addLib('Anime')">+ Anime</button></div>
 <div class="res" id="r3"></div>
 <div class="acts"><button class="ghost" onclick="go(2)">Back</button><span class="sp"></span><button class="go" onclick="checkLibs()">Looks right</button></div>
</section>

<section class="pane" id="p4">
 <div class="pixs" id="pix4"><img src="/pix.svg" alt=""><div class="bubble">Last bit of magic: <b class="b">tracker search</b>. With <b>Prowlarr</b> (free), you can search all your trackers and see what's trending right inside Seedbox Picker. Any tracker Prowlarr supports works.</div></div>
 <div class="opts" id="pxopts"></div>
 <div class="card" id="pxlocal" style="display:none"><div id="pxlocalmsg"></div><div class="res" id="r4a"></div>
  <details class="tips"><summary>Running Prowlarr on this PC</summary><div>Prowlarr only talks to the indexer websites you add to it, over HTTPS, to search them. Downloads still happen on your seedbox, not on this PC. Prefer to keep it on a different computer? Pick “On another PC” and enter its address and API key instead.</div></details></div>
 <div class="card" id="pxremote" style="display:none">
  <div class="g2"><div><label>Prowlarr address</label><input id="prowlarr_url" placeholder="http://192.168.1.20:9696"></div><div><label>Prowlarr API key</label><input id="prowlarr_key" type="password" autocomplete="off"></div></div>
  <div class="tips" style="margin-top:8px">The API key is in Prowlarr → Settings → General. In Prowlarr, also set Settings → General → Bind address to <code>*</code> so this PC can reach it.</div>
  <div class="acts" style="margin-top:10px"><button class="ghost" onclick="testRemotePx()">Test</button></div><div class="res" id="r4b"></div></div>
 <div class="acts"><button class="ghost" onclick="go(3)">Back</button><span class="sp"></span><button class="go" onclick="go(5)">Continue</button></div>
</section>

<section class="pane" id="p5">
 <div class="pixs" id="pix5"><img src="/pix.svg" alt=""><div class="bubble">Here's everything I set up. Click <b class="g">Finish</b> and I'll start Seedbox Picker. It will also start by itself whenever this PC turns on.</div></div>
 <div class="sum" id="sum"></div>
 <label class="chk"><input type="checkbox" id="auto_update" checked><span>Keep me up to date: get new versions from the Seedbox Picker project on GitHub (you click Update to install)</span></label>
 <div class="res" id="r5"></div>
 <div class="acts"><button class="ghost" onclick="go(4)">Back</button><span class="sp"></span><button class="gold" id="b5" onclick="finish()">✨ Finish</button></div>
</section>

<section class="pane" id="p6">
 <div class="hero"><img class="pix" src="/pix.svg" alt="">
  <div><h1>All set! <span>Enjoy.</span></h1>
  <p class="lead" id="donemsg"><span class="spin"></span>Starting Seedbox Picker... (about 20 seconds)</p>
  <div class="card"><b>Open it from anywhere at home</b>
   <div style="margin-top:8px;color:var(--mut);font-size:14px">On this PC:</div><div class="addr">http://localhost:8765</div>
   <div style="margin-top:8px;color:var(--mut);font-size:14px">From your phone or another computer on the same Wi-Fi:</div><div class="addr" id="lanaddr">http://this-pc:8765</div>
   <div style="margin-top:8px;color:var(--mut);font-size:13px">Tip: on your phone, open that address and choose "Add to Home Screen" to get the app icon.</div></div>
  <button class="go" id="openapp" style="display:none" onclick="location.href='/'">Open Seedbox Picker ➜</button></div></div>
</section>

</main></div>

<div class="modal" id="pick"><div class="mcard"><b>Choose a folder on this PC</b><div class="cur" id="cur"></div><div class="fl" id="fl"></div>
<div style="display:flex;gap:8px;justify-content:flex-end"><button class="ghost" onclick="$('pick').classList.remove('show')">Cancel</button><button class="gold" id="usebtn" onclick="useFolder()">Use this folder</button></div></div></div>

<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const STEPS=[["👋","Welcome",""],["☁","Seedbox","Your files in the cloud"],["🧲","Torrent app","Progress and one-click Get"],["🎬","Plex","Where your files go"],["🔭","Search","Your trackers, via Prowlarr"],["🚀","Finish",""]];
let cur=0,maxDone=-1,seed=null,client={type:"none"},libs=[],det=null,pxMode="skip",pxState=null,pickFor=null,curPath="";
for(let i=0;i<60;i++){const s=document.createElement("i");s.style.left=Math.random()*100+"%";s.style.top=Math.random()*100+"%";s.style.animationDelay=(Math.random()*3)+"s";$("sky").appendChild(s)}
function renderSteps(){$("steps").innerHTML=STEPS.map(([e,t,s],i)=>`<li class="${i==cur?"on":""} ${i<=maxDone&&i!=cur?"done":""}" onclick="${i<=maxDone+1&&i<cur?`go(${i})`:""}"><span class="d">${i<=maxDone&&i!=cur?"✓":e}</span><span class="t">${t}${s?`<span class="s">${s}</span>`:""}</span></li>`).join("");
 $("prog").style.width=Math.round(100*Math.max(0,maxDone+1)/(STEPS.length-1))+"%"}
function go(n){if(n>cur)maxDone=Math.max(maxDone,cur);cur=n;document.querySelectorAll(".pane").forEach((p,i)=>p.classList.toggle("on",i==n));renderSteps();scrollTo({top:0,behavior:"smooth"});
 if(n==2)renderClients();if(n==3)loadPlex();if(n==4)renderPx();if(n==5)renderSum();
 const f=document.querySelector(`#p${n} input:not([type=checkbox]),#p${n} textarea`);if(f&&n==1)setTimeout(()=>$("host").value?$("password").focus():f.focus(),350)}
function res(id,kind,html){const r=$(id);r.className="res show "+kind;r.innerHTML=html}
function happy(n){const p=$("pix"+n);if(!p)return;p.classList.remove("happy");void p.offsetWidth;p.classList.add("happy")}
function say(n,html){const b=document.querySelector(`#pix${n} .bubble`);if(b)b.innerHTML=html}
function form(){const o={};for(const k of["host","protocol","port","username","password","rt_url","rt_user","rt_password","seedbox_base","home","watch_dir","prowlarr_url","prowlarr_key"])o[k]=$(k).value.trim();
 o.password=$("password").value;o.untrusted=$("untrusted").checked;if(!$("rt_sep").checked){o.rt_user="";o.rt_password=""}
 if(seed){o.protocol=seed.protocol;o.port=seed.port;o.downloads_dir=seed.downloads_dir}
 o.client_type=client.type;o.libraries=libs;o.prowlarr_mode=pxMode;o.auto_update=$("auto_update").checked;return o}
async function post(url,extra){const r=await fetch(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(Object.assign(form(),extra||{}))});
 let d;try{d=await r.json()}catch(e){throw {msg:"Unexpected answer from the setup page. Try again."}}
 if(!r.ok){let m=d.error||"Something went wrong";try{const j=JSON.parse(m);throw j}catch(e){if(e&&e.msg)throw e;throw {msg:m}}}return d}
function parsePaste(){const t=$("paste").value;const g=(re)=>{const m=t.match(re);return m?m[1].trim():""};
 const host=g(/(?:host(?:name)?|server|address|ftp server|sftp server)\s*[:=]\s*(?:s?ftps?:\/\/)?([^\s\/:,;]+)/i)||g(/s?ftps?:\/\/(?:[^@\s]+@)?([^\s\/:]+)/i);
 const user=g(/(?:user(?:name)?|login)\s*[:=]\s*(\S+)/i)||g(/s?ftps?:\/\/([^@:\s\/]+)@/i);
 const pw=g(/(?:password|pass|pw)\s*[:=]\s*(\S+)/i);const port=g(/port\s*[:=]?\s*(\d{2,5})/i)||g(/s?ftps?:\/\/[^\s\/]*:(\d{2,5})/i);
 const pr=/\bsftp\b/i.test(t)&&!/\bftps\b/i.test(t)?"sftp":/\bftps\b|ftp over tls|explicit/i.test(t)?"ftps":"";
 if(host)$("host").value=host;if(user)$("username").value=user;if(pw)$("password").value=pw;if(port)$("port").value=port;if(pr)$("protocol").value=pr}
async function testSeedbox(){const b=$("b1");b.disabled=true;res("r1","wait",'<span class="spin"></span>Knocking on your seedbox\'s door...'+($("protocol").value=="auto"?" (trying FTPS, SFTP and FTP)":""));seed=null;
 try{const d=await post("/api/setup/seedbox");seed=d;
  $("sfolders").innerHTML=d.folders.map(f=>`<option value="${esc(f)}">`).join("");if(!$("seedbox_base").value)$("seedbox_base").value=d.downloads_dir;if(!$("watch_dir").value)$("watch_dir").value=d.watch_dir||"";
  res("r1","ok",`<b>Connected over ${d.protocol.toUpperCase()} (port ${d.port}) ✓</b><br>I can see ${d.folders.length} folders. Downloads look like they're in <code>${esc(d.downloads_dir)}</code>.`+(d.protocol=="ftp"?`<br><span style="color:var(--warn)">Heads up: plain FTP isn't encrypted. If your provider offers FTPS or SFTP, pick it above for better security.</span>`:""));
  say(1,`Your seedbox and I are friends now! ✨ Next up: your torrent app.`);happy(1);setTimeout(()=>go(2),1400)}
 catch(e){if(e.kind=="cert")$("certrow").style.display="flex";res("r1","bad",`<b>${e.kind=="login"?"Login not accepted":e.kind=="cert"?"Almost there":"Couldn't connect"}</b><br>${esc(e.msg)}`)}
 finally{b.disabled=false}}
const CLIENTS=[["rutorrent","🌀","ruTorrent","Common on seedbox providers"],["qbittorrent","🔵","qBittorrent","Web UI"],["deluge","🌊","Deluge","Web UI"],["transmission","🔴","Transmission","Web interface"],["auto","✨","Not sure","Paste the address and I'll work it out"],["none","🚫","None / skip","Just copy files from the seedbox"]];
function renderClients(){if(client.type=="none"&&!client.picked)client.type="auto";$("clients").innerHTML=CLIENTS.map(([k,e,n,s])=>`<button class="opt ${client.type==k?"on":""}" onclick="pickClient('${k}')"><span class="e">${e}</span>${n}<small>${s}</small></button>`).join("");
 $("clientform").style.display=client.type=="none"?"none":"block";$("b2").textContent=client.type=="none"?"Continue":"Connect"}
function pickClient(k){client={type:k,picked:true};renderClients();if(k!="none")$("rt_url").focus()}
function skipClient(){client={type:"none",picked:true};$("rt_url").value="";go(3)}
async function testClient(){if(client.type=="none"){go(3);return}const b=$("b2");b.disabled=true;res("r2","wait",'<span class="spin"></span>Saying hello to your torrent app...');
 try{const d=await post("/api/setup/client");client={type:d.type,picked:true,name:d.name,count:d.count};$("rt_url").value=d.url;if(d.home&&!$("home").value)$("home").value=d.home;renderClients();
  res("r2","ok",`<b>${esc(d.msg)}</b>`);say(2,`${esc(d.name)} is ready. I can show progress and send torrents there for you. ✨`);happy(2);setTimeout(()=>go(3),1400)}
 catch(e){res("r2","bad",`<b>Not quite</b><br>${esc(e.msg)}`)}finally{b.disabled=false}}
const EM=n=>{n=(n||"").toLowerCase();return n.includes("anime")?"🍥":n.includes("tv")||n.includes("show")||n.includes("series")?"📺":n.includes("music")?"🎵":n.includes("audio")||n.includes("book")?"🎧":n.includes("movie")||n.includes("film")?"🎬":"📁"};
async function loadPlex(){if(det){renderLibs();return}
 try{det=await (await fetch("/api/setup/detect")).json()}catch(e){det={plex:null}}
 if(det.plex&&det.plex.length&&!libs.length){libs=det.plex.map(l=>({name:l.name,paths:l.paths,section:l.section,ok:l.ok,found:true,off:l.type=="artist"||l.ok.every(x=>!x)}));
  say(3,`I found <b class="g">${det.plex.length} Plex ${det.plex.length==1?"library":"libraries"}</b> on this PC and their folders. ✨ Untick any you don't want me to copy into.`);happy(3)}
 else if(!libs.length){say(3,`I couldn't find Plex on this PC, so add your libraries and pick the folders where their files live. Files are only ever <b class="g">copied into</b> these folders. Nothing is deleted or overwritten.`);addLib("Movies");addLib("TV Shows");return}
 renderLibs()}
function addLib(name){libs.push({name,paths:[]});renderLibs()}
function renderLibs(){$("libs").innerHTML=libs.map((l,i)=>`<div class="lib ${l.off?"off":""}"><div class="top"><input type="checkbox" ${l.off?"":"checked"} onchange="libs[${i}].off=!this.checked;renderLibs()" title="Use this library" style="width:18px;height:18px;accent-color:var(--seed)"><span class="em">${EM(l.name)}</span>
  <input type="text" value="${esc(l.name)}" placeholder="Library name" oninput="libs[${i}].name=this.value">${l.found?'<span class="found">FOUND IN PLEX</span>':""}<button class="x" onclick="libs.splice(${i},1);renderLibs()" title="Remove">✕</button></div>
  ${l.paths.map((p,j)=>`<div class="path"><span>💾 ${esc(p)}</span>${l.ok&&l.ok[j]===false?'<em class="st" style="color:var(--warn)" title="This PC can\'t open it right now">⚠ not reachable</em>':""}<button class="x" onclick="libs[${i}].paths.splice(${j},1);renderLibs()">✕</button></div>`).join("")}
  <button class="link" onclick="browse(${i})">📁 Add a folder</button></div>`).join("")}
async function browse(i,path){pickFor=i;$("pick").classList.add("show");await nav(path||"")}
async function nav(path){const r=await fetch("/api/setup/browse?"+new URLSearchParams({path}));const d=await r.json();if(!r.ok){alert(d.error||"Can't open that folder");return}curPath=d.path;
 $("cur").textContent=d.path||"Pick a drive";$("usebtn").disabled=!d.path;
 $("fl").innerHTML=(d.path?`<div onclick='nav(${esc(JSON.stringify(d.parent||""))})'>⬆ Up</div>`:"")+d.folders.map(f=>`<div onclick='nav(${esc(JSON.stringify(f))})'>📁 ${esc(f)}</div>`).join("")}
function useFolder(){if(!curPath)return;libs[pickFor].paths.push(curPath);libs[pickFor].ok=null;$("pick").classList.remove("show");renderLibs()}
function checkLibs(){const ok=libs.filter(l=>!l.off&&l.name.trim()&&l.paths.length);if(!ok.length){res("r3","bad","<b>Add at least one library with a folder.</b>");return}$("r3").className="res";go(4)}
async function renderPx(){try{pxState=await (await fetch("/api/setup/prowlarr")).json()}catch(e){pxState={found:false,windows:false}}
 const local=pxState.found?["local","⚡","Prowlarr on this PC","Found it! I'll connect it"]:["local","⚡","Install it for me","On this PC, in one click"];
 $("pxopts").innerHTML=[local,["remote","🖥","On another PC","Enter its address and key"],["skip","⏭","Skip for now","Add it later in ⚙ Settings"]].map(([k,e,n,s])=>`<button class="opt ${pxMode==k?"on":""}" onclick="pickPx('${k}')"><span class="e">${e}</span>${n}<small>${s}</small></button>`).join("");
 $("pxlocal").style.display=pxMode=="local"?"block":"none";$("pxremote").style.display=pxMode=="remote"?"block":"none";
 if(pxMode=="local"){$("pxlocalmsg").innerHTML=pxState.found?`<b style="color:var(--ok)">Prowlarr is installed on this PC ✓</b> I'll connect it when you finish. No keys to copy.`:pxState.running||pxState.done?"":
  (pxState.windows?`<b>I'll download Prowlarr from its official GitHub page and install it.</b> Windows will ask you to allow it: click <b>Yes</b>.<div class="acts" style="margin-top:10px"><button class="go" onclick="installPx()">⚡ Install Prowlarr</button></div>`:`Install Prowlarr from <b>prowlarr.com</b>, then come back to this step.`);
  if(pxState.running||pxState.error||pxState.done)pxShow()}}
function pickPx(k){pxMode=k;renderPx()}
function pxShow(){const s=pxState;if(s.error)res("r4a","bad",`<b>Prowlarr didn't install</b><br>${esc(s.error)}`);else if(s.running)res("r4a","wait",`<span class="spin"></span>${esc(s.step)}`);else if(s.done){res("r4a","ok",`<b>${esc(s.step)}</b><br>After setup, open Prowlarr (<code>${esc(s.url||"http://localhost:9696")}</code>) → <b>Indexers → Add Indexer</b>, pick your trackers and sign in to them there. They'll appear in Seedbox Picker automatically.`);say(4,"Prowlarr is ready! ✨");happy(4)}}
async function installPx(){await post("/api/setup/prowlarr");pollPx()}
async function pollPx(){pxState=await (await fetch("/api/setup/prowlarr")).json();$("pxlocalmsg").innerHTML="";pxShow();if(pxState.running)setTimeout(pollPx,2000)}
async function testRemotePx(){res("r4b","wait",'<span class="spin"></span>Checking Prowlarr...');try{const d=await post("/api/setup/prowlarr/test");res("r4b","ok",`<b>${esc(d.msg)}</b>`);happy(4)}catch(e){res("r4b","bad",esc(e.msg))}}
function renderSum(){const L=libs.filter(l=>!l.off&&l.name.trim()&&l.paths.length);
 const px=pxMode=="local"?(pxState&&(pxState.found||pxState.done)?"Prowlarr on this PC":"Prowlarr on this PC (not installed yet)"):pxMode=="remote"?esc($("prowlarr_url").value||"another PC"):"Skipped (add later in ⚙ Settings)";
 $("sum").innerHTML=[["☁","Seedbox",seed?`${esc(seed.host)} · ${seed.protocol.toUpperCase()}`:"not connected"],["🧲","Torrent app",client.type!="none"&&client.name?`${esc(client.name)} · ${client.count} torrents`:"Skipped"],
  ...L.map(l=>[EM(l.name),esc(l.name),l.paths.map(esc).join("<br>")]),["🔭","Search",px]].map(([e,n,v])=>`<div><span class="e">${e}</span><b>${n}</b><span class="v">${v}</span></div>`).join("")}
async function finish(){const b=$("b5");b.disabled=true;res("r5","wait",'<span class="spin"></span>Casting the final spell...');
 try{const d=await post("/api/setup/save");maxDone=5;go(6);confetti();if(d.lan_ip)$("lanaddr").textContent=`http://${d.lan_ip}:${d.port}`;
  setTimeout(()=>{const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);$("donemsg").innerHTML="Seedbox Picker is running. ✨";$("openapp").style.display="inline-block"}}catch(e){}},2000)},4000)}
 catch(e){res("r5","bad",`<b>Couldn't finish</b><br>${esc(e.msg)}`);b.disabled=false}}
function confetti(){const c=document.createElement("div");c.className="confetti";const cols=["#7c5cff","#4cc9f0","#ffcd57","#e5a00d","#3ddc97","#ff8fab"];
 for(let i=0;i<120;i++){const p=document.createElement("i");p.style.left=Math.random()*100+"%";p.style.background=cols[i%cols.length];p.style.animationDelay=Math.random()*.8+"s";p.style.animationDuration=(2+Math.random()*1.6)+"s";c.appendChild(p)}
 document.body.appendChild(c);setTimeout(()=>c.remove(),5000)}
document.addEventListener("keydown",e=>{if(e.key!="Enter"||e.target.tagName=="TEXTAREA")return;if(cur==1)testSeedbox();else if(cur==2)testClient();else if(cur==0)go(1)});
renderSteps();
</script></body></html>"""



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


if __name__ == "__main__":
    main()
