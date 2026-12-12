"""Compose trusted page fragments and serve only assets named in this manifest."""
from .printers import MODELS
from .preferences import NOTIFICATION_EVENTS
from .resources import WEB_DIR

PUBLIC_ASSETS = frozenset((
    "/android-camera.js", "/telemetry.js", "/events.js", "/viewer.js", "/cameras.js",
    "/base.css", "/dashboard.css", "/telemetry.css",
))
OWNER_ASSETS = frozenset((
    "/shell.js", "/settings.js", "/reference-settings.js", "/monitor.js", "/print-preview.js",
    "/reference.js", "/settings.css",
))


def asset(path):
    if path not in PUBLIC_ASSETS | OWNER_ASSETS:
        raise FileNotFoundError
    mime = "text/css" if path.endswith(".css") else "text/javascript"
    return (WEB_DIR / path[1:]).read_bytes(), mime + "; charset=utf-8"


def _read(name):
    return (WEB_DIR / name).read_text(encoding="utf-8")


def shell(title, fragment):
    return _read("shell.html").replace("<!--page-title-->", title).replace("<!--page-->", fragment).encode()


def dashboard(*, owner):
    page = _read("monitor.html" if owner else "tailnet-viewer.html")
    for slot in ("android-camera", "telemetry", "camera-dialog"):
        page = page.replace(f"<!--{slot}-->", _read(slot + ".html"))
    if owner:
        return shell("造形監視", page.replace("<!--print-preview-->", _read("print-preview.html")))
    return page.encode()


def settings():
    options = "".join(f'<label class="check"><input type="checkbox" name="notification" value="{key}">{label}</label>'
                      for key, label in NOTIFICATION_EVENTS.items())
    page = _read("settings.html").replace("<!--notification-options-->", options)
    models = "".join(f'<option value="{p.name}" data-prefix="{p.prefix}" data-camera="{p.camera}">{p.name}</option>'
                     for p in MODELS)
    page = page.replace("<!--printer-options-->", models)
    return shell("設定", page.replace("<!--android-camera-settings-->", _read("android-camera-settings.html")))
