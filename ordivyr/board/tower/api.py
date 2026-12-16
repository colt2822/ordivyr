"""Corporate Tower HTTP surface: a thin, framework-free wrapper over schema.py and agy_runner.py.
`TowerAPI.handle(method, path, body)` -> (status, json-able). Board authenticates requests before dispatch."""
from __future__ import annotations
import hashlib, json, os, re, shutil, subprocess, tempfile, threading
from pathlib import Path
from urllib.parse import unquote
from .schema import (Tower, Floor, Room, Chute, TowerError, load_tower, save_tower, route_chute, _ID)
from .agy_runner import AgyRunner, AgyError
from .review import Review, ReviewError

BOARD_BG = "#111"
MAX_BOARD_BYTES = 2_000_000
MAX_TASK = 4000
AGY_TIMEOUT = 120
OUT_CLIP = 8000


def default_root(home):
    return Path(os.environ.get("ORDIVYR_TOWER_ROOT") or Path(home) / "tower")


# Seven room identities, five work views, no new floor. Flows stays a shared utility reachable from every view.
CANONICAL_ROOMS = ("floor-rd/lab", "floor-factory/line", "floor-outreach/desk", "floor-youtube/media-fleet",
                   "floor-foundry/foundry", "floor-delegate/delegates", "floor-automation/flows")
VIEWS = [
    {"id": "today", "name": "Today", "rooms": []},
    {"id": "rd", "name": "R&D", "rooms": ["floor-rd/lab"]},
    {"id": "factory", "name": "Factory", "rooms": ["floor-factory/line"]},
    {"id": "outreach", "name": "Outreach & Commerce", "rooms": ["floor-outreach/desk", "floor-youtube/media-fleet"],
     "filters": [{"id": "catalogs", "name": "Commerce / Catalogs", "kind": ["project_catalog", "listing"]}]},
    {"id": "models", "name": "Model/Dataset Ops", "rooms": ["floor-foundry/foundry", "floor-delegate/delegates"]},
]
UTILITY_ROOMS = ["floor-automation/flows"]


def _file_sha(p):
    try: return hashlib.sha256(Path(p).read_bytes()).hexdigest()
    except OSError: return None


def _build_id(repo):
    """Commit of the code checkout serving this tower, read from .git without running git."""
    g = Path(repo) / ".git"
    try:
        head = (g / "HEAD").read_text().strip()
        if head.startswith("ref: "):
            ref = head[5:]
            f = g / ref
            if f.is_file(): return {"ref": ref, "commit": f.read_text().strip()}
            for line in (g / "packed-refs").read_text().splitlines():
                if line.endswith(" " + ref): return {"ref": ref, "commit": line.split()[0]}
            return {"ref": ref, "commit": None}
        return {"ref": None, "commit": head}
    except OSError:
        return {"ref": None, "commit": None}


def _count(d):
    return len(list(Path(d).glob("*.json"))) if Path(d).is_dir() else 0


def _atomic_json(path, obj):
    p = Path(path); p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".board-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2); f.write("\n"); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise


def seed_starter(root, src):
    """First run: copy the repo's starter tower.json + floors/ into an empty tower root."""
    root, src = Path(root), Path(src)
    registry = root / "tower.json"
    if not registry.exists() and (src / "tower.json").exists():
        root.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / "tower.json", registry)
        if (src / "floors").is_dir():
            shutil.copytree(src / "floors", root / "floors", dirs_exist_ok=True)
    tower = load_tower(registry) if registry.exists() else Tower("tower")
    floor = next((f for f in tower.floors if f.id == "floor-automation"), None)
    room = Room("flows", name="Flows", tier="local", purpose="Manage automation workflows and inspect execution history.")
    if floor is None:
        floor = Floor("floor-automation", name="Automation", rooms=[room])
        tower.add_floor(floor)
        root.mkdir(parents=True, exist_ok=True)
        save_tower(tower, registry)
    if not any(r.id == "flows" and r.tier == "local" for r in floor.rooms):
        return False
    base = root / "floors" / floor.id
    for path, data in ((base / "floor.json", {"id": floor.id, "name": floor.name,
                         "rooms": [r.id for r in floor.rooms], "elevators": {"in": [], "out": []}}),
                       (base / "rooms/flows/room.json", vars(next(r for r in floor.rooms if r.id == "flows")))):
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with path.open("x") as file:
                    json.dump(data, file, indent=2)
                    file.write("\n")
            except FileExistsError:
                pass
    return True


class TowerAPI:
    def __init__(self, root, runner=None, starter=None, adapter=None, clock=None):
        self.root = Path(root); self.runner = runner; self._lock = threading.RLock()
        self.starter = Path(starter) if starter else Path(__file__).resolve().parent
        self._adapter = adapter; self._clock = clock; self._review = None

    @property
    def review(self):
        if self._review is None:
            import time
            self._review = Review(self.root, adapter=self._adapter, clock=self._clock or time.time, workspace=self.workspace_ok)
        return self._review

    # ---- workspace pin
    def _pin_path(self):
        return self.root / "review" / "pin.json"

    def workspace(self):
        """Identity of the tower root actually being served, compared with the starter and any owner pin."""
        reg = self.root / "tower.json"
        ident = {"root": str(self.root.resolve()), "source": "env" if os.environ.get("ORDIVYR_TOWER_ROOT") else "settings",
                 "registry_sha256": _file_sha(reg), "starter_sha256": _file_sha(self.starter / "tower.json"),
                 "build": _build_id(Path(__file__).resolve().parents[3]), "rooms": [], "missing": [], "duplicates": [], "orphans": [],
                 "pinned_sha256": None, "problems": []}
        ident["matches_starter"] = ident["registry_sha256"] is not None and ident["registry_sha256"] == ident["starter_sha256"]
        try:
            t = self._load() if reg.exists() else None
        except TowerError as e:
            ident["problems"].append(f"registry invalid: {e}"); t = None
        if t is None and not ident["problems"]: ident["problems"].append("no tower.json at the served root")
        if t is not None:
            ids = [f"{f.id}/{r.id}" for f in t.floors for r in f.rooms]
            ident["rooms"] = ids
            ident["missing"] = [r for r in CANONICAL_ROOMS if r not in ids]
            seen = {}
            for fid_rid in ids:      # same room id living on two floors = a duplicated identity
                seen.setdefault(fid_rid.split("/", 1)[1], []).append(fid_rid)
            ident["duplicates"] = sorted(v for vs in seen.values() if len(vs) > 1 for v in vs)
            on_disk = {f"{p.parent.parent.parent.name}/{p.parent.name}" for p in (self.root / "floors").glob("*/rooms/*/room.json")}
            ident["orphans"] = sorted(on_disk - set(ids))
        pin = os.environ.get("ORDIVYR_TOWER_EXPECT_SHA256")
        if not pin and self._pin_path().is_file():
            try: pin = json.loads(self._pin_path().read_text()).get("registry_sha256")
            except (OSError, json.JSONDecodeError): ident["problems"].append("pin.json unreadable")
        ident["pinned_sha256"] = pin
        if pin and pin != ident["registry_sha256"]: ident["problems"].append("registry changed since it was pinned")
        if ident["missing"]: ident["problems"].append("missing canonical rooms: " + ", ".join(ident["missing"]))
        if ident["duplicates"]: ident["problems"].append("duplicate room identities: " + ", ".join(ident["duplicates"]))
        ident["ok"] = not ident["problems"]
        ident["edits_enabled"] = ident["ok"] and bool(pin)
        return ident

    def workspace_ok(self):
        w = self.workspace()
        if not w["ok"]: return {"ok": False, "why": w["problems"][0]}
        if not w["pinned_sha256"]: return {"ok": False, "why": "workspace not pinned yet (Pin workspace)"}
        return {"ok": True, "why": ""}

    def _pin(self, b):
        w = self.workspace()
        if w["registry_sha256"] is None: raise TowerError("no tower.json to pin")
        if b.get("registry_sha256") != w["registry_sha256"]: raise TowerError("registry_sha256 must match the registry you reviewed")
        if w["missing"] or w["duplicates"]: raise TowerError("; ".join(p for p in w["problems"] if "pinned" not in p))
        _atomic_json(self._pin_path(), {"registry_sha256": w["registry_sha256"], "root": w["root"], "build": w["build"]})
        return 200, self.workspace()

    # ---- state
    def _load(self):
        p = self.root / "tower.json"
        return load_tower(p) if p.exists() else Tower("tower")

    def _save(self, t):
        save_tower(t, self.root / "tower.json")

    def _room_dir(self, fid, rid):
        if not (_ID.match(fid or "") and _ID.match(rid or "")): raise TowerError("invalid floor/room id")
        return self.root / "floors" / fid / "rooms" / rid

    def _init_room(self, fid, r):
        d = self._room_dir(fid, r.id)
        (d / "inbox").mkdir(parents=True, exist_ok=True); (d / "out").mkdir(exist_ok=True)
        (d / "room.json").write_text(json.dumps({"id": r.id, "name": r.name or r.id, "tier": r.tier, "purpose": r.purpose}, indent=2) + "\n")
        if not (d / "board.json").exists(): _atomic_json(d / "board.json", {"background": BOARD_BG, "strokes": [], "notes": []})

    def _floor_json(self, t, f, level):
        def room(r):
            d = self._room_dir(f.id, r.id)
            return {"id": r.id, "name": r.name or r.id, "tier": r.tier, "purpose": r.purpose, "inbox": _count(d / "inbox")}
        def chute(c, kind):
            n = 0
            if kind == "out": n = _count(self.root / "floors" / f.id / "out" / c.id)
            else:   # arrivals = what source floors have dropped for this floor on this chute
                for s in t.floors:
                    for o in s.outbound:
                        if o.id == c.id and o.direction == c.direction and o.target.partition("/")[0] == f.id:
                            n += _count(self.root / "floors" / s.id / "out" / o.id)
            return {"id": c.id, "direction": c.direction, "target": c.target, "schema": c.schema, "count": n}
        return {"id": f.id, "name": f.name or f.id, "level": level, "rooms": [room(r) for r in f.rooms],
                "inbound": [chute(c, "in") for c in f.inbound], "outbound": [chute(c, "out") for c in f.outbound]}

    def snapshot(self):
        t = self._load()
        fl = [self._floor_json(t, f, i + 1) for i, f in enumerate(t.floors)]
        return {"name": t.name, "floors": sorted(fl, key=lambda f: -f["level"]), "workspace": self.workspace(),
                "views": VIEWS, "utility_rooms": UTILITY_ROOMS}

    # ---- dispatch
    def handle(self, method, path, body=None):
        parts = [unquote(x) for x in path.strip("/").split("/")]       # api, tower|rooms|chutes, ...
        body = body if isinstance(body, dict) else {}
        try:
            with self._lock:
                return self._route(method, parts, body)
        except TowerError as e: return 400, {"error": str(e)}
        except ReviewError as e: return e.status, {"error": str(e)}
        except AgyError as e: return 502, {"error": str(e)}
        except subprocess.TimeoutExpired: return 504, {"error": f"agy timed out after {AGY_TIMEOUT}s"}

    def _route(self, m, p, b):
        if p[:2] == ["api", "tower"]:
            if m == "GET" and len(p) == 2: return 200, self.snapshot()
            if m == "POST" and p == ["api", "tower", "floors"]: return self._add_floor(b)
            if p == ["api", "tower", "workspace"] and m == "GET": return 200, self.workspace()
            if p == ["api", "tower", "workspace", "pin"] and m == "POST": return self._pin(b)
            if len(p) >= 3 and p[2] == "review": return self._review_route(m, p[3:], b)
            if len(p) >= 4 and p[2] == "floors":
                fid = p[3]
                if m == "POST" and len(p) == 5 and p[4] == "rooms": return self._add_room(fid, b)
                if m == "POST" and len(p) == 5 and p[4] == "move": return self._move_floor(fid, b)
        if p[:2] == ["api", "rooms"] and len(p) >= 5:
            fid, rid, act = p[2], p[3], p[4]
            if act == "board" and m == "GET": return self._get_board(fid, rid)
            if act == "board" and m == "PUT": return self._put_board(fid, rid, b)
            if act == "run-agy" and m == "POST" and len(p) == 5: return self._run_agy(fid, rid, b)
        if p[:2] == ["api", "chutes"] and len(p) == 4 and p[3] == "route" and m == "POST": return self._route_chute(p[2], b)
        return 404, {"error": "not found"}

    def _review_route(self, m, p, b):
        rv = self.review
        if not p and m == "GET": return 200, rv.today()
        if p == ["events"] and m == "GET": return 200, {"items": rv.events()}
        if m == "POST" and p == ["stage"]: return 201, rv.stage(b)
        if m == "POST" and p == ["refresh"]: return 200, {"cards": rv.refresh()}
        if m == "POST" and p == ["stage-once"]: return 200, rv.stage_once()
        if m == "POST" and p == ["pause"]:
            if not isinstance(b.get("paused"), bool): raise TowerError("paused must be true or false")
            return 200, rv.pause(b["paused"])
        if len(p) == 1 and m == "GET": return 200, rv.get(p[0])
        if len(p) == 2 and m == "GET" and p[1] == "events": return 200, {"items": rv.events(p[0])}
        if len(p) == 2 and m == "POST":
            if p[1] == "consent": return 200, rv.consent(p[0], b)
            if p[1] == "decide": return 200, rv.decide(p[0], b)
            if p[1] == "receipt": return 200, rv.receipt(p[0], b)
            if p[1] == "readback": return 200, rv.readback(p[0], b)
        return 404, {"error": "not found"}

    # ---- handlers
    def _need_room(self, t, fid, rid):
        f = t.floor(fid)
        if f is None or f.room(rid) is None: raise TowerError(f"unknown room {fid}/{rid}")
        d = self._room_dir(fid, rid); d.mkdir(parents=True, exist_ok=True)
        return f, d

    def _add_floor(self, b):
        t = self._load()
        fl = Floor(id=b.get("id"), name=str(b.get("name") or b.get("id") or ""))
        at = b.get("at")
        if at is not None and (not isinstance(at, int) or isinstance(at, bool) or at < 0): raise TowerError("'at' must be a non-negative integer")
        rooms = b.get("rooms") or []
        if not isinstance(rooms, list): raise TowerError("rooms must be a list")
        fl.rooms = [Room(id=r.get("id"), name=r.get("name", ""), tier=r.get("tier", "local"), purpose=r.get("purpose", "")) for r in rooms if isinstance(r, dict)]
        t.add_floor(fl, at)
        self._save(t)
        for r in fl.rooms: self._init_room(fl.id, r)
        (self.root / "floors" / fl.id / "out").mkdir(parents=True, exist_ok=True)
        (self.root / "floors" / fl.id / "floor.json").write_text(json.dumps({"id": fl.id, "name": fl.name, "rooms": [r.id for r in fl.rooms]}, indent=2) + "\n")
        return 201, self.snapshot()

    def _move_floor(self, fid, b):
        t = self._load(); i = t.index(fid); at = b.get("at")
        if not isinstance(at, int) or isinstance(at, bool) or not 0 <= at < len(t.floors): raise TowerError("'at' must be an index within the tower")
        fl = t.floors.pop(i); t.floors.insert(at, fl)
        self._save(t)                      # re-validates chute directions against the new order; nothing written if it fails
        return 200, self.snapshot()

    def _add_room(self, fid, b):
        t = self._load(); f = t.floor(fid)
        if f is None: raise TowerError(f"unknown floor {fid!r}")
        r = Room(id=b.get("id"), name=str(b.get("name") or ""), tier=b.get("tier", "local"), purpose=str(b.get("purpose") or ""))
        r.validate()
        if f.room(r.id): raise TowerError(f"room {r.id} exists")
        f.rooms.append(r); self._save(t); self._init_room(fid, r)
        return 201, self.snapshot()

    def _get_board(self, fid, rid):
        _, d = self._need_room(self._load(), fid, rid)
        p = d / "board.json"
        if not p.exists(): self._init_room(fid, self._load().floor(fid).room(rid))
        return 200, json.loads(p.read_text())

    def _put_board(self, fid, rid, b):
        _, d = self._need_room(self._load(), fid, rid)
        if not isinstance(b.get("strokes"), list) or not isinstance(b.get("notes"), list): raise TowerError("board needs 'strokes' and 'notes' lists")
        board = {**{k: v for k, v in b.items() if k not in ("background", "strokes", "notes")}, "background": BOARD_BG, "strokes": b["strokes"], "notes": b["notes"]}
        if len(json.dumps(board)) > MAX_BOARD_BYTES: raise TowerError("board too large")
        _atomic_json(d / "board.json", board)
        return 200, {"saved": True, "strokes": len(board["strokes"]), "notes": len(board["notes"])}

    def _route_chute(self, chute_id, b):
        t = self._load(); fid = b.get("floor_id")
        route_chute(t, self.root, fid, chute_id, b.get("payload"))
        c = next(c for c in t.floor(fid).outbound if c.id == chute_id)
        tf, _, tr = c.target.partition("/")
        return 200, {"routed": True, "chute": chute_id, "target": c.target,
                     "inbox": _count(self._room_dir(tf, tr) / "inbox"), "out": _count(self.root / "floors" / fid / "out" / chute_id)}

    def _run_agy(self, fid, rid, b):
        task = b.get("task")
        if not isinstance(task, str) or not task.strip(): raise TowerError("task must be a non-empty string")
        if len(task) > MAX_TASK: raise TowerError(f"task longer than {MAX_TASK} chars")
        _, d = self._need_room(self._load(), fid, rid)
        r = (self.runner or AgyRunner()).headless(d, task, timeout=AGY_TIMEOUT)
        return 200, {"returncode": r.returncode, "stdout": r.stdout[-OUT_CLIP:], "stderr": r.stderr[-OUT_CLIP:]}
