#!/usr/bin/env python3
"""Serve the original Avian Visitors preview with a separate /settings page."""
import base64
from datetime import datetime, timedelta, timezone
from urllib.request import ProxyHandler
import html
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs

import avian_birdweather as avian

# name, label, kind, display fallback (never written unless changed), range
FIELDS = (
    ("shoot_title", "Title", "text", "", 100),
    ("shoot_subtitle", "Subtitle", "text", "", 100),
    ("bird_names", "Bird names", "bool", False, None),
    ("shoot_eyebrow_px", "Title size (px)", "int", 18, (8, 96)),
    ("shoot_headline_px", "Subtitle size (px)", "int", 42, (8, 128)),
    ("shoot_paper", "Paper color", "color", "#f4e5b6", None),
    ("saturation", "Panel saturation", "float", 0.6, (0, 1)),
    ("opening", "Mat opening (fraction of panel height)", "float", 0.7071, (0.1, 1)),
)
PATH = "/settings"
FRAME = avian.ROOT / "frame"

STYLE = """
:root{height:auto;min-height:100%}body{height:auto;min-height:100vh;overflow:auto}
main{max-width:43rem;margin:auto;padding:2rem 1.25rem 3rem}
a{color:var(--accent)}h1,h2{font-weight:normal}
h1{font-size:2.3rem;margin:1rem 0}h2{font-size:1.35rem;margin:0 0 1rem}
section{border:1px solid var(--hairline);border-radius:12px;background:var(--paper-2);padding:1.15rem;margin-bottom:1rem}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem}
label{display:block;font-weight:600}input,select{width:100%;border:1px solid var(--hairline);border-radius:6px;
background:var(--paper);color:var(--ink);padding:.6rem;margin-top:.3rem;font:inherit}
small{display:block;font-weight:normal;margin-top:.3rem;color:var(--ink-2)}
.actions{display:flex;flex-wrap:wrap;gap:.6rem}button{font:inherit;font-weight:600;padding:.65rem 1rem;
border:1px solid var(--accent);border-radius:6px;color:var(--paper);background:var(--accent);cursor:pointer}
button.secondary{color:var(--accent);background:transparent}.notice{padding:.75rem;border-left:3px solid var(--accent)}
button:disabled{opacity:.55;cursor:default}
@media(max-width:34rem){.grid{grid-template-columns:1fr}}
"""

THEME_JS = b"""
(function () {
    var key = 'bird:theme:v2', legacy = 'bird:theme';
    var media = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
    function sync() {
        var pref = 'auto';
        try {
            var value = localStorage.getItem(key);
            if (value === 'light' || value === 'dark' || value === 'auto') pref = value;
            else {
                value = localStorage.getItem(legacy);
                if (value === 'light' || value === 'dark') pref = value;
            }
        } catch (error) {}
        var resolved = pref === 'auto' ? (media && media.matches ? 'dark' : 'light') : pref;
        document.documentElement.setAttribute('data-theme', resolved);
    }
    sync();
    window.addEventListener('pageshow', sync);
    window.addEventListener('storage', function (event) {
        if (event.key === key || event.key === legacy || event.key === null) sync();
    });
    if (media) {
        if (media.addEventListener) media.addEventListener('change', sync);
        else if (media.addListener) media.addListener(sync);
    }
})();
"""

class SettingsError(ValueError):
    pass

def parse_value(raw, label, kind, bounds):
    try:
        if kind == "text":
            if len(raw) <= bounds and not any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
                return raw
        elif kind == "color":
            if raw == "" or re.fullmatch(r"#[0-9a-fA-F]{6}", raw):
                return raw
        elif kind == "bool" and raw in ("true", "false"):
            return raw == "true"
        elif kind in ("int", "float"):
            val = int(raw) if kind == "int" else float(raw)
            if math.isfinite(val) and bounds[0] <= val <= bounds[1]:
                return val
    except (ValueError, OverflowError):
        pass
    raise SettingsError(f"Check {label.lower()}.")

def token(info):
    return f"{info.st_ino}:{info.st_mtime_ns}:{info.st_size}:{info.st_ctime_ns}"

def snapshot(path):
    # Open the target without following a newly substituted symlink.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 65536:
            raise SettingsError("The frame config must be a regular file owned by the frame user.")
        raw = f.read(65537)
        if len(raw) > 65536 or token(os.fstat(f.fileno())) != token(info):
            raise SettingsError("The config changed while reading. Try again.")
    text = raw.decode("utf-8")
    return info, text, avian.tomllib.loads(text)

def form_value(doc, key, default):
    val = doc.get(key, default)
    return ("true" if val else "false") if isinstance(val, bool) else str(val)

# The allowlisted values are simple scalars. Refuse an unusual representation
# instead of reformatting the document. Reparse the entire result before saving.
SCALAR = r"""(?:"(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*'|[-+a-zA-Z0-9_.]+)"""

def revise(text, doc, edits):
    add = []
    for key, val in edits.items():
        encoded = json.dumps(val, ensure_ascii=False, allow_nan=False)
        if key not in doc:
            add.append(f"{key} = {encoded}")
            continue
        pattern = re.compile(rf"^([ \t]*{key}[ \t]*=[ \t]*){SCALAR}([ \t]*(?:#[^\r\n]*)?)(\r?)$", re.M)
        matches = list(pattern.finditer(text))
        if len(matches) != 1:
            raise SettingsError(f"Could not edit {key} without changing the config format.")
        hit = matches[0]
        text = text[:hit.start()] + hit[1] + encoded + hit[2] + hit[3] + text[hit.end():]
    if add:
        newline = "\r\n" if "\r\n" in text else "\n"
        text = newline.join(add) + newline + text
    if avian.tomllib.loads(text) != {**doc, **edits}:
        raise SettingsError("No settings saved: the edit would change other config values.")
    return text

def replace_config(path, info, text):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".display-settings-", delete=False) as f:
            tmp = f.name
            if os.fstat(f.fileno()).st_gid != info.st_gid:
                os.fchown(f.fileno(), -1, info.st_gid)
            os.fchmod(f.fileno(), stat.S_IMODE(info.st_mode) & 0o777)
            f.write(text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        if token(path.lstat()) != token(info):
            raise SettingsError("The config changed while you were editing. Review the current values and try again.")
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp:
            os.unlink(tmp)

def current_source(doc):
    if doc.get("species_source") == "birdweather":
        return "station" if doc.get("bw_station_id") else "zip"
    if doc.get("shoot"):
        return "microphone"
    return "keep"

def subtitle_default(doc):
    return 39 if current_source(doc) in ("station", "zip") else 42

def source_section(doc):
    current = current_source(doc)
    choices = [("zip", "BirdWeather ZIP / postal code"),
               ("station", "BirdWeather station"), ("microphone", "My BirdNET-Pi microphone")]
    if current == "keep":
        choices.insert(0, ("keep", "Keep current source"))
    options = "".join(f'<option value="{v}"{" selected" if v == current else ""}>{label}</option>'
                      for v, label in choices)
    postal = html.escape(str(doc.get("zip", "")), quote=True)
    station = html.escape(str(doc.get("bw_station_id", "")), quote=True)
    return f'''<section><h2>Bird source</h2><div class="grid">
<label>Source<select name="bird_source">{options}</select></label>
<label>ZIP / postal code<input name="bird_zip" value="{postal}" maxlength="10"></label>
<label>Public station ID<input name="bird_station" value="{station}" maxlength="10" inputmode="numeric"></label>
</div><small>Microphone uses your configured BirdNET-Pi. A new source is checked before saving.</small></section>'''

SOURCE_FIELDS = {"bird_source", "bird_zip", "bird_station"}

def source_edits(doc, val):
    mode = val["bird_source"]
    now = current_source(doc)
    if mode == "keep" and now == "keep":
        return {}
    if mode == "microphone":
        return {} if mode == now else {"species_source": "", "shoot": True}
    if mode == "station":
        try:
            station = str(avian.birdweather.station_id(val["bird_station"].strip()))
        except ValueError:
            raise SettingsError("Enter the public BirdWeather station number.")
        if mode == now and str(doc.get("bw_station_id", "")) == station and not doc.get("zip"):
            return {}
        return {"species_source": "birdweather", "shoot": True, "bw_station_id": station, "zip": ""}
    if mode == "zip":
        country = str(doc.get("bw_country", "us")).lower()
        postal = val["bird_zip"].strip().upper()
        pattern = r"[0-9]{5}" if country == "us" else r"[A-Z0-9][A-Z0-9 -]{1,9}"
        if not re.fullmatch(pattern, postal) or not re.fullmatch(r"[a-z]{2}", country):
            raise SettingsError("Enter a valid BirdWeather ZIP or postal code.")
        if mode == now and str(doc.get("zip", "")).upper() == postal and not doc.get("bw_station_id"):
            return {}
        return {"species_source": "birdweather", "shoot": True, "zip": postal, "bw_station_id": ""}
    raise SettingsError("Choose a bird source.")

def check_source(doc):
    mode = current_source(doc)
    try:
        if mode == "station":
            avian.birdweather.top_species_for_station(doc["bw_station_id"], limit=1, timeout=8)
        elif mode == "zip":
            location = avian.locator("", doc["zip"], str(doc.get("bw_country", "us")).lower())
            now = datetime.now(timezone.utc)
            query = ("query($p:InputDuration!," + avian.SCOPE + "){topSpecies(period:$p,limit:1,"
                     + avian.FILTER + "){count}}")
            result = avian.Source(location).query(query, p=avian.period(now-timedelta(days=1), now))
            if not isinstance(result.get("topSpecies"), list):
                raise ValueError("Unexpected BirdWeather result")
        elif mode == "microphone":
            url = avian.urlsplit(doc.get("base_url", "http://birdnet.local"))
            if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError("Invalid BirdNET-Pi URL")
            endpoint = url.geturl().rstrip("/") + "/avian/api/birdnet-api.php?action=recent&hours=1"
            headers = {}
            if doc.get("basic_user"):
                identity = f'{doc["basic_user"]}:{doc.get("basic_pass") or ""}'
                headers["Authorization"] = "Basic " + base64.b64encode(identity.encode()).decode()
            req = avian.Request(endpoint, headers=headers)
            with avian.build_opener(ProxyHandler({}), avian.NoRedirect()).open(req, timeout=6) as res:
                result = json.loads(res.read(262145))
            if not isinstance(result, dict) or not isinstance(result.get("species"), list):
                raise ValueError("Unexpected BirdNET-Pi result")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        if mode == "microphone":
            raise SettingsError("Could not reach your BirdNET-Pi. The current bird source was kept.")
        if mode == "station":
            raise SettingsError("Could not verify that BirdWeather station. The current bird source was kept.")
        raise SettingsError("Could not verify that ZIP or postal code with BirdWeather. The current bird source was kept.")

def field(doc, spec):
    key, label, kind, default, bounds = spec
    raw = form_value(doc, key, subtitle_default(doc) if key == "shoot_headline_px" else default)
    hint = ""
    if kind == "bool":
        control = f'<select name="{key}">' + "".join(
            f'<option value="{v}"{" selected" if v == raw else ""}>{name}</option>'
            for v, name in (("true", "Show"), ("false", "Hide"))
        ) + "</select>"
    else:
        esc = html.escape(raw, quote=True)
        attrs = ""
        if kind in ("int", "float"):
            attrs = f' type="number" min="{bounds[0]}" max="{bounds[1]}" step="{"1" if kind=="int" else "any"}" required'
        if kind == "text":
            attrs = f' maxlength="{bounds}"'
            if key == "shoot_title" and key not in doc:
                attrs += ' placeholder="Automatic"'
        if kind == "color":
            attrs = ' maxlength="7" placeholder="#f4e5b6"'
            hint = "<small>Hex color, or blank for the original paper color.</small>"
        control = f'<input name="{key}"{attrs} value="{esc}">'
    return f"<label>{label}{control}{hint}</label>"

class SettingsHandler(avian.Handler):
    def page(self, message="", status=200):
        try:
            info, _, doc = snapshot(self.server.config)
        except (OSError, ValueError):
            return self.reply(503, b"Could not read the frame config.")
        job = self.server.refresh
        result = None if job is None else job.poll()
        running = job is not None and result is None
        if not message and job is not None:
            message = "Refreshing the frame…" if running else (
                "Frame refreshed." if result == 0 else "Frame refresh failed. Check the preview terminal.")
        notice = f'<p class="notice" role="status">{html.escape(message)}</p>' if message else ""
        selected = {s[0]: field(doc, s) for s in FIELDS}
        groups = "".join(
            f'<section><h2>{heading}</h2><div class="grid">' +
            "".join(selected[k] for k in keys) + "</div></section>"
            for heading, keys in (
                ("Collage", ("shoot_title", "shoot_subtitle", "bird_names", "shoot_paper", "shoot_eyebrow_px", "shoot_headline_px")),
                ("Panel", ("saturation", "opening")),
            )
        )
        disabled = " disabled" if running else ""
        body = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Frame settings</title><script src="/settings-theme.js"></script>
<link rel="stylesheet" href="/styles.css"><style>{STYLE}</style></head><body><main>
<a href="/">← Avian Visitors</a><h1>Frame settings</h1>{notice}
<form method="post" action="{PATH}">
<input type="hidden" name="csrf" value="{self.server.csrf}">
<input type="hidden" name="revision" value="{token(info)}">
{source_section(doc)}{groups}<div class="actions"><button name="action" value="refresh"{disabled}>Save and refresh frame</button>
<button class="secondary" name="action" value="save"{disabled}>Save only</button></div></form>
</main></body></html>'''
        self.reply(status, body.encode(), "text/html; charset=utf-8", (
            ("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"),
            ("Referrer-Policy", "no-referrer"),
        ))

    def do_GET(self):
        if self.path == "/settings-theme.js":
            if not avian.HOST.fullmatch(self.headers.get("Host", "")):
                return self.reply(403, b"Forbidden")
            return self.reply(200, THEME_JS, "text/javascript; charset=utf-8")
        if self.path == "/avian/api/menu.php":
            if not avian.HOST.fullmatch(self.headers.get("Host", "")):
                return self.reply(403, b"Forbidden")
            return self.json({"items": [
                {"label": "Frame settings", "href": PATH, "native": False, "full": True},
            ], "auth": {}})
        route = self.path.partition("?")[0]
        if route != PATH:
            return super().do_GET()
        if not avian.HOST.fullmatch(self.headers.get("Host", "")):
            return self.reply(403, b"Forbidden")
        outcome = {"saved": "Settings saved.", "refresh": "Settings saved. Refreshing the frame…",
                   "refresh-error": "Settings saved, but the frame refresh could not start."}
        query = parse_qs(self.path.partition("?")[2])
        message = outcome.get(query.get("result", [""])[0], "")
        if query.get("result") == ["refresh"] and self.server.refresh is not None:
            code = self.server.refresh.poll()
            if code is not None:
                message = "Settings saved. Frame refreshed." if code == 0 else (
                    "Settings saved, but the frame refresh failed. Check the preview terminal.")
        return self.page(message)

    def do_POST(self):
        host = self.headers.get("Host", "")
        if self.path != PATH:
            return self.reply(404, b"Not found")
        if not avian.HOST.fullmatch(host) or self.headers.get("Origin") != f"http://{host}":
            return self.reply(403, b"Open the settings on localhost to save.")
        if self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            return self.reply(403, b"Forbidden")
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            return self.reply(415, b"Unsupported input")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192 or self.headers.get("Transfer-Encoding"):
                return self.reply(400, b"Invalid form")
            self.connection.settimeout(8)
            data = parse_qs(self.rfile.read(size).decode("utf-8"), keep_blank_values=True,
                            strict_parsing=True, max_num_fields=20, errors="strict")
            keys = {spec[0] for spec in FIELDS} | {"action", "csrf", "revision"} | SOURCE_FIELDS
            if set(data) != keys or any(len(v) != 1 for v in data.values()):
                return self.reply(400, b"Invalid form")
            val = {k: v[0] for k, v in data.items()}
            if val["csrf"] != self.server.csrf:
                return self.reply(403, b"Reload the settings page and try again.")
            if val["action"] not in ("save", "refresh"):
                return self.reply(400, b"Invalid action")
            return self.save_form(val)
        except SettingsError as exc:
            return self.page(str(exc), 400)
        except (UnicodeError, ValueError):
            return self.reply(400, b"Invalid form or config")
        except OSError:
            return self.page("Could not write the frame config.", 503)

    def save_form(self, val):
        with self.server.edit_lock:
            if self.server.refresh is not None and self.server.refresh.poll() is None:
                return self.page("A frame refresh is already running. Try again once it finishes.", 409)
            info, text, doc = snapshot(self.server.config)
            if val["revision"] != token(info):
                return self.page("The config changed while you were editing. Review the current values and try again.", 409)
            edits = {key: parse_value(val[key], label, kind, bounds)
                     for key, label, kind, default, bounds in FIELDS
                     if val[key] != form_value(doc, key, subtitle_default(doc) if key == "shoot_headline_px" else default)}
            source = source_edits(doc, val)
            if source:
                check_source({**doc, **source})
                edits.update(source)
            if edits:
                replace_config(self.server.config, info, revise(text, doc, edits))
            result = "saved"
            if val["action"] == "refresh":
                try:
                    self.server.refresh = self.server.launch_refresh()
                except OSError:
                    result = "refresh-error"
                else:
                    result = "refresh"
            return self.reply(303, b"", extra=(("Location", f"{PATH}?result={result}"),))

class SettingsSite(avian.Site):
    def __init__(self, port, config):
        super().__init__(port, config)
        self.RequestHandlerClass = SettingsHandler
        self.csrf = secrets.token_urlsafe(32)
        self.edit_lock = threading.Lock()
        self.refresh = None

    def launch_refresh(self):
        return subprocess.Popen(
            [sys.executable, str(FRAME / "display.py"), "--config", str(self.config), "--force", "--wait-lock"],
            cwd=FRAME, stdin=subprocess.DEVNULL, start_new_session=True,
        )

if __name__ == "__main__":
    if os.geteuid() == 0:
        raise SystemExit("Run as the frame user, not with sudo.")
    avian.Site = SettingsSite
    avian.main()
