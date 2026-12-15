"""The dashboard's server: one page, the static files it needs, and JSON read from the store.

It binds a loopback address only, answers only GET and HEAD, opens the store read-only, and loads nothing from
outside: every font, script and style is served from this folder, and a content-security policy keeps it that way.

Loopback is open to every account on the computer, so the data is behind keys made for each run. The address the
command prints holds a token as `?access=TOKEN`, good for one visit. That visit is swapped for a second, different
value, the session key: the page carries it in a meta tag, its script keeps it in sessionStorage and removes the token
from the address, and every request for data then sends the session key in the X-Superhistory-Key header. The token
opens no data at all, so a copy of the address left in a process list, a terminal's scrollback or a browser's history is
worthless once it has been used, and the session key is in no cookie and in no address, so a program listening on
another port of this computer never receives it. The page and its static files hold no data and need no key.
"""
import hmac
import html
import ipaddress
import json
import os
import pathlib
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from kb import COMMAND, NAME, store
from kb.dashboard import catalog as cat, views
from kb.mask import mask

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
         ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8", ".html": "text/html; charset=utf-8"}
PAGES = ("projects", "people", "project", "person", "source", "search", "item")
POLICY = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
          "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


KEY_HEADER = f"X-{NAME}-Key"
NEEDS_KEY = f"This page needs this run's key. Open the address that `{COMMAND} dashboard` printed."
USED = (f"That address has been used. Its key is good for one visit; run `{COMMAND} dashboard` again for a new one, "
        "or reload the tab that opened it.")


class NotLoopback(ValueError):
    pass


def check_host(host):
    """The address to bind, or NotLoopback. Only an IPv4 loopback address is served: a name could resolve elsewhere."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise NotLoopback(f"{host!r} is not an address; the dashboard serves 127.0.0.1 only") from None
    if address.version != 4 or not address.is_loopback:
        raise NotLoopback(f"{host} is not a loopback address; the dashboard serves 127.0.0.1 only")
    return str(address)


def number(values, name, default=0):
    value = (values.get(name) or [""])[0]
    return int(value) if value.isascii() and value.isdigit() and len(value) < 10 else default


class Dashboard:
    """The store's path and config, and the catalog built from it, rebuilt when the store's files change."""

    def __init__(self, paths, config):
        self.paths, self.config = paths, config
        self._lock = threading.Lock()
        self._cached = (None, None)

    def connect(self):
        db = store.connect(self.paths.db, readonly=True)
        db.execute("PRAGMA query_only = ON")
        return db

    def _signature(self):
        sig = []
        for suffix in ("", "-wal"):
            try:
                st = os.stat(str(self.paths.db) + suffix)
                sig.append((st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append(None)
        return tuple(sig)

    def catalog(self, db):
        sig = self._signature()
        with self._lock:
            if self._cached[0] != sig:
                self._cached = (sig, cat.build(db))
            return self._cached[1]

    def api(self, name, values):
        """The JSON for /api/<name>, or None for a name that is not one. Raises LookupError for a missing record."""
        if name not in ("overview", "projects", "people", "project", "person", "source", "search", "item"):
            return None
        db = self.connect()
        try:
            if name == "search":
                query = (values.get("q") or [""])[0]
                return views.search_hits(db, query, (values.get("source") or [""])[0][:100] or None) if query.strip() else []
            catalog = self.catalog(db)
            offset = number(values, "offset")
            key = (values.get("key") or values.get("name") or [""])[0][:300]
            if name == "overview":
                return views.overview(db, catalog, self.paths, self.config)
            if name == "projects":
                return views.projects(catalog)
            if name == "people":
                return views.people(catalog)
            if name == "item":
                page = (values.get("page") or [""])[0]
                found = views.item(db, catalog, number(values, "id"),
                                   int(page) if page.isascii() and page.isdigit() and len(page) < 10 else None,
                                   (values.get("q") or [""])[0][:200])
            else:
                found = {"project": views.project, "person": views.person, "source": views.source}[name](
                    catalog, key, offset)
            if found is None:
                raise LookupError(name)
            return found
        finally:
            db.close()


class Handler(BaseHTTPRequestHandler):
    server_version = NAME
    sys_version = ""

    def _send(self, code, body, ctype, head=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Content-Security-Policy", POLICY)
        if code == 405:
            self.send_header("Allow", "GET, HEAD")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, code, data, head=False):
        self._send(code, json.dumps(data).encode(), "application/json", head)

    def _has_key(self):
        return self.server.is_session(self.headers.get(KEY_HEADER, ""))

    def _page(self, key, head):
        """The page. With a session key to hand over, a meta tag carries it to the page's script."""
        with open(os.path.join(STATIC, "index.html"), "rb") as fh:
            body = fh.read()
        if key:
            body = body.replace(b'<meta charset="utf-8">', b'<meta charset="utf-8">\n<meta name="superhistory-key" '
                                b'content="' + key.encode("ascii") + b'">', 1)
        return self._send(200, body, TYPES[".html"], head)

    def do_GET(self, head=False):
        host = self.headers.get("Host", "")
        if host not in self.server.allowed_hosts:
            return self._send(403, b"This address is not served.", "text/plain; charset=utf-8", head)
        url = urlparse(self.path)
        query = parse_qs(url.query)
        parts = [p for p in url.path.split("/") if p]
        if "access" in query:
            session = None
            if not head and (not parts or parts[0] in PAGES):
                session = self.server.spend((query["access"] or [""])[0])
            if session:
                return self._page(session, head)
            return self._send(403, USED.encode(), "text/plain; charset=utf-8", head)
        if parts[:1] == ["api"] and not self._has_key():
            return self._json(403, {"error": NEEDS_KEY}, head)
        try:
            if parts[:1] == ["api"] and len(parts) == 2:
                data = self.server.dashboard.api(parts[1], parse_qs(url.query))
                if data is None:
                    return self._json(404, {"error": "not found"}, head)
                return self._json(200, data, head)
            if parts[:1] == ["static"] and len(parts) == 2:
                ext = os.path.splitext(parts[1])[1]
                asset = next((entry for entry in pathlib.Path(STATIC).iterdir()
                              if entry.name == parts[1] and not entry.is_symlink() and entry.is_file()), None)
                if ext in TYPES and asset is not None:
                    with asset.open("rb") as fh:
                        return self._send(200, fh.read(), TYPES[ext], head)
                return self._send(404, b"Not found", "text/plain; charset=utf-8", head)
            if not parts or parts[0] in PAGES:
                return self._page(None, head)
            return self._send(404, b"Not found", "text/plain; charset=utf-8", head)
        except LookupError:
            return self._json(404, {"error": "not found"}, head)
        except (store.NeedsRebuild, sqlite3.OperationalError) as exc:
            return self._json(503, {"error": mask(str(exc))}, head)
        except Exception:
            sys.stderr.write(mask(traceback.format_exc()))
            return self._json(500, {"error": "Something went wrong reading the knowledge base."}, head)

    def do_HEAD(self):
        self.do_GET(head=True)

    def _refuse(self):
        self._send(405, b"The dashboard only reads.", "text/plain; charset=utf-8")

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows this would let another account bind the same port

    def __init__(self, address, dashboard):
        super().__init__(address, Handler)
        self.dashboard = dashboard
        port = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.token = secrets.token_hex(16)  # in the printed address, good for one visit, opens no data
        self.session = None  # made by that visit; the only value the data accepts
        self.spent = threading.Event()
        self._lock = threading.Lock()

    def is_session(self, value):
        session = self.session
        return session is not None and hmac.compare_digest(str(value).encode(), session.encode())

    def spend(self, value):
        """The session key for the first visit with the token, and None for every other attempt."""
        with self._lock:
            if self.spent.is_set() or not hmac.compare_digest(str(value).encode(), self.token.encode()):
                return None
            self.session = secrets.token_hex(16)
            self.spent.set()
            return self.session

    @property
    def url(self):
        """The address to open: it holds this run's token, good for one visit."""
        return f"http://127.0.0.1:{self.server_address[1]}/?access={self.token}"


def make_server(paths, config, port=0, host="127.0.0.1"):
    """A dashboard server bound to a loopback address, on `port` or a free one, not yet serving."""
    return Server((check_host(host), port), Dashboard(paths, config))


class Handoff:
    """Points a browser at the dashboard without putting its key in the browser's command line, where any account on
    the computer can read it. The browser is given a file only this user can read, in a folder only this user can
    enter, that redirects to the address. The file is removed as soon as the address has been used, since its key is
    then spent, and in any case when the dashboard stops."""

    def __init__(self, dashboard):
        self.dashboard = dashboard
        self.folder = tempfile.mkdtemp(prefix=f"{COMMAND}-")  # mode 0700
        self.path = os.path.join(self.folder, "open.html")
        address = html.escape(dashboard.url, quote=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={address}">'
                     f'<title>{NAME}</title><p><a href="{address}">Open the {NAME} dashboard</a>\n')
        threading.Thread(target=self._remove_when_spent, daemon=True).start()

    def open(self):
        return webbrowser.open(pathlib.Path(self.path).as_uri())

    def _remove_when_spent(self):
        self.dashboard.spent.wait()
        self.remove()

    def remove(self):
        shutil.rmtree(self.folder, ignore_errors=True)
