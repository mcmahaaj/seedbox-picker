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

Code layout: this file is only the launcher. The app itself is in src/*.py,
which run in order (the order of files.txt) as if they were one file, so they
all share one set of names. The web page is in web/. See CLAUDE.md for a map.
"""

import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
MANIFEST = "files.txt"  # every file the app needs, in order; the self-update fetches exactly these


def parse_manifest(text):
    """files.txt -> list of relative paths ("/" separators). Blank lines and # comments are skipped."""
    names = []
    for line in text.splitlines():
        n = line.split("#", 1)[0].strip()
        if not n:
            continue
        if n.startswith(("/", "\\")) or ".." in n.split("/") or ":" in n:
            raise RuntimeError(f"Bad file name in {MANIFEST}: {n!r}")
        names.append(n)
    return names


def app_files(folder=APP_DIR):
    with open(os.path.join(folder, MANIFEST), "r", encoding="utf-8") as f:
        return parse_manifest(f.read())


def _say(msg):
    if "--background" in sys.argv:  # no console: note it in app.log
        try:
            with open(os.path.join(APP_DIR, "app.log"), "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except OSError:
            pass
    else:
        print(msg)


def _fetch_missing_files():
    """An update from a version before the code was split into src/ and web/ only brings
    seedbox_picker.py and a few other files. Fetch whatever else is missing, from the same
    place updates come from, before starting."""
    try:
        if all(os.path.isfile(os.path.join(APP_DIR, *n.split("/"))) for n in app_files()):
            return
    except OSError:
        pass
    import json
    import ssl
    import urllib.request
    try:
        with open(os.path.join(APP_DIR, "config.json"), "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    src = (cfg.get("update_source") or "github:mcmahaaj/seedbox-picker").strip()
    _say("Some app files are missing (normal right after updating to the new layout). Fetching them...")

    def ctx():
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

    def get(name):
        if src.startswith("github:"):
            repo = src.split(":", 1)[1].strip("/")
            url = f"https://raw.githubusercontent.com/{repo}/{cfg.get('update_branch') or 'main'}/{name}"
            req = urllib.request.Request(url, headers={"User-Agent": "seedbox-picker-updater"})
            with urllib.request.urlopen(req, timeout=120, context=ctx()) as r:
                return r.read()
        with open(os.path.join(src, *name.split("/")), "rb") as f:
            return f.read()

    try:
        if not os.path.isfile(os.path.join(APP_DIR, MANIFEST)):
            data = get(MANIFEST)
            parse_manifest(data.decode("utf-8"))
            with open(os.path.join(APP_DIR, MANIFEST), "wb") as f:
                f.write(data)
        for n in app_files():
            target = os.path.join(APP_DIR, *n.split("/"))
            if os.path.isfile(target):
                continue
            data = get(n)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target + ".new", "wb") as f:
                f.write(data)
            os.replace(target + ".new", target)
        _say("Got them.")
    except Exception as ex:
        _say(f"Couldn't fetch the missing app files ({ex}). Run update.bat, then start.bat.")
        sys.exit(1)


_fetch_missing_files()
for _part in [n for n in app_files() if n.startswith("src/") and n.endswith(".py")]:
    _path = os.path.join(APP_DIR, *_part.split("/"))
    with open(_path, "r", encoding="utf-8") as _f:
        exec(compile(_f.read(), _path, "exec"), globals())

if __name__ == "__main__":
    main()  # noqa: F821  (defined in src/main.py)
