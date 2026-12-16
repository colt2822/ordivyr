"""Versioned, strict IPC contracts for Tower elevator chutes (Floors 4-6 and the outreach hand-off).

Every cross-floor message is an *envelope* wrapping a *payload*. Both are validated at the boundary (on emit and on
intake) with no additional properties, hard size/length caps, exact types (bool is never an integer) and a secret
scan. A contract is identified by (name, version); an unknown version is rejected. All contracts here are mock-only:
`mock` must be literally `true`, so a live message cannot enter a stub floor."""
from __future__ import annotations
import re
from dataclasses import dataclass
from .schema import TowerError

MAX_ENVELOPE_BYTES = 16 * 1024
ENVELOPE_KEYS = ("contract", "version", "task_id", "correlation_id", "parent_task_id", "produced_by", "mock", "payload")
# flat chute schema (what route_chute type-checks); parent_task_id is nullable so it is validated here only
CHUTE_SCHEMA = {"contract": "string", "version": "integer", "task_id": "string", "correlation_id": "string",
                "produced_by": "string", "mock": "boolean", "payload": "object"}

# media-fleet channel keys (mirrors media_fleet/youtube/channels.py canonical keys; names only, no import)
MEDIA_FLEET_CHANNELS = ("nba_vault", "football_vault", "history", "fandom", "elyraon")

_SECRET = re.compile(r"(sk-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{12,}|-----BEGIN [A-Z ]*KEY|Bearer\s+[A-Za-z0-9._-]{16,}|"
                     r"ya29\.[A-Za-z0-9_-]{10,}|(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S{6,})", re.I)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TASK_ID = re.compile(r"^t-[0-9a-f]{12}$")


class ContractError(TowerError):
    pass


def _check(spec, value, where):
    t = spec["type"]
    if t == "null":
        ok = value is None
    elif t == "boolean":
        ok = isinstance(value, bool)
    elif t == "integer":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif t == "number":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif t == "string":
        ok = isinstance(value, str)
    else:
        raise ContractError(f"{where}: bad spec type {t!r}")
    if not ok:
        raise ContractError(f"{where}: must be {t}")
    if "const" in spec and value != spec["const"]:
        raise ContractError(f"{where}: must equal {spec['const']!r}")
    if "enum" in spec and value not in spec["enum"]:
        raise ContractError(f"{where}: must be one of {list(spec['enum'])}")
    if t == "string":
        if not spec.get("allow_empty") and not value.strip():
            raise ContractError(f"{where}: must not be empty")
        if len(value) > spec.get("max", 200):
            raise ContractError(f"{where}: longer than {spec.get('max', 200)}")
        if "pattern" in spec and not re.match(spec["pattern"], value):
            raise ContractError(f"{where}: malformed")
        if _SECRET.search(value):
            raise ContractError(f"{where}: looks like a secret")
    if t in ("integer", "number"):
        if "min" in spec and value < spec["min"] or "max" in spec and value > spec["max"]:
            raise ContractError(f"{where}: out of range")
        if t == "number" and value != value:
            raise ContractError(f"{where}: NaN")


@dataclass(frozen=True)
class Contract:
    name: str
    version: int
    producer: str            # floor id that emits it ("floor-outreach", ...)
    consumer: str            # "<floor>/<room>" that receives it
    direction: str
    fields: dict             # key -> spec; every field is required, no extras allowed

    def validate_payload(self, payload):
        if not isinstance(payload, dict):
            raise ContractError(f"{self.name}: payload must be an object")
        extra = set(payload) - set(self.fields)
        if extra:
            raise ContractError(f"{self.name}: unknown fields {sorted(extra)}")
        for k, spec in self.fields.items():
            if k not in payload:
                raise ContractError(f"{self.name}: missing field {k!r}")
            _check(spec, payload[k], f"{self.name}.{k}")


def _s(**kw):
    return {"type": "string", **kw}


_SPECS = [
    # Outreach -> YouTube (media-fleet): a cleared brief for one script on one channel.
    Contract("content-brief", 1, "floor-outreach", "floor-youtube/media-fleet", "up", {
        "channel": _s(enum=MEDIA_FLEET_CHANNELS),
        "script_id": _s(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$", max=64),
        "topic": _s(max=200)}),
    # YouTube (media-fleet dry-run manifest) -> Foundry: a corpus reference, never media bytes or tokens.
    Contract("training-corpus", 1, "floor-youtube", "floor-foundry/foundry", "up", {
        "channel": _s(enum=MEDIA_FLEET_CHANNELS),
        "script_id": _s(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$", max=64),
        "manifest_sha256": _s(pattern=_SHA256.pattern, max=64),
        "privacy_status": _s(const="private"),
        "dry_run": {"type": "boolean", "const": True},
        "item_count": {"type": "integer", "min": 1, "max": 1000}}),
    # Foundry -> Delegate Rooms: a training *plan* only; weights_uri is always null in stub mode.
    Contract("model-candidate", 1, "floor-foundry", "floor-delegate/delegates", "up", {
        "plan_id": _s(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$", max=64),
        "base_model": _s(enum=("stub-model",)),
        "corpus_sha256": _s(pattern=_SHA256.pattern, max=64),
        "weights_uri": {"type": "null", "const": None},
        "eval_score": {"type": "number", "min": 0, "max": 1}}),
    # Delegate Rooms -> Foundry (only emitted on a reject verdict, so the chain terminates).
    Contract("delegation-verdict", 1, "floor-delegate", "floor-foundry/foundry", "down", {
        "plan_id": _s(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$", max=64),
        "verdict": _s(enum=("accept", "reject")),
        "reason": _s(max=200)}),
]
CONTRACTS = {(c.name, c.version): c for c in _SPECS}


def get_contract(name, version):
    if isinstance(version, bool) or not isinstance(version, int):
        raise ContractError("version must be an integer")
    c = CONTRACTS.get((name, version))
    if c is None:
        raise ContractError(f"unknown contract {name!r} v{version!r}")
    return c


def latest(name):
    vs = [v for (n, v) in CONTRACTS if n == name]
    if not vs:
        raise ContractError(f"unknown contract {name!r}")
    return get_contract(name, max(vs))


def validate_envelope(env, *, expect_name=None):
    """Strict envelope validation. Returns the Contract. Raises ContractError."""
    import json
    if not isinstance(env, dict):
        raise ContractError("envelope must be an object")
    try:
        if len(json.dumps(env)) > MAX_ENVELOPE_BYTES:
            raise ContractError("envelope too large")
    except (TypeError, ValueError) as e:
        raise ContractError(f"envelope not serialisable: {e}") from e
    extra = set(env) - set(ENVELOPE_KEYS)
    if extra:
        raise ContractError(f"unknown envelope fields {sorted(extra)}")
    missing = [k for k in ENVELOPE_KEYS if k not in env]
    if missing:
        raise ContractError(f"missing envelope fields {missing}")
    if not isinstance(env["contract"], str):
        raise ContractError("contract must be a string")
    c = get_contract(env["contract"], env["version"])
    if expect_name is not None and c.name != expect_name:
        raise ContractError(f"expected contract {expect_name!r}, got {c.name!r}")
    if env["mock"] is not True:
        raise ContractError("mock must be true (floors 4-6 are stub-only)")
    for k in ("task_id", "correlation_id"):
        if not isinstance(env[k], str) or not _TASK_ID.match(env[k]):
            raise ContractError(f"{k} malformed")
    if env["parent_task_id"] is not None and (not isinstance(env["parent_task_id"], str)
                                              or not _TASK_ID.match(env["parent_task_id"])):
        raise ContractError("parent_task_id malformed")
    if not isinstance(env["produced_by"], str) or not re.match(r"^[a-z0-9][a-z0-9_-]{0,63}/[a-z0-9][a-z0-9_-]{0,63}$|^[a-z0-9][a-z0-9_-]{0,63}$", env["produced_by"]):
        raise ContractError("produced_by malformed")
    if env["produced_by"].partition("/")[0] != c.producer:
        raise ContractError(f"{c.name}: producer must be {c.producer}")
    c.validate_payload(env["payload"])
    return c


def make_envelope(name, payload, *, task_id, correlation_id, parent_task_id=None, produced_by=None, version=None):
    c = latest(name) if version is None else get_contract(name, version)
    env = {"contract": c.name, "version": c.version, "task_id": task_id, "correlation_id": correlation_id,
           "parent_task_id": parent_task_id, "produced_by": produced_by or c.producer, "mock": True, "payload": payload}
    validate_envelope(env)
    return env


_FLOW_FLOORS = ("floor-rd", "floor-factory", "floor-outreach")
FLOW_BUS_CATALOG = {
    **{(floor, "floor-automation", "automation.requested", 1): {"request_id": str, "summary": str}
       for floor in _FLOW_FLOORS},
    **{("floor-automation", floor, "automation.completed", 1): {"run_id": str, "status": str}
       for floor in _FLOW_FLOORS},
    ("floor-rd", "floor-automation", "floor.rd.artifact_ready", 1): {"artifact_id": str, "sha256": str},
}


def validate_flow_event(event):
    fields = FLOW_BUS_CATALOG.get((event["source_floor_id"], event["target_floor_id"],
                                   event["topic"], event["version"]))
    payload = event["payload"]
    if not fields or not isinstance(payload, dict) or payload.keys() != fields.keys():
        raise ContractError("Invalid bus contract or payload fields")
    if any(type(payload[key]) is not kind or not payload[key].strip() for key, kind in fields.items()):
        raise ContractError("Invalid bus payload field")
    if event["topic"] == "automation.completed" and payload["status"] not in {"SUCCEEDED", "FAILED", "NEEDS_REVIEW"}:
        raise ContractError("Invalid completion status")
    if event["topic"] == "floor.rd.artifact_ready" and not _SHA256.fullmatch(payload["sha256"]):
        raise ContractError("Expected a lowercase SHA-256 digest")
