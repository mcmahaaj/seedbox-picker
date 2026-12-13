"""Quick checks to run before committing (no seedbox or Plex needed):

    python tools/check.py

* every file in files.txt exists, and every file in src/ and web/ is listed there
* every "@@include" in web/index.html points at a listed file
* src/*.py compile, and pyflakes (if installed) finds no undefined names when
  they are read together, the way seedbox_picker.py runs them
"""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    sys.path.insert(0, ROOT)
    ok = True
    with open(os.path.join(ROOT, "files.txt"), encoding="utf-8") as f:
        text = f.read()
    names = [l.split("#", 1)[0].strip() for l in text.splitlines()]
    names = [n for n in names if n]
    listed = set(names)
    for n in names:
        if not os.path.isfile(os.path.join(ROOT, n)):
            print(f"files.txt lists {n}, which doesn't exist")
            ok = False
    for d in ("src", "web"):
        for base, _, files in os.walk(os.path.join(ROOT, d)):
            for fn in files:
                rel = os.path.relpath(os.path.join(base, fn), ROOT).replace(os.sep, "/")
                if "__pycache__" not in rel and rel not in listed:
                    print(f"{rel} isn't in files.txt, so updates won't deliver it")
                    ok = False
    with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as f:
        for line in f:
            if line.startswith("@@include "):
                inc = "web/" + line.split(None, 1)[1].strip()
                if inc not in listed:
                    print(f"web/index.html includes {inc}, which isn't in files.txt")
                    ok = False
    parts = [n for n in names if n.startswith("src/") and n.endswith(".py")]
    combined = ""
    for p in parts:
        with open(os.path.join(ROOT, p), encoding="utf-8") as f:
            src = f.read()
        try:
            compile(src, p, "exec")
        except SyntaxError as ex:
            print(f"{p}: {ex}")
            ok = False
        combined += f"# ==== {p} ====\n" + src + "\n"
    try:
        import pyflakes  # noqa: F401
    except ImportError:
        print("(pyflakes not installed: skipped the undefined-name check; pip install pyflakes)")
    else:
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as t:
            t.write("__file__ = MANIFEST = parse_manifest = ''  # names the launcher provides\n" + combined)
        out = subprocess.run([sys.executable, "-m", "pyflakes", t.name], capture_output=True, text=True).stdout
        os.unlink(t.name)
        bad = [l for l in out.splitlines() if "undefined name" in l or "redefinition of unused" in l]
        if bad:
            ok = False
            print("pyflakes (line numbers are in the combined src/ files; search for '# ==== src/'):")
            print("\n".join(bad))
    print("OK" if ok else "Problems found")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
