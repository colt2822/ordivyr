"""Board one-stop review: workspace pin, read-only connectors, draft-first approvals, Pause, restart and restore.
Everything runs on a disposable root with an offline provider double (fixtures); no network, no live credentials."""
import hashlib, json, shutil, sqlite3, pytest
from pathlib import Path
from ordivyr.board.tower.api import TowerAPI, seed_starter, CANONICAL_ROOMS, VIEWS
from ordivyr.board.tower.connectors import (ReadAdapter, ConnectorError, McpHttpTransport, RestTransport, DENIED, ALLOWLIST,
                                         schema_hash, gpu_verdict)
from ordivyr.board.tower import review as R

REPO = Path(__file__).resolve().parents[1] / "board/tower"
UP = "mcp__codex_apps__upwork_upwork__"
T0 = 1_800_000_000.0 + 3600        # an hour into a UTC day


class Clock:
    def __init__(self): self.t = T0
    def __call__(self): return self.t


def write_fixtures(fx, now, items=(), accounts=None, item=None):
    up = fx / "upwork"; up.mkdir(parents=True, exist_ok=True)
    (up / f"{UP}list_accounts.json").write_text(json.dumps(
        {"accounts": accounts if accounts is not None else [{"alias": "main", "id": "acct-998877", "status": "active"}], "sampled_at": now}))
    (up / f"{UP}get_freelancer_work.list_catalog.json").write_text(json.dumps({"items": list(items), "sampled_at": now}))
    if item is not None:
        (up / f"{UP}get_freelancer_work.get_catalog_item.json").write_text(json.dumps({"item": item, "sampled_at": now}))
    g = fx / "gpu"; g.mkdir(exist_ok=True)
    (g / "mcp__elyreon_local_coding__local_gpu_status.json").write_text(json.dumps({"busy": False, "vram_free_mb": 9000, "sampled_at": now}))


def package(**kw):
    p = {"title": "n8n workflow repair in 48 hours", "category": "Automation > Workflow",
         "tiers": [{"name": "Starter", "price": 150, "currency": "USD", "delivery_days": 2, "revisions": 1}],
         "scope": "Diagnose and repair one broken n8n workflow with a written report.",
         "requirements": ["Export of the workflow JSON"], "faq": [{"q": "Hosted?", "a": "Either"}],
         "gallery": [{"sha256": "a" * 64, "rights_ok": True}], "rights": {"owner_confirmed": True}}
    p.update(kw); return p


def stage_body(**kw):
    b = {"kind": "project_catalog", "payload": package(), "target": {"provider": "upwork", "surface": "project_catalog", "account_alias": "main"},
         "evidence": [{"source": "factory", "ref": "floor-factory/line/out/product/000001.json"}], "cost": {"paid_calls": 0, "usd": 0}}
    b.update(kw); return b


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.delenv("ORDIVYR_TOWER_ROOT", raising=False); monkeypatch.delenv("ORDIVYR_TOWER_EXPECT_SHA256", raising=False)
    root, fx, clock = tmp_path / "tower", tmp_path / "fixtures", Clock()
    seed_starter(root, REPO)
    write_fixtures(fx, clock())
    def make():
        return TowerAPI(root, starter=REPO, adapter=ReadAdapter(root, fixtures=fx, clock=clock), clock=clock)
    api = make()
    code, ws = api.handle("POST", "/api/tower/workspace/pin", {"registry_sha256": api.workspace()["registry_sha256"]})
    assert code == 200 and ws["edits_enabled"]
    class W: pass
    w = W(); w.root, w.fx, w.clock, w.api, w.make = root, fx, clock, api, make
    return w


def approve(api, draft_id):
    code, d = api.handle("GET", f"/api/tower/review/{draft_id}")
    assert code == 200
    code, c = api.handle("POST", f"/api/tower/review/{draft_id}/consent", {"revision": d["revision"], "digest": d["digest"]})
    assert code == 200, c
    return d, c, api.handle("POST", f"/api/tower/review/{draft_id}/decide",
                            {"decision": "approve_package", "revision": d["revision"], "digest": d["digest"], "nonce": c["nonce"]})


def tree_hash(root):
    h = hashlib.sha256()
    for p in sorted(Path(root).rglob("*")):
        h.update(str(p.relative_to(root)).encode())
        if p.is_file(): h.update(p.read_bytes())
    return h.hexdigest()


# ---- 1. workspace pin
def test_workspace_identity_and_views(world):
    code, t = world.api.handle("GET", "/api/tower")
    ws = t["workspace"]
    assert code == 200 and ws["ok"] and ws["matches_starter"] and set(CANONICAL_ROOMS) <= set(ws["rooms"])
    assert ws["root"] == str(world.root.resolve()) and ws["source"] == "settings" and ws["build"]["commit"]
    assert [v["id"] for v in t["views"]] == ["today", "rd", "factory", "outreach", "models"]
    mapped = {r for v in VIEWS for r in v["rooms"]} | set(t["utility_rooms"])
    assert mapped == set(CANONICAL_ROOMS)            # seven identities, all reachable, none dropped


def test_stage_refused_until_pinned_and_after_registry_drift(tmp_path, monkeypatch):
    monkeypatch.delenv("ORDIVYR_TOWER_EXPECT_SHA256", raising=False)
    root = tmp_path / "t"; seed_starter(root, REPO); fx = tmp_path / "fx"; write_fixtures(fx, T0)
    api = TowerAPI(root, starter=REPO, adapter=ReadAdapter(root, fixtures=fx, clock=lambda: T0), clock=lambda: T0)
    code, r = api.handle("POST", "/api/tower/review/stage", stage_body())
    assert code == 409 and "not pinned" in r["error"]
    assert api.handle("POST", "/api/tower/workspace/pin", {"registry_sha256": "0" * 64})[0] == 400
    api.handle("POST", "/api/tower/workspace/pin", {"registry_sha256": api.workspace()["registry_sha256"]})
    assert api.handle("POST", "/api/tower/review/stage", stage_body())[0] == 201
    api.handle("POST", "/api/tower/floors", {"id": "floor-x", "rooms": [{"id": "x"}]})
    code, r = api.handle("POST", "/api/tower/review/stage", stage_body())
    assert code == 409 and "changed since it was pinned" in r["error"]


def test_duplicate_room_identity_blocks(world):
    world.api.handle("POST", "/api/tower/floors", {"id": "floor-copy", "rooms": [{"id": "lab"}]})
    ws = world.api.workspace()
    assert not ws["ok"] and "floor-copy/lab" in ws["duplicates"] and "floor-rd/lab" in ws["duplicates"]


def test_env_pin_mismatch_blocks(world, monkeypatch):
    monkeypatch.setenv("ORDIVYR_TOWER_EXPECT_SHA256", "f" * 64)
    assert not world.api.workspace_ok()["ok"]


def test_view_reads_produce_zero_writes(world):
    world.api.handle("GET", "/api/tower")       # warm any lazy init
    before = tree_hash(world.root)
    for _ in range(3):
        world.api.handle("GET", "/api/tower"); world.api.handle("GET", "/api/tower/workspace")
        for r in CANONICAL_ROOMS[:-1]:
            f, rid = r.split("/"); world.api.handle("GET", f"/api/rooms/{f}/{rid}/board")
    assert tree_hash(world.root) == before


# ---- 2. read-only connectors
def test_allowlist_denies_writes_unknown_tools_and_destinations(tmp_path):
    a = ReadAdapter(tmp_path)
    for tool in ("mcp__codex_apps__gmail_send_draft", "mcp__codex_apps__gmail_create_draft", "post_job", "confirm_preview"):
        with pytest.raises(ConnectorError, match="external write"): a.read("gmail", tool)
    with pytest.raises(ConnectorError, match="allowlist"): a.read("vault", "vault_ingest_everything")
    with pytest.raises(ConnectorError, match="not allowed"): a.read("foundry", "foundry_get_dataset", {"dataset": "x", "export": True})
    with pytest.raises(ConnectorError, match="action"): a.read("upwork", UP + "get_freelancer_work", {"action": "update_catalog"})
    with pytest.raises(ConnectorError, match="destination"): a.read("vault", "vault_get_artifact", {"artifact_id": "https://evil.example/x"})
    assert not DENIED & {t for c in ALLOWLIST.values() for t in c}


def test_unconnected_reads_are_unavailable_not_errors(tmp_path):
    a = ReadAdapter(tmp_path)
    c = a.read("upwork", UP + "list_accounts")
    assert c["status"] == "unavailable" and c["reason"] == "owner_session" and a.calls == []
    assert a.read("routerhub", "health")["reason"] == "not_connected"
    assert not gpu_verdict(a.read("gpu", "mcp__elyreon_local_coding__local_gpu_status"))["ok"]


def test_fixed_args_and_stale_cards(tmp_path):
    seen = {}
    def t(consumer, tool, args, spec): seen.update(args); return {"age_hours": 1, "sampled_at": 0}
    a = ReadAdapter(tmp_path, transports={"routerhub": t}, clock=lambda: R.FRESH_S + 10)
    c = a.read("routerhub", "routerhub.get_freshness", {"max_age_hours": 9999})
    assert seen == {"max_age_hours": 24} and c["status"] == "stale"


def test_mcp_transport_pins_schema_and_url_rules():
    tools = [{"name": "foundry_usage", "inputSchema": {"type": "object"}}]
    calls = []
    def http(url, data, headers):
        msg = json.loads(data); calls.append(msg["method"])
        if msg["method"] == "tools/list": return {"result": {"tools": tools}}
        if msg["method"] == "tools/call": return {"result": {"structuredContent": {"credits": 0}}}
        return {"result": {}}
    t = McpHttpTransport("http://127.0.0.1:9/mcp", pinned=schema_hash(tools), http=http)
    assert t("foundry", "foundry_usage", {}, {}) == {"credits": 0} and calls == ["initialize", "tools/list", "tools/call"]
    with pytest.raises(ConnectorError, match="does not offer"): t("foundry", "foundry_buy", {}, {})
    bad = McpHttpTransport("http://127.0.0.1:9/mcp", pinned="0" * 64, http=http)
    with pytest.raises(ConnectorError, match="schema changed"): bad("foundry", "foundry_usage", {}, {})
    for url in ("http://example.com/mcp", "https://u:p@example.com/mcp", "ftp://127.0.0.1/x"):
        with pytest.raises(ConnectorError): McpHttpTransport(url)
    with pytest.raises(ConnectorError): RestTransport("http://10.0.0.5")


def test_connectors_config_is_disabled_by_default(tmp_path):
    (tmp_path / "review").mkdir()
    (tmp_path / "review" / "connectors.json").write_text(json.dumps({"routerhub": {"enabled": False, "base_url": "http://127.0.0.1:1"}}))
    assert ReadAdapter(tmp_path).read("routerhub", "health")["reason"] == "not_connected"


# ---- 3. staging
def test_stage_eligible_with_reproducible_digest_and_diff(world):
    code, r = world.api.handle("POST", "/api/tower/review/stage", stage_body())
    assert code == 201 and r["state"] == "eligible" and r["revision"] == 1 and r["draft_id"].startswith("local-")
    assert r["provider_draft_id"] is None and r["preview_id"] is None and r["receipt_id"] is None
    assert r["payload_sha256"] == R.sha(package())
    d = world.api.handle("GET", f"/api/tower/review/{r['draft_id']}")[1]
    assert d["digest"] == r["digest"] and d["eligible"] and d["provider_writes"] is False
    assert {"field": "tiers.0.price", "op": "add", "before": None, "after": 150} in d["diff"]
    assert d["target"]["account_alias"] == "main"
    assert world.api.review.adapter.calls and all(t not in DENIED for _, t in world.api.review.adapter.calls)


def test_update_existing_listing_shows_changes_and_removals(world):
    write_fixtures(world.fx, world.clock(), item={"id": "cat-42", "revision": "r7", "title": "n8n workflow repair", "category": "Automation > Workflow",
                                                  "addon": "Rush delivery", "tiers": [{"name": "Starter", "price": 120, "currency": "USD", "delivery_days": 3, "revisions": 1}]})
    r = world.api.handle("POST", "/api/tower/review/stage", stage_body(listing_id="cat-42"))[1]
    assert r["state"] == "eligible"
    d = world.api.handle("GET", f"/api/tower/review/{r['draft_id']}")[1]
    ops = {(x["field"], x["op"]) for x in d["diff"]}
    assert ("addon", "remove") in ops and ("tiers.0.price", "change") in ops and ("title", "change") in ops
    assert d["source"]["provider_revision"] == "r7"


@pytest.mark.parametrize("mut,reason", [
    (lambda b: b["payload"].update(scope="short"), "scope"),
    (lambda b: b["payload"]["tiers"][0].update(price=True), "price"),
    (lambda b: b["payload"].update(faq=[{"q": "key?", "a": "api_key=abcd1234efgh5678"}]), "secret"),
    (lambda b: b["payload"].update(rights={"owner_confirmed": False}), "rights"),
    (lambda b: b["payload"]["gallery"][0].update(rights_ok=False), "rights"),
    (lambda b: b.update(evidence=[]), "evidence"),
    (lambda b: b.update(cost={"paid_calls": 1}), "paid"),
    (lambda b: b["target"].update(surface="portfolio"), "destination"),
])
def test_stage_holds_with_one_reason(world, mut, reason):
    b = stage_body(); mut(b)
    r = world.api.handle("POST", "/api/tower/review/stage", b)[1]
    assert r["state"] == "held" and reason in r["hold_reason"]


def test_stage_rejects_extra_target_keys(world):
    b = stage_body(); b["target"]["webhook"] = "https://x"
    assert world.api.handle("POST", "/api/tower/review/stage", b)[0] == 400


def test_disconnected_upwork_is_unverified_and_held(world):
    shutil.rmtree(world.fx / "upwork")
    r = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]
    assert r["state"] == "held" and r["hold_reason"].startswith("unverified") and r["provider_draft_id"] is None


def test_ambiguous_account_and_alias_mismatch_hold(world):
    write_fixtures(world.fx, world.clock(), accounts=[{"alias": "a"}, {"alias": "b"}])
    assert "ambiguous" in world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["hold_reason"]
    write_fixtures(world.fx, world.clock(), accounts=[{"alias": "other", "status": "active"}])
    assert "does not match" in world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["hold_reason"]


def test_similar_title_held_for_duplicate_review(world):
    write_fixtures(world.fx, world.clock(), items=[{"id": "c1", "title": "n8n Workflow Repair in 48 hours!"}])
    r = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]
    assert r["state"] == "held" and "similar" in r["hold_reason"]


# ---- 4. decisions
def test_approve_once_then_duplicate_click_conflicts(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    d, c, (code, out) = approve(world.api, did)
    assert code == 200 and out["state"] == "approved" and out["effect"] == "export_unlocked" and out["package"] == package()
    assert out["provider_writes"] is False and "published" not in json.dumps(out).lower()
    again = world.api.handle("POST", f"/api/tower/review/{did}/decide",
                             {"decision": "approve_package", "revision": d["revision"], "digest": d["digest"], "nonce": c["nonce"]})
    assert again[0] == 409
    assert world.api.handle("POST", f"/api/tower/review/{did}/consent", {"revision": d["revision"], "digest": d["digest"]})[0] == 409
    with sqlite3.connect(world.root / "review" / "ledger.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 1


def test_edit_invalidates_consent_and_stale_revision(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    d = world.api.handle("GET", f"/api/tower/review/{did}")[1]
    c = world.api.handle("POST", f"/api/tower/review/{did}/consent", {"revision": 1, "digest": d["digest"]})[1]
    r2 = world.api.handle("POST", "/api/tower/review/stage", stage_body(draft_id=did, payload=package(scope="Repair one broken n8n workflow and document every change.")))[1]
    assert r2["revision"] == 2 and r2["digest"] != d["digest"]
    code, out = world.api.handle("POST", f"/api/tower/review/{did}/decide",
                                 {"decision": "approve_package", "revision": 1, "digest": d["digest"], "nonce": c["nonce"]})
    assert code == 409 and "stale" in out["error"]
    code, out = world.api.handle("POST", f"/api/tower/review/{did}/decide",
                                 {"decision": "approve_package", "revision": 2, "digest": r2["digest"], "nonce": c["nonce"]})
    assert code == 409 and "consent" in out["error"]
    assert approve(world.api, did)[2][0] == 200


def test_expired_consent_and_wrong_digest(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    d = world.api.handle("GET", f"/api/tower/review/{did}")[1]
    assert world.api.handle("POST", f"/api/tower/review/{did}/consent", {"revision": 1, "digest": "x"})[0] == 409
    c = world.api.handle("POST", f"/api/tower/review/{did}/consent", {"revision": 1, "digest": d["digest"]})[1]
    world.clock.t += R.CONSENT_TTL_S + 1
    code, out = world.api.handle("POST", f"/api/tower/review/{did}/decide",
                                 {"decision": "approve_package", "revision": 1, "digest": d["digest"], "nonce": c["nonce"]})
    assert code == 409 and "expired" in out["error"]


def test_no_generic_execute_and_unoffered_verbs(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    d = world.api.handle("GET", f"/api/tower/review/{did}")[1]
    assert world.api.handle("POST", f"/api/tower/review/{did}/decide", {"decision": "execute", "revision": 1})[0] == 403
    assert world.api.handle("POST", f"/api/tower/review/{did}/consent", {"revision": 1, "digest": d["digest"], "verb": "submit_revision"})[0] == 403
    assert world.api.handle("POST", f"/api/tower/review/{did}/execute", {})[0] == 404


def test_hold_and_reject(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    assert world.api.handle("POST", f"/api/tower/review/{did}/decide", {"decision": "hold", "reason": "check rights"})[1]["state"] == "held"
    today = world.api.handle("GET", "/api/tower/review")[1]
    assert today["priority"] is None and today["held"][0]["reason"] == "check rights"
    assert world.api.handle("POST", f"/api/tower/review/{did}/decide", {"decision": "reject", "revision": 1})[1]["state"] == "rejected"
    assert world.api.handle("POST", f"/api/tower/review/{did}/decide", {"decision": "hold"})[0] == 409


def test_one_decision_per_day(world):
    a = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    b = world.api.handle("POST", "/api/tower/review/stage", stage_body(payload=package(title="Make.com scenario repair")))[1]["draft_id"]
    assert approve(world.api, a)[2][0] == 200
    assert approve(world.api, b)[2][0] == 429
    world.clock.t += 86400
    write_fixtures(world.fx, world.clock())
    world.api.handle("POST", "/api/tower/review/stage", stage_body(draft_id=b, payload=package(title="Make.com scenario repair")))
    assert approve(world.api, b)[2][0] == 200


def test_stale_source_blocks_approval(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    d = world.api.handle("GET", f"/api/tower/review/{did}")[1]
    c = world.api.handle("POST", f"/api/tower/review/{did}/consent", {"revision": 1, "digest": d["digest"]})[1]
    world.clock.t += R.FRESH_S + 60
    assert world.api.handle("GET", f"/api/tower/review/{did}")[1]["state"] == "held"
    code, out = world.api.handle("POST", f"/api/tower/review/{did}/decide",
                                 {"decision": "approve_package", "revision": 1, "digest": d["digest"], "nonce": c["nonce"]})
    assert code == 409


# ---- 5. pause, receipts, restart, restore
def test_pause_blocks_staging_and_dispatch_and_revokes(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    d = world.api.handle("GET", f"/api/tower/review/{did}")[1]
    c = world.api.handle("POST", f"/api/tower/review/{did}/consent", {"revision": 1, "digest": d["digest"]})[1]
    assert world.api.handle("POST", "/api/tower/review/pause", {"paused": True})[1]["revoked_consents"] == 1
    assert world.api.handle("POST", "/api/tower/review/stage", stage_body())[0] == 423
    assert world.api.handle("POST", f"/api/tower/review/{did}/decide",
                            {"decision": "approve_package", "revision": 1, "digest": d["digest"], "nonce": c["nonce"]})[0] == 423
    assert world.api.handle("POST", f"/api/tower/review/{did}/consent", {"revision": 1, "digest": d["digest"]})[0] == 423
    assert world.api.handle("GET", "/api/tower/review")[1]["paused"] is True
    world.api.handle("POST", "/api/tower/review/pause", {"paused": False})
    code, out = world.api.handle("POST", f"/api/tower/review/{did}/decide",
                                 {"decision": "approve_package", "revision": 1, "digest": d["digest"], "nonce": c["nonce"]})
    assert code == 409                     # revoked consent stays revoked after resume
    assert approve(world.api, did)[2][0] == 200
    assert world.api.handle("POST", "/api/tower/review/pause", {"paused": "yes"})[0] == 400


def test_receipts_never_claim_live(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    key = approve(world.api, did)[2][1]["effect_key"]
    assert world.api.handle("POST", f"/api/tower/review/{did}/receipt", {"effect_key": key, "outcome": "published"})[0] == 400
    assert world.api.handle("POST", f"/api/tower/review/{did}/receipt", {"effect_key": key, "outcome": "provider_draft_saved"})[1]["state"] == "manual_reconciliation_hold"
    world.api.handle("POST", f"/api/tower/review/{did}/receipt", {"effect_key": key, "outcome": "provider_draft_saved", "provider_ref": "upw-draft-77"})
    d = world.api.handle("GET", f"/api/tower/review/{did}")[1]
    assert d["provider_draft_id"] == "upw-draft-77" and d["receipt_id"] is None
    r = world.api.handle("POST", f"/api/tower/review/{did}/receipt", {"effect_key": key, "outcome": "submitted", "provider_ref": "upw-77"})[1]
    assert r["state"] == "submitted" and r["receipt_id"].startswith("rcpt-")


def test_restart_keeps_records_and_never_replays(world):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    d, c, _ = approve(world.api, did)
    events_before = world.api.handle("GET", "/api/tower/review/events")[1]["items"]
    fresh = world.make()
    assert fresh.handle("GET", f"/api/tower/review/{did}")[1]["state"] == "approved"
    assert fresh.handle("POST", f"/api/tower/review/{did}/decide",
                        {"decision": "approve_package", "revision": 1, "digest": d["digest"], "nonce": c["nonce"]})[0] == 409
    assert fresh.handle("GET", "/api/tower/review/events")[1]["items"] == events_before
    with sqlite3.connect(world.root / "review" / "ledger.sqlite3") as db:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"): db.execute("UPDATE events SET kind='x'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"): db.execute("DELETE FROM events")
        with pytest.raises(sqlite3.DatabaseError, match="immutable"): db.execute("UPDATE drafts SET title='x'")


def test_crash_after_claim_becomes_unknown(world):
    world.api.handle("GET", "/api/tower/review")
    with sqlite3.connect(world.root / "review" / "ledger.sqlite3") as db:
        db.execute("INSERT INTO effects(effect_key, draft_id, revision, verb, state, created_at) VALUES('k','d',1,'approve_package','claimed',0)")
    today = world.make().handle("GET", "/api/tower/review")[1]
    assert {"effect_key": "k", "draft_id": "d", "state": "unknown"} in today["pending_reconciliation"]


def test_restore_rehearsal_on_copy(world, tmp_path):
    did = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]["draft_id"]
    approve(world.api, did)
    copy = tmp_path / "restore"
    shutil.copytree(world.root, copy)
    api2 = TowerAPI(copy, starter=REPO, adapter=ReadAdapter(copy, fixtures=world.fx, clock=world.clock), clock=world.clock)
    assert api2.handle("GET", "/api/tower")[1]["floors"] == world.api.handle("GET", "/api/tower")[1]["floors"]
    assert api2.handle("GET", f"/api/tower/review/{did}")[1]["state"] == "approved"
    assert api2.workspace_ok()["ok"]
    assert not list(world.root.glob("floors/**/ledger.sqlite3"))       # ledger lives outside room exports


def test_refresh_reads_are_reads_only(world):
    cards = world.api.handle("POST", "/api/tower/review/refresh", {})[1]["cards"]
    assert {c["consumer"] for c in cards} >= {"gpu", "routerhub", "vault", "foundry", "upwork"}
    assert next(c for c in cards if c["consumer"] == "gpu")["status"] == "ok"
    assert all(t not in DENIED for _, t in world.api.review.adapter.calls)
    today = world.api.handle("GET", "/api/tower/review")[1]
    assert today["evidence"]["refreshed_at"] == world.clock() and today["limits"]["paid_calls"] == 0


# ---- 7. Stage once: one bounded pass over frozen queue files, then exit
def enqueue(root, n, **kw):
    q = root / "review" / "queue"; q.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (q / f"{i:03d}.json").write_text(json.dumps(stage_body(payload=package(title=f"Distinct offer number {i} for zapier {i}"), **kw)))
    return q


def test_stage_once_caps_at_three_and_parks_results(world):
    import threading
    q = enqueue(world.root, 5)
    (q / "000.json").write_text("{not json")
    threads = threading.active_count()
    code, r = world.api.handle("POST", "/api/tower/review/stage-once", {})
    assert code == 200 and len(r["results"]) == 3 and r["left_in_queue"] == 2 and r["stopped"] is None
    assert r["results"][0]["state"] == "failed" and "error" in r["results"][0]
    assert [x["state"] for x in r["results"][1:]] == ["eligible", "eligible"]
    assert sorted(f.name for f in (q / "staged").iterdir()) == ["001.json", "002.json"]
    assert [f.name for f in (q / "failed").iterdir()] == ["000.json"]
    assert threading.active_count() == threads              # no timer, watcher or worker left running
    # one pass per day; the rest waits for the next close
    assert world.api.handle("POST", "/api/tower/review/stage-once", {})[0] == 429
    today = world.api.handle("GET", "/api/tower/review")[1]
    assert today["stage_once"] == {"queued": 2, "ran_today": True, "cap": 3}
    kinds = [e["kind"] for e in world.api.review.events()]
    assert kinds.count("stage_once_start") == 1 and kinds.count("stage_once_end") == 1
    world.clock.t += 86400
    code, r = world.api.handle("POST", "/api/tower/review/stage-once", {})
    assert code == 200 and len(r["results"]) == 2 and r["left_in_queue"] == 0


def test_stage_once_blocked_by_pause_and_unpinned_workspace(world):
    enqueue(world.root, 1)
    world.api.handle("POST", "/api/tower/review/pause", {"paused": True})
    assert world.api.handle("POST", "/api/tower/review/stage-once", {})[0] == 423
    world.api.handle("POST", "/api/tower/review/pause", {"paused": False})
    reg = world.root / "tower.json"; reg.write_text(reg.read_text().replace('"name"', '"name" ', 1))
    assert world.api.handle("POST", "/api/tower/review/stage-once", {})[0] == 409
    assert len(world.api.review.queue()) == 1                # nothing consumed by a refused pass


def test_stage_once_stops_at_budget(world):
    enqueue(world.root, 3)
    real = world.api.review.stage
    def slow(body):
        out = real(body); world.clock.t += R.STAGE_ONCE_BUDGET_S + 1; return out
    world.api.review.stage = slow
    code, r = world.api.handle("POST", "/api/tower/review/stage-once", {})
    assert code == 200 and len(r["results"]) == 1 and r["stopped"] == "15-minute budget used" and r["left_in_queue"] == 2


def test_stage_once_never_continues_an_existing_draft(world):
    d = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]
    q = world.root / "review" / "queue"; q.mkdir(parents=True)
    (q / "a.json").write_text(json.dumps(stage_body(draft_id=d["draft_id"], payload=package(title="Another separate zapier rescue offer"))))
    r = world.api.handle("POST", "/api/tower/review/stage-once", {})[1]
    assert r["results"][0]["draft_id"] != d["draft_id"] and r["results"][0]["revision"] == 1


def test_stage_once_ignores_symlinks(world, tmp_path):
    outside = tmp_path / "secret.json"; outside.write_text(json.dumps(stage_body()))
    q = world.root / "review" / "queue"; q.mkdir(parents=True); (q / "link.json").symlink_to(outside)
    assert world.api.review.queue() == []
    assert world.api.handle("POST", "/api/tower/review/stage-once", {})[1]["results"] == []


# ---- 8. synthetic dry run, end to end (plan step 3): snapshot -> local ID -> approval -> mock provider draft -> read-back -> receipt
def test_synthetic_listing_dry_run_end_to_end(world):
    calls_before = list(world.api.review.adapter.calls)
    st = world.api.handle("POST", "/api/tower/review/stage", stage_body())[1]
    assert st["state"] == "eligible" and st["draft_id"].startswith("local-") and st["provider_draft_id"] is None
    _, _, (code, ap) = approve(world.api, st["draft_id"])
    assert code == 200 and ap["effect"] == "export_unlocked"
    key = ap["effect_key"]
    # read-back before any provider ID exists is refused, never guessed
    assert world.api.handle("POST", f"/api/tower/review/{st['draft_id']}/readback", {"effect_key": key})[0] == 409
    # owner enters the package in Upwork by hand; the mock provider now holds that draft
    mock_id = "upw-draft-5501"
    write_fixtures(world.fx, world.clock(), item={"id": mock_id, "revision": "r1", **ap["package"]})
    rc = world.api.handle("POST", f"/api/tower/review/{st['draft_id']}/receipt",
                          {"effect_key": key, "outcome": "provider_draft_saved", "provider_ref": mock_id})[1]
    assert rc["state"] == "provider_draft_saved" and rc["receipt_id"] is None
    rb = world.api.handle("POST", f"/api/tower/review/{st['draft_id']}/readback", {"effect_key": key})[1]
    assert rb["match"] is True and rb["readback_sha256"] == st["payload_sha256"] and rb["provider_draft_id"] == mock_id
    # a provider-side edit is caught as drift
    write_fixtures(world.fx, world.clock(), item={"id": mock_id, "revision": "r2", **ap["package"], "scope": "changed on Upwork"})
    rb2 = world.api.handle("POST", f"/api/tower/review/{st['draft_id']}/readback", {"effect_key": key})[1]
    assert rb2["match"] is False and [d["field"] for d in rb2["differences"]] == ["scope"]
    sub = world.api.handle("POST", f"/api/tower/review/{st['draft_id']}/receipt",
                           {"effect_key": key, "outcome": "submitted", "provider_ref": mock_id})[1]
    assert sub["state"] == "submitted" and sub["receipt_id"].startswith("rcpt-")
    # every outside touch was an allowlisted read; zero provider writes
    new_calls = world.api.review.adapter.calls[len(calls_before):]
    assert new_calls and all(t not in DENIED for _, t in new_calls)
    # reopen Board: records unchanged, nothing replayed
    snap = world.api.review.events(st["draft_id"])
    api2 = world.make()
    info = api2.handle("GET", f"/api/tower/review/{st['draft_id']}")[1]
    assert info["state"] == "approved" and info["receipt_id"] == sub["receipt_id"] and info["provider_draft_id"] == mock_id
    assert api2.review.events(st["draft_id"]) == snap
    assert [e["kind"] for e in snap] == ["staged", "approve_package", "receipt", "readback", "readback", "receipt"]


# ---- 6. HTTP gate (real handler): owner key, CSRF, Origin
from test_tower import srv   # noqa: E402,F401  (fixture reuse)


def test_http_review_routes_are_gated(srv):
    assert srv("GET", "/api/tower/review", key=False)[0] == 401
    assert srv("POST", "/api/tower/review/pause", {"paused": True}, csrf=False)[0] == 403
    assert srv("POST", "/api/tower/review/pause", {"paused": True}, headers={"Origin": "http://evil.example"})[0] == 403
    code, today = srv("GET", "/api/tower/review")
    assert code == 200 and today["paused"] is False and today["provider_writes"] is False
    code, ws = srv("GET", "/api/tower/workspace")
    assert code == 200 and ws["ok"] and not ws["edits_enabled"]
    assert srv("POST", "/api/tower/review/stage", stage_body())[0] == 409       # not pinned yet
    assert srv("POST", "/api/tower/review/pause", {"paused": True})[1]["paused"] is True
