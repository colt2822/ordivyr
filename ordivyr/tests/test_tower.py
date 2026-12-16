import json, os, stat, pytest
from ordivyr.board.tower import (Tower, Floor, Room, Chute, TowerError, load_tower, save_tower, route_chute,
                              AgyRunner, AgyError, clean_env)

def _tower():
    t = Tower("t")
    t.add_floor(Floor("floor-rd", rooms=[Room("lab", tier="local")],
        inbound=[Chute("feedback", "down", schema={"note": "string"})],
        outbound=[Chute("spec", "up", target="floor-factory/line", schema={"title": "string"})]))
    t.add_floor(Floor("floor-factory", rooms=[Room("line", tier="hybrid")],
        inbound=[Chute("spec", "up", schema={"title": "string"})],
        outbound=[Chute("feedback", "down", target="floor-rd/lab", schema={"note": "string"})]))
    return t

def test_roundtrip_and_uncapped(tmp_path):
    t = _tower()
    for i in range(50): t.add_floor(Floor(f"f{i}", rooms=[Room("r", tier="cloud")]))
    save_tower(t, tmp_path / "tower.json")
    assert len(load_tower(tmp_path / "tower.json").floors) == 52

def test_validation():
    with pytest.raises(TowerError): Room("x", tier="space").validate()
    t = _tower(); t.floors[0].outbound[0].direction = "down"
    with pytest.raises(TowerError): t.validate()
    t = _tower(); t.floors[0].outbound[0].target = "nope/line"
    with pytest.raises(TowerError): t.validate()

def test_route_chute(tmp_path):
    t = _tower()
    p = route_chute(t, tmp_path, "floor-rd", "spec", {"title": "x"})
    assert json.loads(p.read_text()) == {"title": "x"} and "floor-factory/rooms/line/inbox" in str(p)
    with pytest.raises(TowerError): route_chute(t, tmp_path, "floor-rd", "spec", {"title": 3})
    with pytest.raises(TowerError): route_chute(t, tmp_path, "floor-rd", "bogus", {})

def test_clean_env_drops_secrets():
    e = clean_env({"PATH": "/bin", "HOME": "/h", "ANTHROPIC_API_KEY": "s", "GOOGLE_OAUTH_TOKEN": "t"})
    assert e == {"PATH": "/bin", "HOME": "/h"}

def test_agy_runner_argv(tmp_path):
    fake = tmp_path / "agy"
    fake.write_text('#!/bin/sh\necho "$@" "|$PWD|${SECRET_X:-none}"\n'); fake.chmod(0o755)
    r = AgyRunner(str(fake), environ={"PATH": "/bin:/usr/bin", "SECRET_X": "leak"})
    assert r.version().startswith("--version")
    out = r.headless(tmp_path, "do it").stdout
    assert out.startswith("-p do it") and str(tmp_path) in out and out.strip().endswith("|none")
    with pytest.raises(AgyError): r.headless(tmp_path / "missing", "x")
    with pytest.raises(AgyError): r.headless(tmp_path, " ")
    with pytest.raises(AgyError): AgyRunner(binary="").version()


# ---- HTTP endpoints on the real personal Board
import time, urllib.error, urllib.request
from pathlib import Path
from ordivyr.board.service import Board
from ordivyr.board.api import serve


@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.delenv("ORDIVYR_TOWER_ROOT", raising=False)
    board = Board(tmp_path)
    platform = board.principal(board.init_platform())
    owner = board.create_org(platform, "local")["admin_key"]
    board.create_project(board.principal(owner), "main")
    (tmp_path / "admin.token").write_text(owner)
    server = serve(board)
    host = f"127.0.0.1:{server.server_port}"
    app = server.RequestHandlerClass.tower_routes

    def decode(response, stream):
        if stream and response.status == 200:
            assert response.headers.get_content_type() == "text/event-stream"
            return response.read().decode()
        return json.loads(response.read() or b"{}")

    def call(method, path, body=None, csrf=True, key=True, headers=None, stream=False):
        headers = {"Content-Type": "application/json", **(headers or {})}
        if csrf:
            headers["X-Board-Tower"] = "1"
        if key:
            headers.setdefault("Authorization", "Bearer " + owner)
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            f"http://{host}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, decode(response, stream)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, decode(error, False)

    call.app = app
    call.owner = owner
    try:
        yield call
    finally:
        if server:
            server.shutdown()
            server.server_close()



def test_get_tower_starter_descending_levels(srv):
    code, t = srv("GET", "/api/tower")
    assert code == 200 and [f["level"] for f in t["floors"]] == [7, 6, 5, 4, 3, 2, 1]
    assert [f["id"] for f in t["floors"]] == ["floor-automation", "floor-delegate", "floor-foundry", "floor-youtube", "floor-outreach", "floor-factory", "floor-rd"]
    lab = t["floors"][-1]["rooms"][0]
    assert lab["tier"] == "local" and lab["inbox"] == 0
    assert srv("GET", "/api/tower", key=False)[0] == 401

def test_add_floor_and_room_initialises_dirs_and_111_board(srv):
    assert srv("GET", "/api/tower")[0] == 200
    root = srv.app.tower.root
    code, t = srv("POST", "/api/tower/floors", {"id": "floor-ops", "name": "Ops", "rooms": [{"id": "hq", "tier": "cloud"}]})
    assert code == 201 and t["floors"][0]["id"] == "floor-ops" and t["floors"][0]["level"] == 8
    code, _ = srv("POST", "/api/tower/floors/floor-ops/rooms", {"id": "war", "name": "War", "tier": "hybrid"})
    assert code == 201
    for r in ("hq", "war"):
        d = root / "floors/floor-ops/rooms" / r
        assert (d / "inbox").is_dir() and (d / "out").is_dir() and json.loads((d / "room.json").read_text())["id"] == r
        assert json.loads((d / "board.json").read_text()) == {"background": "#111", "strokes": [], "notes": []}
    assert srv("POST", "/api/tower/floors", {"id": "floor-ops"})[0] == 400          # duplicate
    assert srv("POST", "/api/tower/floors", {"id": "Bad Id"})[0] == 400
    assert srv("POST", "/api/tower/floors/floor-ops/rooms", {"id": "x", "tier": "moon"})[0] == 400
    assert srv("POST", "/api/tower/floors/nope/rooms", {"id": "x"})[0] == 400
    assert srv("POST", "/api/tower/floors", {"id": "f9"}, csrf=False)[0] == 403

def test_no_floor_cap_and_reorder(srv):
    for i in range(30): assert srv("POST", "/api/tower/floors", {"id": f"x{i}"})[0] == 201
    assert len(srv("GET", "/api/tower")[1]["floors"]) == 37
    # moving a floor past a chute's target direction is rejected and leaves the tower unchanged
    assert srv("POST", "/api/tower/floors/x0/move", {"at": 0})[0] == 200
    code, _ = srv("POST", "/api/tower/floors/floor-rd/move", {"at": 3})
    assert code == 400
    t = srv("GET", "/api/tower")[1]["floors"]
    assert next(f for f in t if f["id"] == "floor-rd")["level"] == 2 and t[-1]["id"] == "x0"    # x0 moved to the bottom; failed move changed nothing
    assert srv("POST", "/api/tower/floors/x0/move", {"at": 999})[0] == 400

def test_board_roundtrip_atomic_and_forced_dark(srv):
    p = "/api/rooms/floor-rd/lab/board"
    assert srv("GET", p)[1]["background"] == "#111"
    board = {"background": "#fff", "strokes": [{"c": "#eee", "w": 2, "pts": [[1, 2], [3, 4]]}], "notes": [{"x": 5, "y": 6, "text": "hi"}]}
    assert srv("PUT", p, board)[0] == 200
    got = srv("GET", p)[1]
    assert got["background"] == "#111" and got["strokes"] == board["strokes"] and got["notes"] == board["notes"]
    assert not list((srv.app.tower.root / "floors/floor-rd/rooms/lab").glob(".board-*"))
    assert srv("PUT", p, {"strokes": "no", "notes": []})[0] == 400
    assert srv("GET", p)[1]["strokes"] == board["strokes"]                              # bad PUT left it intact
    assert srv("PUT", p, board, csrf=False)[0] == 403
    large = {"strokes": [], "notes": [{"text": "n" * 270_000}]}
    assert srv("PUT", p, large)[0] == 200
    assert srv("GET", p)[1]["notes"] == large["notes"]
    assert srv("GET", "/api/rooms/floor-rd/nope/board")[0] == 400
    assert srv("GET", "/api/rooms/..%2F..%2Fx/lab/board")[0] == 400

def test_route_chute_endpoint_counts(srv):
    code, r = srv("POST", "/api/chutes/spec/route", {"floor_id": "floor-rd", "payload": {"title": "a"}})
    assert code == 200 and r["target"] == "floor-factory/line" and r["inbox"] == 1 and r["out"] == 1
    r = srv("POST", "/api/chutes/spec/route", {"floor_id": "floor-rd", "payload": {"title": "b"}})[1]
    assert r["inbox"] == 2
    t = srv("GET", "/api/tower")[1]
    line = next(rm for f in t["floors"] if f["id"] == "floor-factory" for rm in f["rooms"])
    assert line["inbox"] == 2
    assert srv("POST", "/api/chutes/spec/route", {"floor_id": "floor-rd", "payload": {"title": 1}})[0] == 400
    assert srv("POST", "/api/chutes/bogus/route", {"floor_id": "floor-rd", "payload": {}})[0] == 400

def test_run_agy_endpoint_bounded_and_env_clean(srv, tmp_path, monkeypatch):
    fake = tmp_path / "agy"
    fake.write_text('#!/bin/sh\necho "$@|$PWD|${LEAK:-none}"\n'); fake.chmod(0o755)
    monkeypatch.setenv("LEAK", "secret")
    assert srv("GET", "/api/tower")[0] == 200
    srv.app.tower.runner = AgyRunner(str(fake))
    code, r = srv("POST", "/api/rooms/floor-rd/lab/run-agy", {"task": "do it"})
    assert code == 200 and r["returncode"] == 0
    assert r["stdout"].startswith("-p do it|") and "floors/floor-rd/rooms/lab" in r["stdout"] and r["stdout"].strip().endswith("|none")
    assert srv("POST", "/api/rooms/floor-rd/lab/run-agy", {"task": " "})[0] == 400
    assert srv("POST", "/api/rooms/floor-rd/lab/run-agy", {"task": "x" * 5000})[0] == 400
    assert srv("POST", "/api/rooms/floor-rd/ghost/run-agy", {"task": "x"})[0] == 400
    srv.app.tower.runner = AgyRunner(binary="")
    assert srv("POST", "/api/rooms/floor-rd/lab/run-agy", {"task": "x"})[0] == 502


# ---- envelope chutes (floors 4-6): the HTTP route enforces the versioned contract too
def _env(**kw):
    e = {"contract": "content-brief", "version": 1, "task_id": "t-0123456789ab", "correlation_id": "t-0123456789ab",
         "parent_task_id": None, "produced_by": "floor-outreach", "mock": True,
         "payload": {"channel": "history", "script_id": "hist-s01", "topic": "x"}}
    e.update(kw); return e

def test_http_route_enforces_contract(srv):
    r = lambda p: srv("POST", "/api/chutes/content-brief/route", {"floor_id": "floor-outreach", "payload": p})
    assert r(_env(mock=False))[0] == 400
    assert r({**_env(), "extra": 1})[0] == 400
    assert r(_env(payload={}))[0] == 400
    assert r(_env(produced_by="floor-rd"))[0] == 400
    assert r({"contract": "content-brief", "version": 1, "task_id": "t-0123456789ab", "correlation_id": "t-0123456789ab",
              "produced_by": "floor-outreach", "mock": True, "payload": {}})[0] == 400      # skeleton-style junk
    t = srv("GET", "/api/tower")[1]
    mf = next(rm for f in t["floors"] if f["id"] == "floor-youtube" for rm in f["rooms"])
    assert mf["inbox"] == 0
    code, body = r(_env())
    assert code == 200 and body["target"] == "floor-youtube/media-fleet" and body["inbox"] == 1
    assert srv("POST", "/api/chutes/spec/route", {"floor_id": "floor-rd", "payload": {"title": "ok"}})[0] == 200


FLOW = "/api/v1/tower"


@pytest.fixture
def flow_binary(monkeypatch):
    if os.environ.get("ORDIVYR_TOWER_FLOW_BIN"):
        return
    target = Path(os.environ.get("CARGO_TARGET_DIR", Path(__file__).resolve().parents[2] / "target"))
    for binary in (target / "release/tower-flowd", target / "debug/tower-flowd"):
        if os.access(binary, os.X_OK):
            monkeypatch.setenv("ORDIVYR_TOWER_FLOW_BIN", str(binary))
            return
    pytest.skip("No existing tower-flowd binary available")


def test_flow_registry_templates_and_transport_guards(srv):
    status, registry = srv("GET", "/api/tower")
    assert status == 200
    automation = registry["floors"][0]
    assert (automation["id"], automation["rooms"][0]["id"], automation["rooms"][0]["tier"]) == (
        "floor-automation", "flows", "local")
    assert srv("GET", FLOW + "/templates", key=False)[0] == 401
    assert srv("GET", FLOW + "/templates", headers={"Host": "untrusted.example"})[0] == 403
    status, body = srv("GET", FLOW + "/templates")
    assert status == 200
    assert [(item["definition"]["id"], item["enabled"]) for item in body["items"]] == [
        ("inter-floor-handoff", False), ("webhook-agent-triage", False)]
    assert all(item["setup"] and item["definition"]["floor_id"] == automation["id"]
               for item in body["items"])
    assert srv("POST", FLOW + "/flows", {}, csrf=False)[0] == 403
    assert srv("POST", FLOW + "/flows", {}, headers={"Origin": "http://untrusted.example"})[0] == 403
    assert srv("POST", FLOW + "/flows", {})[0] == 400


def test_seed_automation_upgrade_preserves_existing_metadata(tmp_path):
    from ordivyr.board.tower.api import seed_starter

    registry = tmp_path / "tower.json"
    save_tower(_tower(), registry)
    assert seed_starter(tmp_path, tmp_path)
    tower = load_tower(registry)
    assert [floor.id for floor in tower.floors] == ["floor-rd", "floor-factory", "floor-automation"]
    metadata = tmp_path / "floors/floor-automation/rooms/flows/room.json"
    assert json.loads(metadata.read_text())["tier"] == "local"
    metadata.write_text('{"owner_label":"keep"}')
    previous = registry.read_bytes()
    assert seed_starter(tmp_path, tmp_path)
    assert registry.read_bytes() == previous
    assert metadata.read_text() == '{"owner_label":"keep"}'
    tower.floors[-1].rooms[0].tier = "cloud"
    save_tower(tower, registry)
    assert not seed_starter(tmp_path, tmp_path)


def test_flow_end_to_end(flow_binary, srv):
    deadline = time.monotonic() + 5
    while True:
        status, body = srv("GET", FLOW + "/flows")
        if status != 503 or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    assert (status, body) == (200, {"items": [], "next_cursor": None})

    def post(path, body, key):
        return srv("POST", FLOW + path, body, headers={"Idempotency-Key": key})

    definition = {
        "schema_version": 1, "id": "test-flow", "name": "Test flow", "floor_id": "floor-automation",
        "triggers": [
            {"id": "start", "type": "manual"},
            {"id": "incoming", "type": "floor_event", "source_floor_id": "floor-rd",
             "topic": "automation.requested", "version": 1},
        ],
        "nodes": [
            {"id": "gate", "type": "branch", "config": {"condition": {"$expr": "true"}}},
            {"id": "wait", "type": "delay", "config": {"duration_ms": 5}},
            {"id": "skipped", "type": "delay", "config": {"duration_ms": 5}},
        ],
        "edges": [{"from": "gate", "to": "wait", "on": "true"},
                  {"from": "gate", "to": "skipped", "on": "false"}],
    }
    create = {"definition": definition, "expected_revision": 0}
    created = post("/flows", create, "create")
    assert created[0] == 201 and created[1]["revision"] == 1
    assert post("/flows", create, "create") == created
    assert srv("GET", FLOW + "/flows")[1]["items"][0]["id"] == "test-flow"

    trigger = {"trigger_id": "start", "payload": {"ticket": 1}}
    receipt = post("/flows/test-flow/trigger", trigger, "trigger")
    assert receipt[0] == 202
    assert post("/flows/test-flow/trigger", trigger, "trigger") == receipt
    assert post("/flows/test-flow/trigger", {**trigger, "payload": {}}, "trigger")[0] == 409

    run_path = "/runs/" + receipt[1]["run_id"]
    status, stream = srv("GET", FLOW + run_path + "/stream", stream=True)
    assert status == 200 and "event: step" in stream and '"state": "SUCCEEDED"' in stream
    ids = [int(line[4:]) for line in stream.splitlines() if line.startswith("id: ")]
    assert ids == sorted(set(ids)) and len(ids) > 2
    _, resumed = srv("GET", FLOW + run_path + "/stream", stream=True,
                     headers={"Last-Event-ID": str(ids[-2])})
    assert resumed.startswith(f"id: {ids[-1]}\n")
    assert resumed.count("id: ") == 1
    status, snapshot = srv("GET", FLOW + run_path)
    assert status == 200 and snapshot["run"]["state"] == "SUCCEEDED"
    states = {step["node_id"]: step["state"] for step in snapshot["steps"]}
    assert states == {"gate": "SUCCEEDED", "wait": "SUCCEEDED", "skipped": "SKIPPED"}

    assert post(run_path + "/replay/skipped", {"confirm_effects": False}, "skipped")[0] == 409
    replay = post(run_path + "/replay/wait", {"confirm_effects": False}, "replay")
    assert replay[0] == 202
    assert post(run_path + "/replay/wait", {"confirm_effects": False}, "replay") == replay
    _, child = srv("GET", FLOW + "/runs/" + replay[1]["run_id"])
    assert child["run"]["replay_of_run_id"] == snapshot["run"]["id"]
    assert child["run"]["replay_from_node_id"] == "wait"
    assert next(step for step in child["steps"] if step["node_id"] == "gate")[
        "reused_from_run_id"] == snapshot["run"]["id"]

    event = {"source_floor_id": "floor-rd", "target_floor_id": "floor-automation",
             "topic": "automation.requested", "version": 1, "payload": {"request_id": "1", "summary": "test"}}
    assert post("/bus/emit", {**event, "payload": {}}, "invalid")[0] == 422
    accepted = post("/bus/emit", event, "emit")
    assert accepted[0] == 202
    assert post("/bus/emit", event, "emit") == accepted
    deadline = time.monotonic() + 5
    while True:
        status, bus = srv("GET", FLOW + "/bus/events?floor_id=floor-automation")
        assert status == 200 and [item["seq"] for item in bus["items"]] == [accepted[1]["seq"]]
        if bus["items"][0]["delivered_at_ms"] is not None:
            break
        assert time.monotonic() < deadline
        time.sleep(0.05)
    status, history = srv("GET", FLOW + "/runs?flow_id=test-flow")
    assert status == 200 and sorted(run["trigger_id"] for run in history["items"]) == [
        "incoming", "start", "start"]


def test_tower_requires_personal_owner(srv):
    board = srv.app.board
    admin = board.principal(srv.owner)
    for role in ("viewer", "member", "admin"):
        other = board.issue_key(admin, role)["key"]
        headers = {"Authorization": "Bearer " + other}
        assert srv("GET", "/api/tower", headers=headers)[0] == 403
        assert "tower" not in srv("GET", "/v1/me", headers=headers)[1]
    assert srv.app.tower is None
    assert srv("GET", "/v1/me")[1]["tower"] is True
