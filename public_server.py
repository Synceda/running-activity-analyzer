"""Public web server for Synceda (Phase 8A).

Serves the static frontend and POST /api/analyze through Waitress.
Standard library, waitress and the existing project modules only.
"""
import errno
import ipaddress
import json
import os
import sys
import threading
import time
import traceback
import urllib.parse
from collections import deque
from http import HTTPStatus
from pathlib import Path

import analyze_request
import waitress

DEFAULT_PORT = 8766
ALLOWED_DIRS = ("css", "js", "assets")
MAX_UPLOAD_BYTES = analyze_request.MAX_UPLOAD_BYTES
MAX_REQUEST_BODY = MAX_UPLOAD_BYTES + 1024 * 1024
INBUF_OVERFLOW = MAX_UPLOAD_BYTES + 2 * 1024 * 1024
OUTBUF_OVERFLOW = 10 * 1024 * 1024
DRAIN_CHUNK = 64 * 1024
MAX_DRAIN_BYTES = 100 * 1024 * 1024
RATE_LIMIT = 20
RATE_WINDOW_SECONDS = 3600.0
RATE_SWEEP_INTERVAL = 60.0


def _now():
    return time.monotonic()


def _client_addr(environ):
    if os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
        raw = environ.get("HTTP_CF_CONNECTING_IP")
        if raw:
            try:
                return str(ipaddress.ip_address(raw.strip()))
            except ValueError:
                pass
    return environ.get("REMOTE_ADDR")

CONTENT_TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".ico": "image/x-icon",
}


def _status(code):
    try:
        reason = HTTPStatus(code).phrase
    except ValueError:
        reason = "Status"
    return "%d %s" % (code, reason)


def make_app(frontend_dir, allowed_hosts):
    root = os.path.realpath(str(frontend_dir))
    hosts = []
    for raw in allowed_hosts:
        host = raw.strip().lower()
        if host and host not in hosts:
            hosts.append(host)
    host_set = set(hosts)
    first = hosts[0] if hosts else ""
    if first.startswith("127.0.0.1:"):
        forbidden_body = ("Open Synceda at http://%s/" % first).encode("ascii")
    else:
        forbidden_body = ("Open Synceda at https://%s/" % first).encode("ascii")

    rate_lock = threading.Lock()
    rate_hits = {}
    last_sweep = 0.0

    def allow_analysis(addr):
        nonlocal last_sweep
        now = _now()
        with rate_lock:
            if now - last_sweep >= RATE_SWEEP_INTERVAL:
                last_sweep = now
                for key in list(rate_hits):
                    stale = rate_hits[key]
                    if now - stale[-1] > RATE_WINDOW_SECONDS:
                        del rate_hits[key]
            hits = rate_hits.get(addr)
            if hits is not None:
                while hits and now - hits[0] > RATE_WINDOW_SECONDS:
                    hits.popleft()
                if not hits:
                    del rate_hits[addr]
                    hits = None
            if hits is not None and len(hits) >= RATE_LIMIT:
                return False
            if hits is None:
                hits = rate_hits[addr] = deque()
            hits.append(now)
            return True

    def respond(start_response, code, body=b"", ctype=None,
                length=None, head=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        headers = [("Content-Length",
                    str(len(body) if length is None else length))]
        if ctype is not None:
            headers.append(("Content-Type", ctype))
        headers.append(("Cache-Control", "no-store"))
        start_response(_status(code), headers)
        return [] if head or not body else [body]

    def json_error(start_response, code, error):
        return respond(start_response, code, json.dumps({"error": error}),
                       "application/json")

    def forbidden(start_response):
        return respond(start_response, 403, forbidden_body, "text/plain")

    # -- static files -----------------------------------------------------

    def static(environ, start_response, head):
        path = environ.get("PATH_INFO") or "/"
        if "\\" in path:
            return respond(start_response, 404)
        segs = [s for s in path.split("/") if s != ""]
        if path == "/":
            rel, base = ["index.html"], root
        else:
            if (not segs or segs[0] not in ALLOWED_DIRS or len(segs) < 2
                    or any(s.startswith(".") for s in segs)):
                return respond(start_response, 404)
            rel = segs
            base = os.path.realpath(os.path.join(root, segs[0]))
        full = os.path.realpath(os.path.join(root, *rel))
        if full != base and not full.startswith(base + os.sep):
            return respond(start_response, 404)
        if not os.path.isfile(full):
            return respond(start_response, 404)
        ctype = CONTENT_TYPES.get(os.path.splitext(full)[1].lower(),
                                  "application/octet-stream")
        if head:
            return respond(start_response, 200, b"", ctype, head=True,
                           length=os.path.getsize(full))
        with open(full, "rb") as f:
            data = f.read()
        return respond(start_response, 200, data, ctype)

    # -- analyze endpoint ---------------------------------------------------

    def drain(stream, declared):
        left = declared
        drained = 0
        while left > 0 and drained < MAX_DRAIN_BYTES:
            want = min(DRAIN_CHUNK, left, MAX_DRAIN_BYTES - drained)
            try:
                chunk = stream.read(want)
            except Exception:
                break
            if not chunk:
                break
            drained += len(chunk)
            left -= len(chunk)

    def analyze(environ, start_response):
        plan = environ.get("HTTP_X_SYNCEDA_PLAN")
        if plan is None:
            return json_error(start_response, 400, "missing_plan")
        raw_len = environ.get("CONTENT_LENGTH")
        if raw_len is None:
            return json_error(start_response, 411, "length_required")
        try:
            length = int(raw_len)
        except ValueError:
            return json_error(start_response, 400, "bad_request")
        if length < 0:
            return json_error(start_response, 400, "bad_request")
        stream = environ["wsgi.input"]
        if length > MAX_UPLOAD_BYTES:
            drain(stream, length)
            return json_error(start_response, 413, "too_large")
        body = stream.read(length)
        if len(body) < length:
            return json_error(start_response, 400, "bad_request")
        if not allow_analysis(_client_addr(environ)):
            return json_error(start_response, 429, "too_many")
        result = analyze_request.analyze_request(body, plan)
        return respond(start_response, 200, result, "application/json")

    # -- dispatch -----------------------------------------------------------

    def dispatch(environ, start_response):
        host = environ.get("HTTP_HOST")
        if host is None or host.strip().lower() not in host_set:
            return forbidden(start_response)
        method = environ.get("REQUEST_METHOD", "")
        if method == "GET":
            return static(environ, start_response, head=False)
        if method == "HEAD":
            return static(environ, start_response, head=True)
        if method == "POST":
            raw_uri = environ.get("REQUEST_URI") or environ.get("PATH_INFO", "")
            if raw_uri.split("?", 1)[0] != "/api/analyze":
                return respond(start_response, 404)
            return analyze(environ, start_response)
        return respond(start_response, 501)

    # -- WSGI entry point -----------------------------------------------------

    def app(environ, start_response):
        method = environ.get("REQUEST_METHOD", "")
        path = environ.get("PATH_INFO") or "/"
        log_path = urllib.parse.quote(path, safe="/")
        captured = []

        def sr(status, headers, exc_info=None):
            captured.append(status)
            return start_response(status, headers, exc_info)

        try:
            result = dispatch(environ, sr)
            status_code = (int(captured[0].split(" ", 1)[0])
                           if captured else 500)
        except Exception:
            exc = sys.exc_info()[1]
            tb = traceback.extract_tb(sys.exc_info()[2])
            locs = ", ".join("%s:%d" % (f.filename, f.lineno) for f in tb)
            print("500 %s at %s" % (type(exc).__name__, locs), flush=True)
            try:
                result = json_error(sr, 500, "server_error")
            except Exception:
                result = []
            status_code = 500
        print("%s %s %d" % (method, log_path, status_code), flush=True)
        return result

    app.rate_hits = rate_hits
    return app


def _allowed_hosts(port):
    raw = os.environ.get("SYNCEDA_HOSTS")
    if not raw:
        raw = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")
    hosts = [h.strip() for h in raw.split(",") if h.strip()]
    if hosts:
        return hosts, True
    return ["127.0.0.1:%d" % port], False


def waitress_options():
    return {
        "max_request_body_size": MAX_REQUEST_BODY,
        "inbuf_overflow": INBUF_OVERFLOW,
        "outbuf_overflow": OUTBUF_OVERFLOW,
        "ident": "Synceda",
    }


def main(frontend_dir=None):
    raw_port = os.environ.get("PORT")
    try:
        port = int(raw_port) if raw_port else DEFAULT_PORT
    except ValueError:
        print("PORT must be a number.", file=sys.stderr)
        return 1
    hosts, public = _allowed_hosts(port)
    frontend = (Path(frontend_dir) if frontend_dir
                else Path(__file__).resolve().parent / "frontend")
    if not (frontend / "index.html").is_file():
        print("Synceda frontend not found: %s has no index.html."
              % frontend, file=sys.stderr)
        return 1
    app = make_app(frontend, hosts)
    options = waitress_options()
    options["host"] = "0.0.0.0" if public else "127.0.0.1"
    options["port"] = port
    try:
        waitress.serve(app, **options)
    except KeyboardInterrupt:
        return 0
    except OSError as e:
        if e.errno in (errno.EADDRINUSE, errno.EACCES, 10013, 10048):
            print("Port %d is already in use. Close the other program using "
                  "it, then start again." % port)
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
