"""Contract tests + end-to-end chain test for Floors 4-6 (YouTube/media-fleet, Foundry, Delegate Rooms). All stubs."""
import json, shutil, socket, subprocess, sys
from pathlib import Path
import pytest
from ordivyr.board.tower import (load_tower, route_chute, TowerError, ContractError, ChainError, RoomSandbox, emit,
                              process_room, run_chain, validate_envelope, make_envelope, get_contract, STUB_WORKERS)
from ordivyr.board.tower import chain as chainmod
from ordivyr.board.tower.contracts import CONTRACTS, CHUTE_SCHEMA, MEDIA_FLEET_CHANNELS

REPO = Path(__file__).resolve().parents[1] / "board/tower"
TID = "t-0123456789ab"
BRIEF = {"channel": "history", "script_id": "hist-s01", "topic": "A map where an army thins"}


@pytest.fixture
def tower():
    return load_tower(REPO / "tower.json")


@pytest.fixture
def root(tmp_path, tower):
    shutil.copytree(REPO / "floors", tmp_path / "floors")
    return tmp_path


def env(name="content-brief", payload=None, **kw):
    c = get_contract(name, kw.pop("version", 1))
    base = {"contract": name, "version": c.version, "task_id": TID, "correlation_id": TID, "parent_task_id": None,
            "produced_by": c.producer, "mock": True,
            "payload": dict(BRIEF) if payload is None else payload}
    base.update(kw)
    return base


# ---------- structure / config sync
def test_tower_has_seven_floors_in_order(tower):
    assert [f.id for f in tower.floors] == ["floor-rd", "floor-factory", "floor-outreach", "floor-youtube",
                                           "floor-foundry", "floor-delegate", "floor-automation"]


def test_floor_json_matches_tower_json(tower):
    for f in tower.floors:
        j = json.loads((REPO / "floors" / f.id / "floor.json").read_text())
        ch = lambda cs: [{"id": c.id, "direction": c.direction, "target": c.target, "schema": c.schema} for c in cs]
        assert j["rooms"] == [r.id for r in f.rooms] and j["elevators"] == {"in": ch(f.inbound), "out": ch(f.outbound)}, f.id
        for r in f.rooms:
            d = REPO / "floors" / f.id / "rooms" / r.id
            if (f.id, r.id) != ("floor-automation", "flows"):
                assert (d / "inbox").is_dir() and json.loads((d / "board.json").read_text())["background"] == "#111"
            assert json.loads((d / "room.json").read_text())["tier"] == r.tier


def test_every_contract_matches_a_declared_chute(tower):
    for (name, _v), c in CONTRACTS.items():
        src = tower.floor(c.producer)
        out = next(x for x in src.outbound if x.id == name)
        fid, _, rid = out.target.partition("/")
        assert out.target == c.consumer and out.direction == c.direction and out.schema == CHUTE_SCHEMA
        assert any(i.id == name and i.direction == c.direction and i.schema == CHUTE_SCHEMA for i in tower.floor(fid).inbound)


def test_media_fleet_channel_enum_matches_media_fleet_keys():
    assert set(MEDIA_FLEET_CHANNELS) == {"nba_vault", "football_vault", "history", "fandom", "elyraon"}
    src = Path.home() / "elyraon.com.co/media_fleet/youtube/channels.py"      # drift guard when the repo is present
    if not src.exists():
        pytest.skip("media_fleet repo not present")
    import ast
    for n in ast.parse(src.read_text()).body:
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "_CHANNELS":
            assert set(MEDIA_FLEET_CHANNELS) == {k.value for k in n.value.keys}


# ---------- contract tests
def test_valid_envelopes_for_every_contract():
    samples = {
        "content-brief": BRIEF,
        "training-corpus": {"channel": "fandom", "script_id": "f1", "manifest_sha256": "a" * 64,
                            "privacy_status": "private", "dry_run": True, "item_count": 3},
        "model-candidate": {"plan_id": "plan-1", "base_model": "stub-model", "corpus_sha256": "b" * 64,
                            "weights_uri": None, "eval_score": 0.5},
        "delegation-verdict": {"plan_id": "plan-1", "verdict": "reject", "reason": "x"},
    }
    assert set(samples) == {n for n, _ in CONTRACTS}
    for n, p in samples.items():
        assert validate_envelope(env(n, p)).name == n


@pytest.mark.parametrize("mut,why", [
    (lambda e: e.update(version=2), "unknown version"),
    (lambda e: e.update(version=True), "bool version"),
    (lambda e: e.update(version="1"), "str version"),
    (lambda e: e.update(contract="nope"), "unknown contract"),
    (lambda e: e.update(extra=1), "extra envelope field"),
    (lambda e: e["payload"].update(extra=1), "extra payload field"),
    (lambda e: e["payload"].pop("topic"), "missing field"),
    (lambda e: e["payload"].update(channel="legacy_media"), "bad enum"),
    (lambda e: e["payload"].update(topic=5), "wrong type"),
    (lambda e: e["payload"].update(topic="x" * 201), "too long"),
    (lambda e: e["payload"].update(topic="  "), "empty"),
    (lambda e: e["payload"].update(script_id="../x"), "traversal id"),
    (lambda e: e["payload"].update(script_id="a/b"), "slash id"),
    (lambda e: e["payload"].update(topic="token=abcdef123456"), "secret in text"),
    (lambda e: e["payload"].update(topic="sk-" + "a" * 30), "api key"),
    (lambda e: e.update(mock=False), "live message"),
    (lambda e: e.update(mock=1), "truthy non-bool"),
    (lambda e: e.update(task_id="../../etc"), "bad task id"),
    (lambda e: e.update(parent_task_id="nope"), "bad parent"),
    (lambda e: e.update(produced_by="floor-rd"), "wrong producer"),
    (lambda e: e.update(payload=[1]), "payload not object"),
])
def test_envelope_rejections(mut, why):
    e = env(); mut(e)
    with pytest.raises(ContractError):
        validate_envelope(e)


def test_envelope_not_dict_and_oversize():
    with pytest.raises(ContractError):
        validate_envelope([])
    with pytest.raises(ContractError):
        validate_envelope(env(payload={**BRIEF, "topic": "x" * 20000}))


def test_bool_is_not_integer_or_number():
    p = {"channel": "fandom", "script_id": "f1", "manifest_sha256": "a" * 64, "privacy_status": "private",
         "dry_run": True, "item_count": True}
    with pytest.raises(ContractError):
        validate_envelope(env("training-corpus", p))
    p.update(item_count=0)
    with pytest.raises(ContractError):
        validate_envelope(env("training-corpus", p))
    m = {"plan_id": "p", "base_model": "stub-model", "corpus_sha256": "b" * 64, "weights_uri": None, "eval_score": True}
    with pytest.raises(ContractError):
        validate_envelope(env("model-candidate", m))
    m.update(eval_score=float("nan"))
    with pytest.raises(ContractError):
        validate_envelope(env("model-candidate", m))


def test_stub_only_constraints_in_contracts():
    ok = {"plan_id": "p", "base_model": "stub-model", "corpus_sha256": "b" * 64, "weights_uri": None, "eval_score": 0.1}
    validate_envelope(env("model-candidate", ok))
    for bad in ({"weights_uri": "s3://bucket/w.bin"}, {"base_model": "llama-70b"}):
        with pytest.raises(ContractError):
            validate_envelope(env("model-candidate", {**ok, **bad}))
    t = {"channel": "fandom", "script_id": "f1", "manifest_sha256": "a" * 64, "privacy_status": "private",
         "dry_run": True, "item_count": 1}
    for bad in ({"privacy_status": "public"}, {"dry_run": False}):
        with pytest.raises(ContractError):
            validate_envelope(env("training-corpus", {**t, **bad}))


def test_emit_rejects_bad_payload_and_wrong_chute(tower, root):
    with pytest.raises(ContractError):
        emit(tower, root, "floor-outreach", "content-brief", {**BRIEF, "channel": "x"})
    with pytest.raises(TowerError):
        emit(tower, root, "floor-youtube", "content-brief", BRIEF)       # not an outbound chute of youtube
    assert not list((root / "floors/floor-youtube/rooms/media-fleet/inbox").glob("*.json"))


def test_inbox_filenames_never_collide_after_draining(tower, root):
    inbox = root / "floors/floor-youtube/rooms/media-fleet/inbox"
    names = []
    for i in range(3):
        e = emit(tower, root, "floor-outreach", "content-brief", {**BRIEF, "script_id": f"s{i}"})
        names.append(e["task_id"])
        process_room(tower, root, "floor-youtube", "media-fleet", {("floor-youtube", "media-fleet"): {"content-brief": lambda e, s: None}})
    out = sorted((root / "floors/floor-outreach/out/content-brief").glob("*.json"))
    done = sorted((inbox / "done").glob("*.json"))
    assert len(out) == len(done) == 3
    assert sorted(json.loads(p.read_text())["task_id"] for p in out) == sorted(names)
    assert [p.name for p in done] == [p.name for p in out]


# ---------- sandbox
def test_sandbox_confines_writes(tmp_path):
    sb = RoomSandbox(tmp_path / "room")
    assert sb.write("a/b.json", "{}").is_relative_to((tmp_path / "room" / "work").resolve())
    for bad in ("../x", "/etc/x", "a/../../x", "", "x\x00y"):
        with pytest.raises(ChainError):
            sb.write(bad, "x")
    with pytest.raises(ChainError):
        sb.write("big", "x" * 70000)
    (tmp_path / "room" / "work" / "link").symlink_to(tmp_path)
    with pytest.raises(ChainError):
        sb.write("link/escape.txt", "x")
    assert not (tmp_path / "escape.txt").exists()


# ---------- intake quarantine
def _drop(root, floor, room, name, text):
    inbox = root / "floors" / floor / "rooms" / room / "inbox"
    (inbox / name).write_text(text if isinstance(text, str) else json.dumps(text))
    return inbox


def test_invalid_inbound_is_quarantined_and_next_floor_gets_nothing(tower, root):
    cases = {"000100.json": "{not json", "000101.json": {**env(), "version": 9}, "000102.json": {**env(), "mock": False},
             "000103.json": env("training-corpus", {"channel": "fandom", "script_id": "f", "manifest_sha256": "a" * 64,
                                                    "privacy_status": "private", "dry_run": True, "item_count": 1})}
    for n, e in cases.items():
        inbox = _drop(root, "floor-youtube", "media-fleet", n, e)    # last: valid contract, wrong consumer
    assert process_room(tower, root, "floor-youtube", "media-fleet") == []
    assert sorted(p.name for p in (inbox / "rejected").glob("??????.json")) == sorted(cases)
    assert len(list((inbox / "rejected").glob("*.error.json"))) == 4
    assert not list(inbox.glob("*.json"))
    assert not list((root / "floors/floor-foundry/rooms/foundry/inbox").glob("*.json"))
    assert not list((root / "floors/floor-youtube/out").rglob("*.json"))


def test_oversize_file_and_replay_are_rejected(tower, root):
    inbox = _drop(root, "floor-youtube", "media-fleet", "000200.json", " " * 20000)
    process_room(tower, root, "floor-youtube", "media-fleet")
    assert (inbox / "rejected/000200.error.json").exists()
    _drop(root, "floor-youtube", "media-fleet", "000201.json", env())
    assert len(process_room(tower, root, "floor-youtube", "media-fleet")) == 1
    _drop(root, "floor-youtube", "media-fleet", "000202.json", env())          # same task_id again
    assert process_room(tower, root, "floor-youtube", "media-fleet") == []
    assert "replayed" in (inbox / "rejected/000202.error.json").read_text()


# ---------- end-to-end chain (stubs only)
@pytest.fixture
def isolated(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network/subprocess is forbidden in stub mode")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    return True


def _files(base):
    return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file())


def test_e2e_outreach_to_delegate_chain(tower, root, tmp_path_factory, isolated):
    before = set(sys.modules)
    first = emit(tower, root, "floor-outreach", "content-brief", BRIEF)       # outreach completed -> youtube enqueued
    assert len(list((root / "floors/floor-youtube/rooms/media-fleet/inbox").glob("*.json"))) == 1
    log = run_chain(tower, root)
    assert [(f, c) for f, c, _ in log] == [("floor-youtube", "content-brief"), ("floor-foundry", "training-corpus"),
                                           ("floor-delegate", "model-candidate")]      # one task per floor, in order
    # lineage: same correlation id, each task's parent is the previous task
    ids = [t for _, _, t in log]
    assert ids[0] == first["task_id"]
    for fl, rm in (("floor-youtube", "media-fleet"), ("floor-foundry", "foundry"), ("floor-delegate", "delegates")):
        item = next((root / "floors" / fl / "rooms" / rm / "inbox/done").glob("*.json"))
        e = json.loads(item.read_text())
        assert e["correlation_id"] == first["correlation_id"] and e["mock"] is True
        assert not list((root / "floors" / fl / "rooms" / rm / "inbox").glob("*.json"))     # drained
        assert not (root / "floors" / fl / "rooms" / rm / "inbox/rejected").exists()
    parents = [json.loads(next((root / "floors" / fl / "rooms" / rm / "inbox/done").glob("*.json")).read_text())["parent_task_id"]
               for fl, rm in (("floor-youtube", "media-fleet"), ("floor-foundry", "foundry"), ("floor-delegate", "delegates"))]
    assert parents == [None, ids[0], ids[1]]
    # foundry artifact is a plan, never weights; manifest is private/dry-run
    cand = json.loads(next((root / "floors/floor-delegate/rooms/delegates/inbox/done").glob("*.json")).read_text())
    assert cand["payload"]["weights_uri"] is None
    man = json.loads(next((root / "floors/floor-youtube/rooms/media-fleet/work").glob("manifest-*.json")).read_text())
    assert man["privacyStatus"] == "private" and "publishAt" not in man
    # accept is terminal: nothing flows back down, chain is quiet
    assert not list((root / "floors/floor-delegate/out").rglob("*.json"))
    assert run_chain(tower, root) == []
    # stub-only: no heavy / live-integration modules were pulled in
    pulled = {m.split(".")[0] for m in set(sys.modules) - before}
    assert not pulled & {"torch", "googleapiclient", "media_fleet", "transformers", "requests", "httpx"}
    # all writes are inside the room dirs (work/, inbox/, out/) of the copied tower root
    assert all(p.split("/")[0] == "floors" for p in _files(root))


def test_e2e_reject_goes_down_once_and_terminates(tower, root, isolated):
    def strict(env_, sb):
        p = env_["payload"]
        return "delegation-verdict", {"plan_id": p["plan_id"], "verdict": "reject", "reason": "stub eval below threshold"}
    workers = {k: dict(v) for k, v in STUB_WORKERS.items()}
    workers[("floor-delegate", "delegates")] = {"model-candidate": strict}
    emit(tower, root, "floor-outreach", "content-brief", BRIEF)
    log = run_chain(tower, root, workers)
    assert [(f, c) for f, c, _ in log] == [("floor-youtube", "content-brief"), ("floor-foundry", "training-corpus"),
                                           ("floor-delegate", "model-candidate"), ("floor-foundry", "delegation-verdict")]
    assert run_chain(tower, root, workers) == []


def test_chain_hop_limit_raises(tower, root):
    def loop(e, sb):                         # a buggy handler that re-emits forever must trip the guard
        return "model-candidate", {"plan_id": "p", "base_model": "stub-model", "corpus_sha256": "a" * 64, "weights_uri": None, "eval_score": 0.9}
    workers = {("floor-foundry", "foundry"): {"training-corpus": loop, "delegation-verdict": lambda e, s: None},
               ("floor-delegate", "delegates"): {"model-candidate": lambda e, s: ("delegation-verdict", {"plan_id": "p", "verdict": "reject", "reason": "r"})}}
    workers[("floor-foundry", "foundry")]["delegation-verdict"] = loop
    emit(tower, root, "floor-youtube", "training-corpus", {"channel": "fandom", "script_id": "f", "manifest_sha256": "a" * 64,
                                                            "privacy_status": "private", "dry_run": True, "item_count": 1})
    with pytest.raises(ChainError):
        run_chain(tower, root, workers, max_hops=5)


def test_live_mode_is_not_implemented(tower, root, monkeypatch):
    monkeypatch.setattr(chainmod, "STUB_MODE", False)
    with pytest.raises(ChainError):
        process_room(tower, root, "floor-youtube", "media-fleet")


def test_legacy_flat_chutes_still_route(tower, root):
    p = route_chute(tower, root, "floor-rd", "spec", {"title": "x"})
    assert p.parent.parent.name == "line"
