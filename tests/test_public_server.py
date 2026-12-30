"""Tests for public_server.py (Phase 8A)."""
import io
import json
import os
import socket
import tempfile
import threading
import urllib.parse
from pathlib import Path

import pytest

import analyze_request
import engine_bridge
import public_server
import waitress
from analyze_request import MAX_UPLOAD_BYTES
from fit_builder import build_fit, square_wave

LOCAL_HOST = "127.0.0.1:8766"
PLAN_T = {"kind": "time", "reps": 15, "target": 60, "rest": 60}


@pytest.fixture
def frontend(tmp_path):
    root = tmp_path / "frontend"
    for d in ("css", "js", "assets/img", "tools", "docs", ".hidden"):
        (root / d).mkdir(parents=True)
    (root / "index.html").write_text("<html>synceda-app</html>",
                                     encoding="ascii")
    (root / "css" / "app.css").write_text("body { color: red; }",
                                          encoding="ascii")
    (root / "js" / "app.js").write_text("console.log(1);", encoding="ascii")
    (root / "assets" / "img" / "logo.svg").write_text("<svg></svg>",
                                                      encoding="ascii")
    (root / "assets" / "data.json").write_text('{"a": 1}', encoding="ascii")
    (root / "tools" / "check.html").write_text("<html>tool</html>",
                                               encoding="ascii")
    (root / "README.md").write_text("readme", encoding="ascii")
    (root / "docs" / "guide.txt").write_text("docs", encoding="ascii")
    (root / ".hidden" / "secret.txt").write_text("secret", encoding="ascii")
    (root / "css" / ".secret.css").write_text("hidden", encoding="ascii")
    return root


@pytest.fixture
def app(frontend):
    return public_server.make_app(frontend, [LOCAL_HOST])


def call(app, method="GET", target="/", host=LOCAL_HOST, headers=None,
         body=b"", extra_environ=None):
    """Invoke the WSGI app directly, like waitress would."""
    path, _, query = target.partition("?")
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": urllib.parse.unquote(path),
        "REQUEST_URI": target,
        "QUERY_STRING": query,
        "SERVER_NAME": "127.0.0.1",
        "SERVER_PORT": "8766",
        "wsgi.input": io.BytesIO(body),
        "wsgi.errors": io.StringIO(),
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.multithread": True,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
    }
    if host is not None:
        environ["HTTP_HOST"] = host
    for key, value in (headers or {}).items():
        name = key.upper().replace("-", "_")
        if name in ("CONTENT_TYPE", "CONTENT_LENGTH"):
            environ[name] = value
        else:
            environ["HTTP_" + name] = value
    for key, value in (extra_environ or {}).items():
        environ[key] = value
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = headers

    result = app(environ, start_response)
    data = b"".join(result)
    if hasattr(result, "close"):
        result.close()
    status = int(captured["status"].split(" ", 1)[0])
    header_map = {k.lower(): v for k, v in captured["headers"]}
    hop_by_hop = {"connection", "keep-alive", "proxy-authenticate",
                  "proxy-authorization", "te", "trailer",
                  "transfer-encoding", "upgrade"}
    assert not hop_by_hop & set(header_map), (
        "app returned a hop-by-hop header: %s" % header_map)
    return status, header_map, data


def fit_bytes(tmp_path, name="workout.fit", n=1800):
    return Path(build_fit(tmp_path / name, n, speed=square_wave(),
                          hr=150)).read_bytes()


# --- allowed hosts ---------------------------------------------------------

def test_local_host_allowed(app):
    status, _, body = call(app, "GET", "/", host=LOCAL_HOST)
    assert status == 200
    assert b"synceda-app" in body


def test_host_case_insensitive(frontend):
    a = public_server.make_app(frontend, ["Example.COM:8443"])
    status, _, body = call(a, "GET", "/", host="example.com:8443")
    assert status == 200
    assert b"synceda-app" in body


def test_refused_host_get(app):
    status, headers, body = call(app, "GET", "/", host="example.com")
    assert status == 403
    assert headers["content-type"] == "text/plain"
    assert body == ("Open Synceda at http://127.0.0.1:8766/").encode()


def test_refused_host_post(app):
    status, _, _ = call(app, "POST", "/api/analyze", host="evil.example",
                        headers={"X-Synceda-Plan": "{}"}, body=b"x")
    assert status == 403


def test_missing_host(app):
    status, _, body = call(app, "GET", "/", host=None)
    assert status == 403
    assert body == b"Open Synceda at http://127.0.0.1:8766/"


def test_public_forbidden_text():
    a = public_server.make_app(".", ["app.example.com", "other.example.com"])
    status, headers, body = call(a, "GET", "/", host="nope.example.com")
    assert status == 403
    assert body == b"Open Synceda at https://app.example.com/"


def test_allowed_hosts_from_env(monkeypatch):
    monkeypatch.delenv("SYNCEDA_HOSTS", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_HOSTNAME", raising=False)
    assert public_server._allowed_hosts(8766) == (["127.0.0.1:8766"], False)
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "app.onrender.com")
    assert public_server._allowed_hosts(8766) == (
        ["app.onrender.com"], True)
    monkeypatch.setenv("SYNCEDA_HOSTS", "a.example.com, b.example.com")
    assert public_server._allowed_hosts(8766) == (
        ["a.example.com", "b.example.com"], True)


# --- listen address and port -----------------------------------------------

def _run_main_captured(monkeypatch, tmp_path, env=None, frontend_dir=None):
    served = {}

    def fake_serve(app, **kw):
        served.update(kw)
        served["app"] = app

    monkeypatch.setattr(public_server.waitress, "serve", fake_serve)
    for key in ("PORT", "SYNCEDA_HOSTS", "RENDER_EXTERNAL_HOSTNAME"):
        monkeypatch.delenv(key, raising=False)
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    rc = public_server.main(frontend_dir=frontend_dir)
    return rc, served


def test_main_missing_frontend_does_not_serve(monkeypatch, tmp_path):
    missing = tmp_path / "does-not-exist"
    rc, served = _run_main_captured(monkeypatch, tmp_path,
                                    frontend_dir=missing)
    assert rc == 1
    assert "app" not in served


def test_main_local_listen(monkeypatch, tmp_path, frontend):
    rc, served = _run_main_captured(monkeypatch, tmp_path,
                                    frontend_dir=frontend)
    assert rc == 0
    assert served["host"] == "127.0.0.1"
    assert served["port"] == 8766


def test_main_public_listen(monkeypatch, tmp_path, frontend):
    rc, served = _run_main_captured(
        monkeypatch, tmp_path, env={"SYNCEDA_HOSTS": "app.example.com"},
        frontend_dir=frontend)
    assert rc == 0
    assert served["host"] == "0.0.0.0"
    assert served["port"] == 8766


def test_main_port_env(monkeypatch, tmp_path, frontend):
    rc, served = _run_main_captured(
        monkeypatch, tmp_path, env={"PORT": "9999"}, frontend_dir=frontend)
    assert rc == 0
    assert served["port"] == 9999


def test_main_missing_frontend(monkeypatch, tmp_path, capsys):
    missing = tmp_path / "does-not-exist"
    rc, _ = _run_main_captured(monkeypatch, tmp_path,
                               frontend_dir=missing)
    assert rc == 1
    captured = capsys.readouterr()
    assert "index.html" in (captured.out + captured.err)


def test_main_frontend_without_index(monkeypatch, tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    rc, _ = _run_main_captured(monkeypatch, tmp_path, frontend_dir=empty)
    assert rc == 1
    captured = capsys.readouterr()
    assert "index.html" in (captured.out + captured.err)


# --- static files ----------------------------------------------------------

def test_index(app):
    status, headers, body = call(app, "GET", "/")
    assert status == 200
    assert headers["content-type"] == "text/html"
    assert headers["cache-control"] == "no-store"
    assert b"synceda-app" in body


def test_index_ignores_query_string(app):
    status, _, body = call(app, "GET", "/?foo=bar")
    assert status == 200
    assert b"synceda-app" in body


@pytest.mark.parametrize("path,ctype", [
    ("/css/app.css", "text/css"),
    ("/js/app.js", "text/javascript"),
    ("/assets/img/logo.svg", "image/svg+xml"),
    ("/assets/data.json", "application/json"),
])
def test_allowed_files(app, path, ctype):
    status, headers, body = call(app, "GET", path)
    assert status == 200
    assert headers["content-type"] == ctype
    assert headers["cache-control"] == "no-store"
    assert body


def test_head(app):
    status, headers, body = call(app, "HEAD", "/")
    assert status == 200
    assert body == b""
    assert int(headers["content-length"]) > 0


@pytest.mark.parametrize("path", [
    "/index.html",
    "/tools/check.html",
    "/tools/",
    "/README.md",
    "/docs/guide.txt",
    "/frontend/.git",
    "/.hidden/secret.txt",
    "/css/.secret.css",
    "/css/",
    "/css",
    "/assets",
    "/css/../README.md",
    "/css/..%2fREADME.md",
    "/css/%2e%2e/README.md",
    "/%2e%2e/index.html",
    "/css\\app.css",
    "/css/%5capp.css",
    "/css/%255capp.css",
    "/nope/file.txt",
    "/css/nope.css",
])
def test_blocked_paths(app, path):
    status, _, _ = call(app, "GET", path)
    assert status == 404


def test_post_to_static_path_404(app):
    status, _, _ = call(app, "POST", "/css/app.css", body=b"x")
    assert status == 404


def test_other_post_path_404(app):
    status, _, _ = call(app, "POST", "/api/other", body=b"x")
    assert status == 404


def test_other_methods_501(app):
    for method in ("PUT", "DELETE", "OPTIONS", "PATCH"):
        status, _, _ = call(app, method, "/")
        assert status == 501


def test_no_cors_headers(app):
    for method, target, kwargs in (
            ("GET", "/", {}),
            ("POST", "/api/analyze",
             {"headers": {"X-Synceda-Plan": "{}"}, "body": b"x"})):
        _, headers, _ = call(app, method, target, **kwargs)
        lowered = {k.lower() for k in headers}
        assert not any(k.startswith("access-control-") for k in lowered)


# --- analyze endpoint -------------------------------------------------------

def analyze_call(app, data, plan_text, **kwargs):
    headers = {"X-Synceda-Plan": plan_text,
               "Content-Length": str(len(data))}
    headers.update(kwargs.pop("headers", {}))
    return call(app, "POST", "/api/analyze", body=data, headers=headers,
                **kwargs)


def test_analyze_ok_matches_engine(app, tmp_path):
    data = fit_bytes(tmp_path)
    plan_text = json.dumps(PLAN_T)
    status, headers, body = analyze_call(app, data, plan_text)
    assert status == 200
    assert headers["content-type"] == "application/json"
    assert body == analyze_request.analyze_request(data, plan_text).encode()
    assert json.loads(body)["status"] == "ok"


def test_analyze_unreadable_still_200(app):
    plan_text = json.dumps(PLAN_T)
    status, _, body = analyze_call(app, b"not a fit file" * 20, plan_text)
    assert status == 200
    assert json.loads(body)["status"] == "unreadable"


def test_analyze_plan_error_still_200(app, tmp_path):
    data = fit_bytes(tmp_path)
    status, _, body = analyze_call(app, data, "this is not json")
    assert status == 200
    assert json.loads(body)["status"] == "planError"


def test_analyze_missing_plan(app):
    status, _, body = call(app, "POST", "/api/analyze", body=b"data")
    assert status == 400
    assert json.loads(body) == {"error": "missing_plan"}


def test_analyze_missing_content_length(app):
    status, _, body = call(app, "POST", "/api/analyze",
                           headers={"X-Synceda-Plan": "{}"}, body=b"data")
    assert status == 411
    assert json.loads(body) == {"error": "length_required"}


@pytest.mark.parametrize("bad_len", ["abc", "-1", "1.5"])
def test_analyze_bad_content_length(app, bad_len):
    status, _, body = call(app, "POST", "/api/analyze",
                           headers={"X-Synceda-Plan": "{}",
                                    "Content-Length": bad_len},
                           body=b"data")
    assert status == 400
    assert json.loads(body) == {"error": "bad_request"}


def test_analyze_body_shorter_than_declared(app):
    status, _, body = call(app, "POST", "/api/analyze",
                           headers={"X-Synceda-Plan": "{}",
                                    "Content-Length": "100"},
                           body=b"x" * 10)
    assert status == 400
    assert json.loads(body) == {"error": "bad_request"}


def test_analyze_too_large(app):
    status, _, body = call(app, "POST", "/api/analyze",
                           headers={"X-Synceda-Plan": "{}",
                                    "Content-Length": str(MAX_UPLOAD_BYTES + 1)},
                           body=b"y" * 1000)
    assert status == 413
    assert json.loads(body) == {"error": "too_large"}


def test_analyze_server_error(app, monkeypatch):
    def boom(path, plan):
        raise RuntimeError("secret-boom-message")

    monkeypatch.setattr(engine_bridge, "analyze", boom)
    status, _, body = analyze_call(app, b"data", "{}")
    assert status == 500
    assert json.loads(body) == {"error": "server_error"}


# --- temporary file lifecycle -----------------------------------------------

def _mkstemp_spy(monkeypatch):
    created = []
    real = tempfile.mkstemp

    def spy(*args, **kwargs):
        fd, path = real(*args, **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", spy)
    return created


def test_temp_file_gone_after_success(app, tmp_path, monkeypatch):
    created = _mkstemp_spy(monkeypatch)
    data = fit_bytes(tmp_path)
    status, _, _ = analyze_call(app, data, json.dumps(PLAN_T))
    assert status == 200
    assert created
    assert all(not os.path.exists(p) for p in created)


def test_temp_file_gone_after_crash(app, monkeypatch):
    created = _mkstemp_spy(monkeypatch)

    def boom(path, plan):
        raise RuntimeError("secret-boom-message")

    monkeypatch.setattr(engine_bridge, "analyze", boom)
    status, _, _ = analyze_call(app, b"data", "{}")
    assert status == 500
    assert created
    assert all(not os.path.exists(p) for p in created)


# --- logging -----------------------------------------------------------------

def test_logs_hold_no_plan_query_or_file_bytes(app, tmp_path, capsys):
    secret_plan = json.dumps(dict(PLAN_T, marker="PLAN-SECRET-123"))
    data = fit_bytes(tmp_path)
    analyze_call(app, data, secret_plan)
    call(app, "GET", "/css/app.css?query-SECRET-456")
    out = capsys.readouterr().out
    assert "PLAN-SECRET-123" not in out
    assert "query-SECRET-456" not in out
    assert "/api/analyze" in out
    assert "/css/app.css" in out


def test_log_line_format(app, capsys):
    call(app, "GET", "/js/app.js?x=1")
    out = capsys.readouterr().out
    lines = [l for l in out.splitlines() if l.strip()]
    assert lines[-1] == "GET /js/app.js 200"


def test_crash_log_has_no_error_message(app, monkeypatch, capsys):
    def boom(path, plan):
        raise ValueError("secret-error-message-789")

    monkeypatch.setattr(engine_bridge, "analyze", boom)
    status, _, _ = analyze_call(app, b"data", "{}")
    assert status == 500
    out = capsys.readouterr().out
    assert "secret-error-message-789" not in out
    assert "ValueError" in out
    assert ".py:" in out


def test_log_path_percent_encoded(app, capsys):
    call(app, "GET", "/css/%0a%0dsecret")
    out = capsys.readouterr().out
    lines = [l for l in out.splitlines() if l.strip()]
    assert lines[-1] == "GET /css/%0A%0Dsecret 404"


# --- waitress settings --------------------------------------------------------

def test_waitress_settings():
    opts = public_server.waitress_options()
    assert opts["max_request_body_size"] == MAX_UPLOAD_BYTES + 1024 * 1024
    assert opts["inbuf_overflow"] > opts["max_request_body_size"]
    assert opts["outbuf_overflow"] >= 10 * 1024 * 1024
    assert opts["ident"] == "Synceda"


# --- real waitress server ------------------------------------------------------

@pytest.fixture
def live(frontend):
    """A real Waitress server on a free port; yields (port, allowed_host)."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    host = "127.0.0.1:%d" % port
    app = public_server.make_app(frontend, [host])
    options = public_server.waitress_options()
    options.update({"host": "127.0.0.1", "port": port})
    server = waitress.create_server(app, **options)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    yield port, host
    server.task_dispatcher.shutdown()
    # Empty the socket map so the asyncore loop exits before any socket is
    # closed; closing a socket the loop is selecting on raises WinError 10038.
    dispatchers = list(server._map.values())
    server._map.clear()
    thread.join(timeout=10)
    for dispatcher in dispatchers:
        dispatcher.close()


def live_request(port, method, path, host, body=None, headers=None):
    """One HTTP request against the live server; returns (status, body)."""
    import http.client
    import time
    last_error = None
    for _ in range(50):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data
        except OSError as e:
            last_error = e
            time.sleep(0.1)
    raise last_error


def live_request_host(port, method, path, host, body=None, headers=None):
    """Like live_request but with an explicit Host header."""
    import http.client
    import time
    last_error = None
    for _ in range(50):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            conn.putrequest(method, path, skip_host=True,
                            skip_accept_encoding=True)
            conn.putheader("Host", host)
            for key, value in (headers or {}).items():
                conn.putheader(key, value)
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data
        except OSError as e:
            last_error = e
            time.sleep(0.1)
    raise last_error


def _no_warnings(capsys):
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "Traceback" not in combined
    assert "WARNING" not in combined
    assert "AssertionError" not in combined


def test_waitress_smoke(live):
    port, host = live
    status, body = live_request(port, "GET", "/", host)
    assert status == 200
    assert b"synceda-app" in body


def test_live_wrong_host_get(live, capsys):
    port, host = live
    status, body = live_request_host(port, "GET", "/", "evil.example.com")
    assert status == 403
    assert body == ("Open Synceda at http://%s/" % host).encode()
    _no_warnings(capsys)


def test_live_wrong_host_post(live, capsys):
    port, host = live
    status, body = live_request_host(
        port, "POST", "/api/analyze", "evil.example.com", body=b"x",
        headers={"X-Synceda-Plan": "{}"})
    assert status == 403
    assert body == ("Open Synceda at http://%s/" % host).encode()
    _no_warnings(capsys)


def test_live_missing_plan(live, capsys):
    port, host = live
    status, body = live_request(port, "POST", "/api/analyze", host,
                                body=b"data")
    assert status == 400
    assert json.loads(body) == {"error": "missing_plan"}
    _no_warnings(capsys)


def test_live_too_large(live, capsys):
    port, host = live
    status, body = live_request_host(
        port, "POST", "/api/analyze", host,
        body=b"y" * (MAX_UPLOAD_BYTES + 1),
        headers={"X-Synceda-Plan": "{}"})
    assert status == 413
    assert json.loads(body) == {"error": "too_large"}
    _no_warnings(capsys)


def test_live_engine_crash(live, monkeypatch, capsys):
    port, host = live

    def boom(path, plan):
        raise RuntimeError("live-secret-message")

    monkeypatch.setattr(engine_bridge, "analyze", boom)
    status, body = live_request(port, "POST", "/api/analyze", host,
                                body=b"data",
                                headers={"X-Synceda-Plan": "{}"})
    assert status == 500
    assert json.loads(body) == {"error": "server_error"}
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "live-secret-message" not in combined
    assert "Traceback" not in combined
    assert "WARNING" not in combined


def test_live_head(live, capsys):
    port, host = live
    status, body = live_request_host(port, "HEAD", "/", host)
    assert status == 200
    assert body == b""
    _no_warnings(capsys)


# --- rate limit (Phase 8A) -----------------------------------------------------

RATE_ADDR = "203.0.113.10"


def _engine_spy(monkeypatch):
    calls = []
    monkeypatch.setattr(engine_bridge, "analyze",
                        lambda path, plan: calls.append(path) or {})
    return calls


def _analyze_at(app, addr, headers=None):
    environ = {"REMOTE_ADDR": addr} if addr is not None else None
    hdrs = {"X-Synceda-Plan": "{}"}
    hdrs.update(headers or {})
    return analyze_call(app, b"x", "{}", headers=hdrs,
                        extra_environ=environ)


def test_rate_limit_21st_refused(app, monkeypatch):
    calls = _engine_spy(monkeypatch)
    for _ in range(public_server.RATE_LIMIT):
        status, _, _ = _analyze_at(app, RATE_ADDR)
        assert status == 200
    status, _, body = _analyze_at(app, RATE_ADDR)
    assert status == 429
    assert json.loads(body) == {"error": "too_many"}
    assert len(calls) == public_server.RATE_LIMIT


def test_rate_limit_window_expires(app, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(public_server, "_now", lambda: now[0])
    calls = _engine_spy(monkeypatch)
    for _ in range(public_server.RATE_LIMIT):
        assert _analyze_at(app, RATE_ADDR)[0] == 200
    assert _analyze_at(app, RATE_ADDR)[0] == 429
    now[0] += public_server.RATE_WINDOW_SECONDS + 1
    assert _analyze_at(app, RATE_ADDR)[0] == 200
    assert len(calls) == public_server.RATE_LIMIT + 1


def test_rate_limit_addresses_counted_separately(app, monkeypatch):
    _engine_spy(monkeypatch)
    for _ in range(public_server.RATE_LIMIT):
        assert _analyze_at(app, "10.0.0.1")[0] == 200
    assert _analyze_at(app, "10.0.0.1")[0] == 429
    assert _analyze_at(app, "10.0.0.2")[0] == 200


def test_rate_limit_rejected_requests_not_counted(app, monkeypatch):
    calls = _engine_spy(monkeypatch)
    for _ in range(public_server.RATE_LIMIT + 5):
        call(app, "POST", "/api/analyze", body=b"x",
             headers={"Content-Length": "1"},
             extra_environ={"REMOTE_ADDR": RATE_ADDR})
        _analyze_at(app, RATE_ADDR,
                    headers={"Content-Length": str(MAX_UPLOAD_BYTES + 1)})
    for _ in range(public_server.RATE_LIMIT):
        assert _analyze_at(app, RATE_ADDR)[0] == 200
    assert _analyze_at(app, RATE_ADDR)[0] == 429
    assert len(calls) == public_server.RATE_LIMIT


def test_rate_limit_xff_ignored_without_render(app, monkeypatch):
    monkeypatch.delenv("RENDER_EXTERNAL_HOSTNAME", raising=False)
    _engine_spy(monkeypatch)
    for i in range(public_server.RATE_LIMIT):
        status, _, _ = _analyze_at(
            app, RATE_ADDR,
            headers={"X-Forwarded-For": "198.51.100.%d" % i,
                     "True-Client-IP": "198.51.100.%d" % i})
        assert status == 200
    status, _, _ = _analyze_at(
        app, RATE_ADDR,
        headers={"X-Forwarded-For": "203.0.113.99",
                 "True-Client-IP": "203.0.113.99"})
    assert status == 429


def test_rate_limit_cf_ip_used_on_render(app, monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "app.onrender.com")
    _engine_spy(monkeypatch)
    for i in range(public_server.RATE_LIMIT):
        status, _, _ = _analyze_at(
            app, "10.0.0.%d" % i,
            headers={"CF-Connecting-IP": "192.0.2.7",
                     "X-Forwarded-For": "198.51.100.%d" % i})
        assert status == 200
    status, _, _ = _analyze_at(
        app, "10.9.9.9",
        headers={"CF-Connecting-IP": "192.0.2.7",
                 "X-Forwarded-For": "203.0.113.99"})
    assert status == 429
    status, _, _ = _analyze_at(
        app, "10.9.9.9",
        headers={"CF-Connecting-IP": "not-an-ip"})
    assert status == 200


def test_rate_limit_address_not_logged(app, monkeypatch, capsys):
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "app.onrender.com")
    _engine_spy(monkeypatch)
    _analyze_at(app, "203.0.113.55",
                headers={"CF-Connecting-IP": "192.0.2.55"})
    out = capsys.readouterr().out
    assert "203.0.113.55" not in out
    assert "192.0.2.55" not in out


def test_live_rate_limit_429(live, monkeypatch):
    port, host = live
    monkeypatch.setattr(engine_bridge, "analyze", lambda path, plan: {})
    for _ in range(public_server.RATE_LIMIT):
        status, _ = live_request(port, "POST", "/api/analyze", host,
                                 body=b"x",
                                 headers={"X-Synceda-Plan": "{}"})
        assert status == 200
    status, body = live_request(port, "POST", "/api/analyze", host,
                                body=b"x",
                                headers={"X-Synceda-Plan": "{}"})
    assert status == 429
    assert json.loads(body) == {"error": "too_many"}


def test_live_just_over_5mb_413(live, capsys):
    port, host = live
    status, body = live_request_host(
        port, "POST", "/api/analyze", host,
        body=b"y" * (MAX_UPLOAD_BYTES + 1),
        headers={"X-Synceda-Plan": "{}"})
    assert status == 413
    assert json.loads(body) == {"error": "too_large"}
    _no_warnings(capsys)


def test_rate_limit_sweep_removes_expired_addresses(app, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(public_server, "_now", lambda: now[0])
    _engine_spy(monkeypatch)
    assert _analyze_at(app, "10.0.0.1")[0] == 200
    assert "10.0.0.1" in app.rate_hits
    now[0] += public_server.RATE_WINDOW_SECONDS + 1
    assert _analyze_at(app, "10.0.0.2")[0] == 200
    assert "10.0.0.1" not in app.rate_hits
    assert "10.0.0.2" in app.rate_hits
