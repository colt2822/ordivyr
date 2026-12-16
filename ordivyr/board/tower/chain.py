"""Stub floor workers for Floors 4-6 plus the chain driver: a completed output on one floor is validated against its
versioned contract, routed through the chute, and thereby enqueued in the next floor's inbox; the chain driver then
lets that floor's stub worker consume it. Everything is mock-only: handlers are pure, deterministic, touch only their
own room directory through `RoomSandbox`, and never use the network, subprocesses, GPUs or credentials."""
from __future__ import annotations
import hashlib, json, os, uuid
from pathlib import Path
from .schema import TowerError, route_chute
from .contracts import (ContractError, MAX_ENVELOPE_BYTES, validate_envelope, make_envelope)

STUB_MODE = True    # live adapters are intentionally not implemented; flipping this requires new code + review
MAX_WORK_BYTES = 64 * 1024


class ChainError(TowerError):
    pass


class RoomSandbox:
    """Write-only scratch area confined to <room>/work/. Rejects absolute paths, traversal and symlink escapes."""
    def __init__(self, room_dir):
        self.base = (Path(room_dir) / "work").resolve()

    def write(self, rel, text):
        if not isinstance(rel, str) or not rel or os.path.isabs(rel) or "\x00" in rel:
            raise ChainError(f"sandbox: bad path {rel!r}")
        if len(text.encode()) > MAX_WORK_BYTES:
            raise ChainError("sandbox: file too large")
        self.base.mkdir(parents=True, exist_ok=True)
        p = (self.base / rel).resolve()
        if p != self.base and self.base not in p.parents:
            raise ChainError(f"sandbox: path escapes room: {rel!r}")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p


def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def new_task_id():
    return "t-" + uuid.uuid4().hex[:12]


# ---- stub handlers: (env, sandbox) -> (contract_name, payload) | None (terminal). Deterministic, no side effects
# beyond the sandbox.
def youtube_media_fleet(env, sb):
    """Mirrors media-fleet's dry-run manifest step: a private, unscheduled, never-uploaded manifest digest."""
    p = env["payload"]
    manifest = {"channel": p["channel"], "script_id": p["script_id"], "privacyStatus": "private", "dry_run": True}
    sb.write(f"manifest-{p['script_id']}.json", json.dumps(manifest, sort_keys=True))
    return "training-corpus", {"channel": p["channel"], "script_id": p["script_id"], "manifest_sha256": _sha(manifest),
                               "privacy_status": "private", "dry_run": True, "item_count": 1}


def foundry_plan(env, sb):
    """Training PLAN only: no run, no GPU, no weights."""
    p = env["payload"]
    plan_id = "plan-" + p["manifest_sha256"][:12]
    sb.write(f"{plan_id}.json", json.dumps({"plan_id": plan_id, "corpus": p["manifest_sha256"], "run": False}))
    return "model-candidate", {"plan_id": plan_id, "base_model": "stub-model", "corpus_sha256": p["manifest_sha256"],
                               "weights_uri": None, "eval_score": 0.9}


def foundry_feedback(env, sb):
    sb.write(f"feedback-{env['payload']['plan_id']}.json", json.dumps(env["payload"], sort_keys=True))
    return None   # terminal: a reject verdict is recorded, not re-planned automatically


def delegate_review(env, sb):
    p = env["payload"]
    sb.write(f"review-{p['plan_id']}.json", json.dumps(p, sort_keys=True))
    if p["eval_score"] >= 0.5:
        return None    # accept is terminal; only a reject goes back down
    return "delegation-verdict", {"plan_id": p["plan_id"], "verdict": "reject", "reason": "stub eval below threshold"}


# (floor, room) -> {inbound contract name -> handler}
STUB_WORKERS = {
    ("floor-youtube", "media-fleet"): {"content-brief": youtube_media_fleet},
    ("floor-foundry", "foundry"): {"training-corpus": foundry_plan, "delegation-verdict": foundry_feedback},
    ("floor-delegate", "delegates"): {"model-candidate": delegate_review},
}


def emit(tower, root, floor_id, name, payload, *, task_id=None, correlation_id=None, parent_task_id=None, version=None):
    """Validate an outbound envelope against its contract and the floor's chute, then route it (enqueue next floor)."""
    src = tower.floor(floor_id)
    if src is None or not any(c.id == name for c in src.outbound):
        raise ChainError(f"{floor_id} has no outbound chute {name!r}")
    tid = task_id or new_task_id()
    env = make_envelope(name, payload, task_id=tid, correlation_id=correlation_id or tid,
                        parent_task_id=parent_task_id, produced_by=floor_id, version=version)
    route_chute(tower, root, floor_id, name, dict(env))
    return env


def _read_item(path):
    if path.stat().st_size > MAX_ENVELOPE_BYTES:
        raise ContractError("envelope file too large")
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ContractError(f"invalid JSON: {e}") from e


def _quarantine(inbox, path, err):
    q = inbox / "rejected"; q.mkdir(exist_ok=True)
    (q / (path.stem + ".error.json")).write_text(json.dumps({"file": path.name, "error": str(err)}) + "\n")
    os.replace(path, q / path.name)


def _seen(done_dir, task_id):
    if not done_dir.is_dir():
        return False
    for f in done_dir.glob("*.json"):
        try:
            if json.loads(f.read_text()).get("task_id") == task_id:
                return True
        except (OSError, ValueError):
            pass
    return False


def process_room(tower, root, floor_id, room_id, workers=None):
    """Consume every pending inbox item of one stub room. Returns [(floor, contract, task_id)] of items handled.
    Invalid, unknown, replayed or non-mock items are quarantined to inbox/rejected with an error record and produce
    nothing downstream."""
    if not STUB_MODE:
        raise ChainError("live mode not implemented")
    table = (workers or STUB_WORKERS).get((floor_id, room_id), {})
    floor = tower.floor(floor_id)
    room_dir = Path(root) / "floors" / floor_id / "rooms" / room_id
    inbox = room_dir / "inbox"
    handled = []
    for path in sorted(inbox.glob("*.json")) if inbox.is_dir() else []:
        try:
            env = _read_item(path)
            c = validate_envelope(env)
            if c.consumer != f"{floor_id}/{room_id}":
                raise ContractError(f"{c.name}: not addressed to {floor_id}/{room_id}")
            if not any(i.id == c.name and i.direction == c.direction for i in floor.inbound):
                raise ContractError(f"{floor_id} declares no inbound chute {c.name!r}")
            if c.name not in table:
                raise ContractError(f"no stub handler for {c.name!r}")
            if _seen(inbox / "done", env["task_id"]):
                raise ContractError("replayed task_id")
            result = table[c.name](env, RoomSandbox(room_dir))
            if result is not None:
                name, payload = result
                emit(tower, root, floor_id, name, payload, correlation_id=env["correlation_id"], parent_task_id=env["task_id"])
        except TowerError as e:          # includes ContractError / ChainError: boundary rejection
            _quarantine(inbox, path, e)
            continue
        done = inbox / "done"; done.mkdir(exist_ok=True)
        os.replace(path, done / path.name)
        handled.append((floor_id, env["contract"], env["task_id"]))
    return handled


def run_chain(tower, root, workers=None, max_hops=20):
    """Drive stub workers until no inbox has work. Raises ChainError if it does not go quiet."""
    log, table = [], workers or STUB_WORKERS
    for _ in range(max_hops):
        progressed = False
        for (fid, rid) in table:
            if tower.floor(fid) is None:
                continue
            got = process_room(tower, root, fid, rid, workers)
            log += got; progressed = progressed or bool(got)
        if not progressed:
            return log
    raise ChainError(f"chain did not terminate within {max_hops} sweeps")
