# --------------------------------------------------------------------------
# Web page and images. They live in web/ as normal files; the page is put
# together from web/index.html, whose "@@include <file>" lines pull in the
# CSS and script files in web/css and web/js (paths are relative to web/).
# --------------------------------------------------------------------------

WEB_DIR = os.path.join(APP_DIR, "web")


def web_text(name):
    with open(os.path.join(WEB_DIR, name), "r", encoding="utf-8") as f:
        return f.read()


def build_page(name):
    """web/<name> with every "@@include <path>" line replaced by that file's contents."""
    out = []
    for line in web_text(name).splitlines(keepends=True):
        if line.startswith("@@include "):
            out.append(web_text(line[len("@@include "):].strip()))
        else:
            out.append(line)
    return "".join(out)


ICON_SVG = web_text("icon.svg")
with open(os.path.join(WEB_DIR, "icon.png"), "rb") as _f:
    ICON_PNG = _f.read()
CATS_SVG = web_text("cats.svg")
PIX_SVG = web_text("pix.svg")  # Pix the Plex Wizard, the mascot
PAGE = build_page("index.html")  # the main app page


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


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


