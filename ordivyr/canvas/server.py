"""Standalone ORDIVYR Canvas server (stdlib only).

Serves the drawing UI and the local control API on 127.0.0.1. Security model:
* Host header must be loopback:<port> (DNS-rebinding guard); Origin must match on POST.
* Every /api/* call needs the owner credential (header, or the HttpOnly SameSite=Strict cookie set by the one-time login URL printed at startup).
* Every mutation also needs the per-process CSRF token from /api/bootstrap.
* The owner key is a 0600 file in the data directory; it is never put in argv, env or a URL that outlives its first use.
Nothing here talks to a hosted service, a payment provider or a license server.
"""
from __future__ import annotations
import argparse, hmac, json, mimetypes, os, secrets, sys, threading, time, traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from .. import core
from .store import Store

STATIC = Path(__file__).resolve().parent / "static"
OWNER_FILE = "owner.key"
COOKIE = "ordivyr_owner"
MAX_BODY = 4_000_000


def load_owner_key(home: Path) -> str:
    p = Path(home) / OWNER_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f: f.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass
    os.chmod(p, 0o600)
    key = p.read_text().strip()
    if len(key) < 32:
        p.unlink(); return load_owner_key(home)
    return key


def _eq(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


INDEX = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ORDIVYR Canvas</title><link rel="icon" href="/static/brand/ordivyr-board.png" type="image/png"><link rel="stylesheet" href="/static/app.css"><link rel="stylesheet" href="/static/theme.css"></head>
<body data-theme="chalk">
<header id="top"><div class="brand"><img src="/static/brand/ordivyr-board.png" alt="ORDIVYR logo" width="36" height="36" style="vertical-align:middle;border-radius:6px"> ORDIVYR <b>Canvas</b></div>
<select id="boardSel" title="Drawing"></select><button id="newBoard">+ Drawing</button><button id="tplBtn">Templates</button><button id="tidy">Tidy</button><button id="themeBtn">Whiteboard</button>
<span class="sp"></span><span id="runInfo" class="pill">idle</span><button id="save">Save</button><button id="approve" hidden>Approve</button><button id="play">Play</button><button id="apply" hidden>Apply changes</button><button id="stop" hidden>Stop</button><button id="validate">Validate</button><button id="export">Export</button><button id="import">Import</button></header>
<div id="hint">Click empty canvas to add an agent, drag a box's dot to draw a line, double-click a box to configure.</div>
<main><div id="stage"><svg id="svg" xmlns="http://www.w3.org/2000/svg"><g id="world"><g id="under"></g><g id="depts"></g><g id="edges"></g><g id="nodes"></g><g id="over"></g><g id="tmp"></g></g></svg>
<div id="selbar" hidden><span id="selCount"></span> <button id="group">Group</button> <button id="ungroup">Ungroup</button> <button id="delSel">Delete</button></div>
<div id="pens"></div><div id="edgepop" hidden></div><div id="toast"></div></div><aside id="panel" hidden></aside></main>
<dialog id="dlg"></dialog>
<script src="/static/draw.js"></script><script src="/static/app.js"></script><script src="/static/selfhost.js"></script>
</body></html>
"""


class CanvasApp:
    def __init__(self, home: Path, port: int):
        self.home = Path(home); self.home.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.home / "canvas.db")
        self.port = port
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.owner_key = load_owner_key(self.home)
        self.csrf = secrets.token_urlsafe(32)
        self.boot = secrets.token_hex(6)
        self.login_token = secrets.token_urlsafe(24); self.login_expires = time.time() + 600
        self._selfhost = None; self._lock = threading.Lock()
        self.settings = {"mode": "standard", "default_model": core.DEFAULT_MODEL, "mcp": [], "new_agent_limits": {}, "selfhost": True}

    # ------------------------------------------------------------ selfhost backend (models, engines, gateway, agents, drawing runs)
    def selfhost(self):
        from ..selfhost import api as SHA
        with self._lock:
            if self._selfhost is None:
                self._selfhost = SHA.SelfHost(home=self.home / "selfhost", **SHA.gpu_policy())
            return self._selfhost

    def close(self):
        if self._selfhost is not None: self._selfhost.close()

    def workers(self):
        return {"det.01": {"id": "det.01", "kind": "deterministic", "capabilities": ["simulated"], "paid": False, "label": "det.01 (deterministic) - no cost"}}

    def templates(self):
        t = {k: dict(v) for k, v in core.builtin_templates().items()}
        t.update(self.store.templates()); return t

    def bootstrap(self):
        return {"csrf": self.csrf, "workers": self.workers(), "default_model": core.DEFAULT_MODEL,
                "templates": [{"key": k, "title": v["title"], "description": v.get("description", ""), "user": bool(v.get("user")), "agents": len(v["board"]["agents"])} for k, v in self.templates().items()],
                "teams": [], "boards": self.store.list_boards(), "settings": self.settings, "services": []}

    # ------------------------------------------------------------ actions (POST /api/action)
    def act(self, body):
        a = body.get("action"); S = self.store
        if not isinstance(a, str): raise ValueError("action required")
        if a.startswith("canvas_"):
            import hashlib
            sh = self.selfhost(); bid = body["board_id"]; drawing = S.get_board(bid)
            if not drawing: raise ValueError("Unknown drawing")
            if a == "canvas_status": return {"run": sh.canvas_runs.latest(bid)}
            if a == "canvas_results": return sh.canvas_runs.step_results(body["run_id"], bid, body["step_id"], body.get("after", 0))
            if a == "canvas_file": return sh.canvas_runs.result_file(body["run_id"], bid, body["step_id"], body["path"], body.get("identity"))
            if a == "canvas_resume": return sh.canvas_runs.resume(body["run_id"], bid)
            if a == "canvas_cancel": return sh.canvas_runs.cancel(body["run_id"], bid)
            if a not in ("canvas_preview", "canvas_run"): raise ValueError("Unknown canvas action")
            if drawing["version"] != body.get("version"): raise ValueError("Drawing changed; save and preview again")
            plan = sh.canvas_plan(drawing, body.get("mission"), body.get("mode", "hybrid"), body.get("budget_usd", 1))
            plan["identity"] = hashlib.sha256(json.dumps({"plan": plan, "agents": [g for g in sh.agents.list() if g["id"] in {s["agent"] for s in plan["board"]["steps"]}],
                                                           "endpoints": [{k: v for k, v in e.items() if not k.startswith("spent_")} for e in sh.gw.endpoints()]}, sort_keys=True).encode()).hexdigest()
            if a == "canvas_preview": return plan
            if body.get("identity") != plan["identity"]: raise ValueError("Setup changed; check the setup again before running")
            return sh.canvas_runs.start(plan["board"], body["run_id"])
        if a.startswith("selfhost_"): return self.selfhost().act(a, body)
        if a == "settings_update": return {"settings": self.settings}
        if a == "create_board": return {"board_id": S.create_board(core.new_board(str(body.get("name") or "Untitled drawing")[:80]))}
        if a == "save_board":
            return {"version": S.save_board(body["board_id"], body["board"], int(body["version"]))}
        if a == "import": return {"board_id": S.create_board(core.import_board(body.get("document"), self.workers()))}
        if a == "from_template":
            t = self.templates().get(body.get("key"))
            if not t: raise ValueError("unknown template")
            doc = core.instantiate(t["board"]); doc["name"] = body.get("name") or t["title"]; return {"board_id": S.create_board(doc)}
        if a == "validate": return core.validate(body["board"], self.workers(), lambda w: False)
        if a == "save_template":
            b = S.get_board(body["board_id"])
            if not b: raise ValueError("unknown board")
            doc = core.export_board(b, body.get("agent_ids")); key = "user-" + secrets.token_hex(4)
            S.save_template(key, str(body.get("title") or b["name"])[:80], str(body.get("description") or "")[:600], doc); return {"key": key}
        if a == "insert_template":
            t = self.templates().get(body["key"]); b = S.get_board(body["board_id"])
            if not t or not b: raise ValueError("unknown template or board")
            sub = core.instantiate(t["board"], dx=int(body.get("x", 0)), dy=int(body.get("y", 0)))
            b["agents"] += sub["agents"]; b["edges"] += sub["edges"]; b["departments"] += sub["departments"]
            b["events"] = sorted(set(b.get("events") or []) | set(sub.get("events") or []))
            return {"version": S.save_board(body["board_id"], b, b["version"])}
        if a == "delete_template": S.delete_template(str(body["key"])); return {}
        if a == "delete_board": S.delete_board(body["board_id"]); return {}
        raise ValueError(f"action '{a}' is not available in the standalone Canvas")


def make_handler(app: CanvasApp):
    class H(BaseHTTPRequestHandler):
        server_version = "OrdivyrCanvas/1"
        def log_message(self, *a): pass

        def _send(self, code, payload, ctype="application/json", extra=None):
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            for k, v in (extra or {}).items(): self.send_header(k, v)
            self.end_headers(); self.wfile.write(data)

        def _cookie(self):
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE: return v
            return ""

        def _gate(self, path):
            if self.headers.get("Host") not in app.hosts: self._send(403, {"error": "bad host"}); return False
            if path.startswith("/api/"):
                if not (_eq(app.owner_key, self.headers.get("X-Ordivyr-Owner", "")) or _eq(app.owner_key, self._cookie())):
                    self._send(401, {"error": "owner credential required"}); return False
            return True

        def do_GET(self):
            u = urlparse(self.path); p = u.path
            if not self._gate(p): return
            try:
                if p == "/healthz": return self._send(200, {"ok": True, "boot": app.boot})
                if p in ("/", "/index.html"):
                    q = dict(parse_qsl(u.query)); t = q.get("t")
                    if t:
                        if time.time() < app.login_expires and _eq(app.login_token, t):
                            app.login_token = secrets.token_urlsafe(24)      # single use
                            return self._send(302, b"", "text/plain", {"Location": "/", "Set-Cookie": f"{COOKIE}={app.owner_key}; HttpOnly; SameSite=Strict; Path=/"})
                        return self._send(403, {"error": "login link expired or already used; restart the canvas for a new one"})
                    return self._send(200, INDEX.encode(), "text/html; charset=utf-8")
                if p.startswith("/static/"):
                    f = (STATIC / p[len("/static/"):]).resolve()
                    if STATIC.resolve() in f.parents and f.is_file(): return self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")
                    return self._send(404, {"error": "not found"})
                if p == "/api/bootstrap": return self._send(200, app.bootstrap())
                if p.startswith("/api/selfhost/"):
                    code, out = app.selfhost().get(p[len("/api/selfhost/"):].strip("/").split("/"), dict(parse_qsl(u.query))); return self._send(code, out)
                parts = p.strip("/").split("/")
                if parts[:2] == ["api", "board"] and len(parts) == 3:
                    b = app.store.get_board(parts[2]); return self._send(200 if b else 404, b or {"error": "unknown board"})
                if parts[:2] == ["api", "live"] and len(parts) == 3:        # canvas runs report through canvas_status; there is no Floor run here
                    return self._send(200, {"run": None, "agents": {}, "edges": {}, "departments": {}, "limit_trips": []})
                if parts[:2] == ["api", "export"] and len(parts) == 3:
                    b = app.store.get_board(parts[2])
                    return self._send(200 if b else 404, core.export_board(b) if b else {"error": "unknown board"})
                return self._send(404, {"error": "not found"})
            except ValueError as e: return self._send(400, {"error": str(e)})
            except Exception as e:
                traceback.print_exc(); return self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_POST(self):
            p = urlparse(self.path).path
            if not self._gate(p): return
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{h}" for h in app.hosts}: return self._send(403, {"error": "bad origin"})
            if p != "/api/action": return self._send(404, {"error": "not found"})
            if not _eq(app.csrf, self.headers.get("X-CSRF-Token", "")): return self._send(403, {"error": "bad csrf token"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n > MAX_BODY: return self._send(413, {"error": "too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict): raise ValueError("JSON object required")
                return self._send(200, app.act(body))
            except (ValueError, KeyError, json.JSONDecodeError) as e:
                return self._send(400, {"error": f"missing field {e}" if isinstance(e, KeyError) else str(e)})
            except Exception as e:
                traceback.print_exc(); return self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_PUT(self): return self._send(405, {"error": "method not allowed"})
        do_DELETE = do_PUT
    return H


def canvas_main(argv=None):
    ap = argparse.ArgumentParser(prog="ordivyr-canvas", description="Standalone ORDIVYR drawing canvas (local, loopback only).")
    ap.add_argument("--port", type=int, default=8840)
    ap.add_argument("--data", default=os.environ.get("ORDIVYR_CANVAS_HOME") or str(Path.home() / ".local/state/ordivyr-canvas"))
    a = ap.parse_args(argv)
    app = CanvasApp(Path(a.data), a.port)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(app)); srv.daemon_threads = True
    print(f"ORDIVYR Canvas on http://127.0.0.1:{a.port}  (data: {app.home})\nOpen once (valid 10 min): http://127.0.0.1:{a.port}/?t={app.login_token}", flush=True)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally: app.close(); srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(canvas_main())
