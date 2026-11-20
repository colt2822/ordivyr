"""SQLite for drawings (boards), runs and user templates used by the standalone Canvas."""
from __future__ import annotations
import json, sqlite3, time, uuid
from .. import core
from pathlib import Path


class Store:
    def __init__(self, path):
        self.path = Path(path); self.path.parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS boards(board_id TEXT PRIMARY KEY,name TEXT,doc TEXT NOT NULL,version INTEGER NOT NULL,updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY,board_id TEXT NOT NULL,goal_id TEXT,mission TEXT,status TEXT NOT NULL,started REAL NOT NULL,stopped REAL,snapshot TEXT);
        CREATE TABLE IF NOT EXISTS run_tasks(run_id TEXT NOT NULL,agent_id TEXT NOT NULL,task_id TEXT NOT NULL,PRIMARY KEY(run_id,agent_id));
        CREATE TABLE IF NOT EXISTS work_items(item_id TEXT PRIMARY KEY,board_id TEXT NOT NULL,run_id TEXT NOT NULL,task_id TEXT UNIQUE NOT NULL,agent_id TEXT NOT NULL,
            origin TEXT NOT NULL,depth INTEGER NOT NULL DEFAULT 0,lineage TEXT NOT NULL DEFAULT '[]',hunt_id TEXT,chain_id TEXT,tried TEXT NOT NULL DEFAULT '[]',superseded INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS gambit_log(log_id INTEGER PRIMARY KEY AUTOINCREMENT,board_id TEXT NOT NULL,run_id TEXT NOT NULL,rule_id TEXT NOT NULL,agent_id TEXT NOT NULL,item_id TEXT NOT NULL,
            trigger TEXT NOT NULL,action TEXT NOT NULL,status TEXT NOT NULL,reason TEXT NOT NULL DEFAULT '',detail TEXT NOT NULL DEFAULT '{}',at REAL NOT NULL,UNIQUE(rule_id,item_id,trigger));
        CREATE TABLE IF NOT EXISTS hunts(hunt_id TEXT PRIMARY KEY,board_id TEXT NOT NULL,task_id TEXT UNIQUE,doc TEXT NOT NULL,status TEXT NOT NULL,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS board_events(id INTEGER PRIMARY KEY AUTOINCREMENT,board_id TEXT NOT NULL,run_id TEXT,name TEXT NOT NULL,payload TEXT NOT NULL DEFAULT '{}',at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS flags(board_id TEXT NOT NULL,run_id TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(board_id,run_id,key));
        CREATE TABLE IF NOT EXISTS templates(key TEXT PRIMARY KEY,title TEXT,description TEXT,doc TEXT NOT NULL,created REAL NOT NULL);
        """)

    # boards ------------------------------------------------------------
    def list_boards(self):
        return [dict(r) for r in self.c.execute("SELECT board_id,name,version,updated FROM boards ORDER BY updated DESC")]

    def create_board(self, doc):
        bid = "B-" + uuid.uuid4().hex[:8].upper(); doc["version"] = 1
        self.c.execute("INSERT INTO boards VALUES(?,?,?,?,?)", (bid, doc.get("name"), json.dumps(doc), 1, time.time()))
        return bid

    def get_board(self, bid):
        r = self.c.execute("SELECT * FROM boards WHERE board_id=?", (bid,)).fetchone()
        if not r: return None
        d = json.loads(r["doc"]); d["version"] = r["version"]; d["board_id"] = bid
        return core.normalize(d)

    @staticmethod
    def _live_terminals(doc):
        """Ids of LIVE terminal nodes (look.shape == terminal, no agent tools): each one owns a tmux session that outlives the browser."""
        return {a["id"] for a in (doc or {}).get("agents", []) if (a.get("look") or {}).get("shape") == "terminal" and not a.get("tools")}

    def save_board(self, bid, doc, expect_version):
        """Optimistic compare-and-set. Returns the new version or raises ValueError on conflict."""
        doc = core.sanitize_looks({k: v for k, v in doc.items() if k not in ("board_id",)})
        row = self.c.execute("SELECT doc FROM boards WHERE board_id=?", (bid,)).fetchone(); before = self._live_terminals(json.loads(row["doc"])) if row else set()
        new = expect_version + 1; doc["version"] = new
        cur = self.c.execute("UPDATE boards SET name=?,doc=?,version=?,updated=? WHERE board_id=? AND version=?",
                             (doc.get("name"), json.dumps(doc), new, time.time(), bid, expect_version))
        if cur.rowcount != 1:
            raise ValueError("board changed elsewhere; reload before saving")
        removed = before - self._live_terminals(doc)
        if removed: self._end_terminals(bid, removed)       # a deleted terminal node must not leave its shell (and its background jobs) running forever
        return new

    @staticmethod
    def _end_terminals(bid, nodes=None):
        return                                  # no terminal sessions in the standalone canvas

    def delete_board(self, bid):
        self.c.execute("DELETE FROM boards WHERE board_id=?", (bid,))
        self._end_terminals(bid)

    # runs --------------------------------------------------------------
    def create_run(self, bid, goal_id, mission, snapshot):
        rid = "R-" + uuid.uuid4().hex[:8].upper()
        self.c.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,NULL,?)", (rid, bid, goal_id, mission, "RUNNING", time.time(), json.dumps(snapshot)))
        return rid

    def map_task(self, rid, agent_id, task_id):
        self.c.execute("INSERT OR REPLACE INTO run_tasks VALUES(?,?,?)", (rid, agent_id, task_id))

    def run(self, rid):
        r = self.c.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
        if not r: return None
        d = dict(r); d["snapshot"] = json.loads(d["snapshot"] or "{}")
        d["tasks"] = {x["agent_id"]: x["task_id"] for x in self.c.execute("SELECT agent_id,task_id FROM run_tasks WHERE run_id=?", (rid,))}
        return d

    def latest_run(self, bid):
        r = self.c.execute("SELECT run_id FROM runs WHERE board_id=? ORDER BY started DESC LIMIT 1", (bid,)).fetchone()
        return self.run(r["run_id"]) if r else None

    def live_run(self, bid):
        """Latest run that has not been stopped: the room is 'live' (Hunt Board + Gambits operate) until Stop."""
        r = self.c.execute("SELECT run_id FROM runs WHERE board_id=? AND status!='STOPPED' ORDER BY started DESC LIMIT 1", (bid,)).fetchone()
        return self.run(r["run_id"]) if r else None

    def set_run_status(self, rid, status):
        self.c.execute("UPDATE runs SET status=?,stopped=CASE WHEN ? IN ('STOPPED','DONE') THEN ? ELSE stopped END WHERE run_id=?", (status, status, time.time(), rid))

    # templates ---------------------------------------------------------
    def save_template(self, key, title, desc, doc):
        self.c.execute("INSERT OR REPLACE INTO templates VALUES(?,?,?,?,?)", (key, title, desc, json.dumps(doc), time.time()))

    def templates(self):
        return {r["key"]: {"key": r["key"], "title": r["title"], "description": r["description"], "board": json.loads(r["doc"]), "user": True}
                for r in self.c.execute("SELECT * FROM templates ORDER BY created DESC")}

    def delete_template(self, key):
        self.c.execute("DELETE FROM templates WHERE key=?", (key,))

    # work items (every Floor task Cloud Room is accountable for) --------------------------
    def add_item(self, bid, rid, task_id, agent_id, origin, depth=0, lineage=None, hunt_id=None, chain_id=None, tried=None):
        iid = "W-" + uuid.uuid4().hex[:8].upper()
        self.c.execute("INSERT INTO work_items VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?)", (iid, bid, rid, task_id, agent_id, origin, depth, json.dumps(lineage or [agent_id]), hunt_id, chain_id or iid, json.dumps(tried or []), time.time()))
        return iid

    @staticmethod
    def _item(r):
        d = dict(r); d["lineage"] = json.loads(d["lineage"]); d["tried"] = json.loads(d["tried"]); return d

    def items(self, rid, agent_id=None, include_superseded=False):
        q = "SELECT * FROM work_items WHERE run_id=?" + ("" if include_superseded else " AND superseded=0") + (" AND agent_id=?" if agent_id else "") + " ORDER BY created"
        return [self._item(r) for r in self.c.execute(q, (rid, agent_id) if agent_id else (rid,))]

    def item_by_task(self, task_id):
        r = self.c.execute("SELECT * FROM work_items WHERE task_id=?", (task_id,)).fetchone(); return self._item(r) if r else None

    def item(self, iid):
        r = self.c.execute("SELECT * FROM work_items WHERE item_id=?", (iid,)).fetchone(); return self._item(r) if r else None

    def supersede(self, iid): self.c.execute("UPDATE work_items SET superseded=1 WHERE item_id=?", (iid,))

    # gambit audit log ---------------------------------------------------------------------
    def log_get(self, rule_id, item_id, trigger):
        r = self.c.execute("SELECT * FROM gambit_log WHERE rule_id=? AND item_id=? AND trigger=?", (rule_id, item_id, trigger)).fetchone(); return dict(r) if r else None

    def log_put(self, bid, rid, rule_id, agent_id, item_id, trigger, action, status, reason="", detail=None):
        self.c.execute("""INSERT INTO gambit_log(board_id,run_id,rule_id,agent_id,item_id,trigger,action,status,reason,detail,at) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(rule_id,item_id,trigger) DO UPDATE SET status=excluded.status,reason=excluded.reason,detail=excluded.detail,at=excluded.at""",
            (bid, rid, rule_id, agent_id, item_id, trigger, json.dumps(action), status, reason, json.dumps(detail or {}), time.time()))

    def log_status(self, log_id, status, reason=""):
        self.c.execute("UPDATE gambit_log SET status=?,reason=?,at=? WHERE log_id=?", (status, reason, time.time(), log_id))

    def log_row(self, log_id):
        r = self.c.execute("SELECT * FROM gambit_log WHERE log_id=?", (log_id,)).fetchone(); return dict(r) if r else None

    def log(self, bid, limit=100, run_id=None):
        q = "SELECT * FROM gambit_log WHERE board_id=?" + (" AND run_id=?" if run_id else "") + " ORDER BY log_id DESC LIMIT ?"
        rows = [dict(r) for r in self.c.execute(q, (bid, run_id, limit) if run_id else (bid, limit))]
        for r in rows: r["action"] = json.loads(r["action"]); r["detail"] = json.loads(r["detail"])
        return rows

    def count_fired(self, rid, statuses=("FIRED",), prefix=None):
        q = f"SELECT count(*) FROM gambit_log WHERE run_id=? AND status IN ({','.join('?'*len(statuses))})" + (" AND rule_id LIKE ?" if prefix else "")
        return self.c.execute(q, (rid, *statuses, *( [prefix + '%'] if prefix else []))).fetchone()[0]

    # hunts --------------------------------------------------------------------------------
    def put_hunt(self, hid, bid, task_id, doc, status):
        self.c.execute("INSERT OR REPLACE INTO hunts VALUES(?,?,?,?,?,COALESCE((SELECT created FROM hunts WHERE hunt_id=?),?))", (hid, bid, task_id, json.dumps(doc), status, hid, time.time()))

    def hunts(self, bid):
        out = []
        for r in self.c.execute("SELECT * FROM hunts WHERE board_id=? ORDER BY created", (bid,)):
            d = json.loads(r["doc"]); d.update(hunt_id=r["hunt_id"], task_id=r["task_id"], status=r["status"], created=r["created"]); out.append(d)
        return out

    def hunt(self, hid):
        r = self.c.execute("SELECT * FROM hunts WHERE hunt_id=?", (hid,)).fetchone()
        if not r: return None
        d = json.loads(r["doc"]); d.update(hunt_id=r["hunt_id"], board_id=r["board_id"], task_id=r["task_id"], status=r["status"], created=r["created"]); return d

    # events + flags -------------------------------------------------------------------------
    def emit(self, bid, rid, name, payload=None):
        self.c.execute("INSERT INTO board_events(board_id,run_id,name,payload,at) VALUES(?,?,?,?,?)", (bid, rid, name, json.dumps(payload or {}), time.time()))

    def events(self, bid, rid): return {r[0] for r in self.c.execute("SELECT name FROM board_events WHERE board_id=? AND (run_id=? OR run_id IS NULL)", (bid, rid))}

    def set_flag(self, bid, rid, key, value="1"):
        self.c.execute("INSERT OR REPLACE INTO flags VALUES(?,?,?,?,?)", (bid, rid, key, value, time.time()))

    def flag(self, bid, rid, key):
        r = self.c.execute("SELECT value FROM flags WHERE board_id=? AND run_id=? AND key=?", (bid, rid, key)).fetchone(); return r[0] if r else None
