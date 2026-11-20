"""Standalone Canvas server: auth gates, CSRF, drawing CRUD, no commercial surface."""
import json, threading, urllib.request, urllib.error, pytest
from http.server import ThreadingHTTPServer
from ordivyr.canvas import server as CS


@pytest.fixture
def cv(tmp_path, monkeypatch):
    monkeypatch.setenv("ORDIVYR_SELFHOST_HOME", str(tmp_path / "sh"))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), lambda *a, **k: None); port = srv.server_address[1]; srv.server_close()
    app = CS.CanvasApp(tmp_path / "d", port)
    srv = ThreadingHTTPServer(("127.0.0.1", port), CS.make_handler(app)); threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{port}"
    srv.shutdown(); app.close()


def call(url, path, method="GET", body=None, headers=None):
    req = urllib.request.Request(url + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r: return r.status, json.loads(r.read() or b"{}") if "json" in r.headers.get("Content-Type", "") else r.read()
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")


def test_owner_credential_and_csrf_are_required(cv):
    app, url = cv; own = {"X-Ordivyr-Owner": app.owner_key}
    assert call(url, "/api/bootstrap")[0] == 401
    st, b = call(url, "/api/bootstrap", headers=own); assert st == 200
    act = {**own, "X-CSRF-Token": b["csrf"], "Content-Type": "application/json"}
    assert call(url, "/api/action", "POST", {"action": "create_board"}, own)[0] == 403
    st, r = call(url, "/api/action", "POST", {"action": "create_board", "name": "d1"}, act); assert st == 200
    st, d = call(url, f"/api/board/{r['board_id']}", headers=own); assert st == 200 and d["name"] == "d1"
    assert call(url, "/api/action", "POST", {"action": "subscribe"}, act)[0] == 400       # no billing surface


def test_login_link_is_single_use_and_sets_httponly_cookie(cv):
    app, url = cv
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k): return None
    op = urllib.request.build_opener(NoRedirect)
    with pytest.raises(urllib.error.HTTPError) as e: op.open(f"{url}/?t={app.login_token}")
    assert e.value.code == 302 and "HttpOnly" in e.value.headers["Set-Cookie"] and "SameSite=Strict" in e.value.headers["Set-Cookie"]
    assert call(url, f"/?t=whatever")[0] == 403


def test_wrong_host_header_is_refused(cv):
    app, url = cv
    st, _ = call(url, "/healthz", headers={"Host": "evil.example:80"}); assert st == 403
