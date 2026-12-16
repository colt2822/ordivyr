"""Tower/Floor/Room schema. Floors are an ordered, uncapped list (index 0 = bottom). Elevator chutes carry
JSON payloads `up` or `down` from a floor's out/<chute-id>/ drop directory to a target room on another floor."""
from __future__ import annotations
import json, os, re, tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path

TIERS = ("local", "hybrid", "cloud")
DIRECTIONS = ("up", "down")
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TYPES = {"string": str, "number": (int, float), "integer": int, "boolean": bool, "object": dict, "array": list}


class TowerError(ValueError):
    pass


def _id(v, what):
    if not isinstance(v, str) or not _ID.match(v):
        raise TowerError(f"invalid {what} id: {v!r}")
    return v


@dataclass
class Room:
    id: str
    name: str = ""
    tier: str = "local"
    purpose: str = ""

    def validate(self):
        _id(self.id, "room")
        if self.tier not in TIERS:
            raise TowerError(f"room {self.id}: tier must be one of {TIERS}, got {self.tier!r}")


@dataclass
class Chute:
    """An elevator chute. `id` is the out/<id>/ drop dir; `target` = "<floor-id>/<room-id>" (outbound) ;
    `schema` = {key: type-name} required payload keys."""
    id: str
    direction: str
    target: str = ""
    schema: dict = field(default_factory=dict)

    def validate(self):
        _id(self.id, "chute")
        if self.direction not in DIRECTIONS:
            raise TowerError(f"chute {self.id}: direction must be up|down")
        for k, t in self.schema.items():
            if t not in _TYPES:
                raise TowerError(f"chute {self.id}: unknown type {t!r} for key {k!r}")


@dataclass
class Floor:
    id: str
    name: str = ""
    rooms: list = field(default_factory=list)
    inbound: list = field(default_factory=list)    # chutes this floor accepts
    outbound: list = field(default_factory=list)   # chutes this floor emits

    def room(self, rid):
        return next((r for r in self.rooms if r.id == rid), None)

    def validate(self):
        _id(self.id, "floor")
        for coll in (self.rooms, self.inbound, self.outbound):
            ids = [x.id for x in coll]
            if len(ids) != len(set(ids)):
                raise TowerError(f"floor {self.id}: duplicate ids in {ids}")
        for x in (*self.rooms, *self.inbound, *self.outbound):
            x.validate()


@dataclass
class Tower:
    name: str = "tower"
    floors: list = field(default_factory=list)  # bottom -> top, no cap

    def floor(self, fid):
        return next((f for f in self.floors if f.id == fid), None)

    def index(self, fid):
        for i, f in enumerate(self.floors):
            if f.id == fid:
                return i
        raise TowerError(f"unknown floor {fid!r}")

    def add_floor(self, floor, at=None):
        if self.floor(floor.id):
            raise TowerError(f"floor {floor.id} exists")
        floor.validate()
        self.floors.insert(len(self.floors) if at is None else at, floor)

    def validate(self):
        ids = [f.id for f in self.floors]
        if len(ids) != len(set(ids)):
            raise TowerError("duplicate floor ids")
        for f in self.floors:
            f.validate()
            for c in f.outbound:
                self._check_target(f, c)

    def _check_target(self, src, c):
        fid, _, rid = c.target.partition("/")
        if not fid or not rid:
            raise TowerError(f"{src.id}/{c.id}: target must be '<floor>/<room>'")
        dst = self.floor(fid)
        if dst is None or dst.room(rid) is None:
            raise TowerError(f"{src.id}/{c.id}: target {c.target!r} does not exist")
        si, di = self.index(src.id), self.index(fid)
        if (c.direction == "up") != (di > si) or di == si:
            raise TowerError(f"{src.id}/{c.id}: direction {c.direction!r} does not match target floor position")
        if not any(i.id == c.id and i.direction == c.direction for i in dst.inbound):
            raise TowerError(f"{src.id}/{c.id}: target floor {fid} declares no matching inbound chute")

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        try:
            fl = [Floor(id=f["id"], name=f.get("name", ""),
                        rooms=[Room(**r) for r in f.get("rooms", [])],
                        inbound=[Chute(**c) for c in f.get("inbound", [])],
                        outbound=[Chute(**c) for c in f.get("outbound", [])]) for f in d.get("floors", [])]
        except (KeyError, TypeError) as e:
            raise TowerError(f"malformed tower: {e}") from e
        t = cls(name=d.get("name", "tower"), floors=fl)
        t.validate()
        return t


def load_tower(path):
    p = Path(path)
    try:
        return Tower.from_dict(json.loads(p.read_text()))
    except json.JSONDecodeError as e:
        raise TowerError(f"{p}: invalid JSON: {e}") from e


def save_tower(tower, path):
    """Validate, then write atomically."""
    tower.validate()
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tower-", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(tower.to_dict(), f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, p)


def validate_payload(chute, payload):
    if not isinstance(payload, dict):
        raise TowerError(f"chute {chute.id}: payload must be an object")
    for k, t in chute.schema.items():
        if k not in payload:
            raise TowerError(f"chute {chute.id}: missing key {k!r}")
        v = payload[k]
        if isinstance(v, bool) and t != "boolean" or not isinstance(v, _TYPES[t]):
            raise TowerError(f"chute {chute.id}: key {k!r} must be {t}")


def _next_index(inbox, out):
    """Monotonic file index across the inbox, its done/rejected archives and the out drop, so draining the inbox
    never makes a later drop reuse (and overwrite) an earlier name."""
    best = -1
    for d in (inbox, inbox / "done", inbox / "rejected", out):
        if d.is_dir():
            for f in d.glob("*.json"):
                if f.stem.isdigit():
                    best = max(best, int(f.stem))
    return best + 1


def route_chute(tower, root, floor_id, chute_id, payload):
    """Validate payload against the outbound chute and the target's inbound chute, drop it into the target room's
    `inbox/` under `root/floors/<floor>/rooms/<room>/`. Returns the written path."""
    src = tower.floor(floor_id)
    if src is None:
        raise TowerError(f"unknown floor {floor_id!r}")
    c = next((c for c in src.outbound if c.id == chute_id), None)
    if c is None:
        raise TowerError(f"{floor_id} has no outbound chute {chute_id!r}")
    validate_payload(c, payload)
    from .contracts import CONTRACTS, validate_envelope, ContractError   # lazy: contracts imports this module
    if any(n == chute_id for n, _ in CONTRACTS):    # contract-governed chute: strict envelope check on every path
        validate_envelope(payload, expect_name=chute_id)
        if payload["produced_by"].partition("/")[0] != floor_id:
            raise ContractError(f"{chute_id}: produced_by does not match source floor {floor_id!r}")
    fid, _, rid = c.target.partition("/")
    inc = next(i for i in tower.floor(fid).inbound if i.id == c.id and i.direction == c.direction)
    validate_payload(inc, payload)
    out = Path(root) / "floors" / floor_id / "out" / chute_id
    inbox = Path(root) / "floors" / fid / "rooms" / rid / "inbox"
    for d in (out, inbox):
        d.mkdir(parents=True, exist_ok=True)
    name = f"{_next_index(inbox, out):06d}.json"
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    (out / name).write_text(data)
    dst = inbox / name
    dst.write_text(data)
    return dst
