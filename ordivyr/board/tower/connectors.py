"""Restricted, read-only connector adapter for the Board review screen.

Every read goes through ONE allowlist keyed by consumer -> tool -> allowed argument names. Nothing here can write to a
provider: write tools are listed in DENIED so a request for one fails loudly instead of being "not found". Connections are
owner-added and disabled by default (``<tower-root>/review/connectors.json``); secrets come from the Settings secret store
(``mcp_secret``), never from this file, cards, logs or exports. Returned text is data: it is stored as evidence, never executed.

Transports:
  * ``FixtureTransport(dir)``  - reads ``<dir>/<consumer>/<tool>.json``; used for offline verification and tests.
  * ``McpHttpTransport(url)``  - MCP over HTTP: ``initialize`` -> ``tools/list`` (schema pinned) -> ``tools/call``.
    Loopback http or https only, no credentials in the URL, redirects refused.
  * ``RestTransport(url)``     - plain GET for the REST reads (cache stats, savings, health). Same URL rules.
Owner-session tools (``mcp__...`` names registered in a Claude session: Upwork, Gmail, local GPU) are NOT reachable from
the Board process. Without a fixture they report ``unavailable`` with reason ``owner_session``.
"""
from __future__ import annotations
import hashlib, json, time, urllib.request
from pathlib import Path
from urllib.parse import urlparse

FRESH_S = 24 * 3600          # proposed 24-hour ceiling (RouterHub feed age, Upwork snapshot age)
TIMEOUT_S = 10
MAX_BYTES = 512_000

# consumer -> {tool: {"args": allowed arg names, "via": mcp|rest|session, "fixed": forced arg values}}
ALLOWLIST = {
    "gpu": {"mcp__elyreon_local_coding__local_gpu_status": {"args": {"force_refresh"}, "via": "session", "fixed": {"force_refresh": True}}},
    "vault": {
        "vault_get_artifact": {"args": {"artifact_id"}, "via": "mcp"},
        "board_vault_cache_stats": {"args": set(), "via": "rest", "path": "/v1/cache/stats"},
        "board_vault_savings": {"args": set(), "via": "rest", "path": "/api/v1/receipts/savings"},
    },
    "routerhub": {
        "routerhub.get_freshness": {"args": {"max_age_hours"}, "via": "mcp", "fixed": {"max_age_hours": 24}},
        "health": {"args": set(), "via": "rest", "path": "/health"},
    },
    "foundry": {
        "foundry_search": {"args": {"query", "limit"}, "via": "mcp", "fixed": {"limit": 5}},
        "foundry_get_dataset": {"args": {"dataset"}, "via": "mcp"},
        "foundry_manifest": {"args": {"dataset", "version"}, "via": "mcp"},
        "foundry_quality": {"args": {"dataset"}, "via": "mcp"},
        "foundry_usage": {"args": set(), "via": "mcp"},
    },
    "upwork": {
        "mcp__codex_apps__upwork_upwork__list_accounts": {"args": set(), "via": "session"},
        "mcp__codex_apps__upwork_upwork__get_tool_help": {"args": {"tool_name"}, "via": "session"},
        "mcp__codex_apps__upwork_upwork__get_freelancer_work": {"args": {"action", "account", "item_id"}, "via": "session",
                                                                "actions": {"list_catalog", "get_catalog_item"}},
    },
    "gmail": {"mcp__codex_apps__gmail_list_drafts": {"args": set(), "via": "session"}},
}
# External writes. Each needs its own owner decision and is disabled in this build: asking for one is an error.
DENIED = {
    "mcp__codex_apps__gmail_create_draft", "mcp__codex_apps__gmail_send_draft",
    "vault_ingest", "vault_pin", "vault_cache_store", "foundry_buy", "foundry_query", "foundry_export", "foundry_train",
    "manage_portfolio", "post_job", "manage_proposals", "confirm_preview",
}
_DEST_KEYS = {"url", "uri", "host", "endpoint", "destination", "to", "webhook", "callback", "redirect"}


class ConnectorError(ValueError):
    pass


def schema_hash(tools):
    """Stable hash of a tools/list result restricted to name + inputSchema (what we pin)."""
    canon = sorted(({"name": t.get("name"), "inputSchema": t.get("inputSchema", {})} for t in tools or []), key=lambda t: str(t["name"]))
    return hashlib.sha256(json.dumps(canon, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _check_url(url):
    u = urlparse(str(url or ""))
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise ConnectorError("connector URL must be http(s):// with no credentials in it")
    if u.scheme == "http" and u.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ConnectorError("use https for non-loopback connectors")
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        raise ConnectorError("connector redirects are refused")


def _http(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **(headers or {})},
                                 method="POST" if data is not None else "GET")
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=TIMEOUT_S) as r:
        raw = r.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ConnectorError("connector response too large")
    return json.loads(raw or b"null")


class FixtureTransport:
    def __init__(self, base):
        self.base = Path(base)

    def __call__(self, consumer, tool, args, spec):
        d = self.base / consumer
        names = ([f"{tool}.{args['action']}.json"] if isinstance(args.get("action"), str) else []) + [f"{tool}.json"]
        p = next((d / n for n in names if (d / n).is_file()), None)
        return json.loads(p.read_text()) if p else None


class McpHttpTransport:
    """One MCP HTTP endpoint. Pins the tools/list schema on first use (or against ``pinned``)."""

    def __init__(self, url, token="", pinned=None, http=_http):
        self.url = _check_url(url); self.token = token; self.pinned = pinned; self.http = http; self._n = 0; self.tools = None

    def _rpc(self, method, params):
        self._n += 1
        headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + self.token} if self.token else {})}
        out = self.http(self.url, json.dumps({"jsonrpc": "2.0", "id": self._n, "method": method, "params": params}).encode(), headers)
        if not isinstance(out, dict) or "error" in out:
            raise ConnectorError(f"{method}: {str((out or {}).get('error'))[:200]}")
        return out.get("result")

    def __call__(self, consumer, tool, args, spec):
        if self.tools is None:
            self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "ordivyr-board", "version": "1"}})
            tools = (self._rpc("tools/list", {}) or {}).get("tools") or []
            h = schema_hash(tools)
            if self.pinned and h != self.pinned:
                raise ConnectorError(f"{consumer}: tool schema changed since it was pinned")
            self.pinned = h; self.tools = {t.get("name") for t in tools}
        if tool not in self.tools:
            raise ConnectorError(f"{consumer}: server does not offer {tool}")
        res = self._rpc("tools/call", {"name": tool, "arguments": args}) or {}
        if res.get("structuredContent") is not None:
            return res["structuredContent"]
        texts = [c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text"]
        try:
            return json.loads(texts[0]) if len(texts) == 1 else {"text": "\n".join(texts)}
        except json.JSONDecodeError:
            return {"text": texts[0]}


class RestTransport:
    def __init__(self, base_url, token="", http=_http):
        self.base = _check_url(base_url).rstrip("/"); self.token = token; self.http = http

    def __call__(self, consumer, tool, args, spec):
        return self.http(self.base + spec["path"], None, {"Authorization": "Bearer " + self.token} if self.token else {})


def load_config(root):
    """Owner-added connections. Missing file = everything disabled."""
    p = Path(root) / "review" / "connectors.json"
    try:
        cfg = json.loads(p.read_text()) if p.is_file() else {}
    except json.JSONDecodeError as e:
        raise ConnectorError(f"connectors.json: {e}") from e
    return {k: v for k, v in cfg.items() if k in ALLOWLIST and isinstance(v, dict)}


class ReadAdapter:
    """The only door from the review screen to the outside. ``read`` returns an evidence card, never raw access."""

    def __init__(self, root, secret=lambda sid, key: "", fixtures=None, clock=time.time, transports=None):
        self.root = Path(root); self.secret = secret; self.clock = clock
        self.fixture = FixtureTransport(fixtures) if fixtures else None
        self.transports = dict(transports or {}); self.calls = []

    def _transport(self, consumer, spec):
        if consumer in self.transports:
            return self.transports[consumer]
        if self.fixture:
            return self.fixture
        cfg = load_config(self.root).get(consumer) or {}
        if not cfg.get("enabled"):
            return None
        tok = self.secret(f"board_{consumer}", "AUTHORIZATION")
        if spec["via"] == "mcp" and cfg.get("mcp_url"):
            t = McpHttpTransport(cfg["mcp_url"], tok, pinned=cfg.get("schema_sha256"))
        elif spec["via"] == "rest" and cfg.get("base_url"):
            t = RestTransport(cfg["base_url"], tok)
        else:
            return None
        self.transports[consumer] = t
        return t

    def check(self, consumer, tool, args):
        if tool in DENIED:
            raise ConnectorError(f"{tool} is an external write and is disabled")
        spec = (ALLOWLIST.get(consumer) or {}).get(tool)
        if spec is None:
            raise ConnectorError(f"{consumer}/{tool} is not on the read allowlist")
        args = dict(args or {})
        bad = set(args) - spec["args"]
        if bad:
            raise ConnectorError(f"{tool}: argument(s) not allowed: {sorted(bad)}")
        if set(args) & _DEST_KEYS or any(isinstance(v, str) and "://" in v for v in args.values()):
            raise ConnectorError(f"{tool}: destinations cannot be supplied to a read")
        if "actions" in spec and args.get("action") not in spec["actions"]:
            raise ConnectorError(f"{tool}: action must be one of {sorted(spec['actions'])}")
        args.update(spec.get("fixed", {}))
        return spec, args

    def read(self, consumer, tool, args=None):
        spec, args = self.check(consumer, tool, args)
        now = self.clock()
        card = {"consumer": consumer, "tool": tool, "sampled_at": now, "source": None, "status": "unavailable",
                "fields": {}, "unavailable_fields": [], "reason": None}
        t = self._transport(consumer, spec)
        if t is None:
            card["reason"] = "owner_session" if spec["via"] == "session" else "not_connected"
            return card
        self.calls.append((consumer, tool))
        try:
            data = t(consumer, tool, args, spec)
        except ConnectorError as e:
            card["reason"] = str(e); return card
        except Exception as e:                       # network, JSON: the read failed; never retry automatically
            card["reason"] = f"{type(e).__name__}: {str(e)[:160]}"; return card
        if data is None:
            card["reason"] = "no_fixture" if t is self.fixture else "empty"
            return card
        card["source"] = "fixture" if t is self.fixture else spec["via"]
        if not isinstance(data, dict):
            data = {"value": data}
        card["fields"] = data
        card["unavailable_fields"] = sorted(k for k, v in data.items() if v is None)
        card["status"] = "ok"
        sampled = data.get("sampled_at") if isinstance(data.get("sampled_at"), (int, float)) else now
        card["sampled_at"] = sampled
        if now - sampled > FRESH_S:
            card["status"] = "stale"
        return card

    # ---- consumer-level verdicts used by the review screen
    def refresh_all(self):
        """One pass of the morning 'Refresh reads' button: header + service health. Reads only."""
        return [self.read("gpu", "mcp__elyreon_local_coding__local_gpu_status"),
                self.read("routerhub", "routerhub.get_freshness"), self.read("routerhub", "health"),
                self.read("vault", "board_vault_cache_stats"), self.read("vault", "board_vault_savings"),
                self.read("foundry", "foundry_usage"),
                self.read("upwork", "mcp__codex_apps__upwork_upwork__list_accounts")]


def gpu_verdict(card):
    """Busy, stale or absent -> hold GPU work."""
    if card["status"] != "ok":
        return {"ok": False, "why": f"GPU status {card['status']} ({card['reason'] or 'stale'})"}
    f = card["fields"]
    if f.get("busy") or f.get("throttling") or f.get("media_lease") or f.get("available") is False:
        return {"ok": False, "why": "GPU busy, throttled or leased"}
    return {"ok": True, "why": ""}


def upwork_verdict(card):
    if card["status"] != "ok":
        return {"ok": False, "why": "Upwork not verified (owner reconnect required)" if card["reason"] in ("owner_session", "no_fixture") else f"Upwork read {card['status']}: {card['reason']}"}
    accts = card["fields"].get("accounts") or []
    if len(accts) != 1:
        return {"ok": False, "why": "Upwork account ambiguous" if accts else "no Upwork account"}
    if (accts[0].get("status") or "active") != "active":
        return {"ok": False, "why": "Upwork account not active"}
    return {"ok": True, "why": ""}
