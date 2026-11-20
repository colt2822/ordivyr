"""Durable run identities and progress for the existing BoardRunner."""
import hashlib
from contextlib import contextmanager
import json
import sqlite3
import threading
import time

from .boards import BoardError, BoardRunner, validate_board
from .placement import task_key, resource_constraints


class Runs:
    def __init__(self, host):
        self.host = host
        self.lock = threading.RLock()
        self.active = {}
        with self.db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS canvas_runs (id TEXT PRIMARY KEY, board TEXT, spec TEXT, digest TEXT, report TEXT, updated REAL)")

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.host.home / "board-runs.db", timeout=30)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def get(self, rid):
        with self.lock, self.db() as c:
            row = c.execute("SELECT spec,report FROM canvas_runs WHERE id=?", (rid,)).fetchone()
            if not row:
                raise BoardError("Unknown drawing run")
            spec, report = map(json.loads, row)
            if report["state"] == "running" and rid not in self.active:
                report["state"] = "interrupted"
            if report["state"] in ("running", "interrupted"):
                for step in spec["board"]["steps"]:
                    task = self.host.store._conn().execute("SELECT id,state,failure,result,payload FROM tasks WHERE idem_key=?", (task_key(rid, step),)).fetchone()
                    if task:
                        report["steps"][step["id"]] = {"task": task["id"], "state": task["state"], "error": task["failure"]}
                        configured = json.loads(task['payload'])['agent']
                        report['steps'][step['id']].update(endpoint=configured['endpoint'], model=configured['model'])
                        if task['state'] == 'queued' and step.get('resource'):
                            resource = step['resource']
                            busy = self.host.store.active_of(resource['tenant']) > 0
                            report['steps'][step['id']]['waiting_for'] = ('GPU ' + resource['gpu_name'] if resource['kind'] == 'gpu' else 'local endpoint slot') if busy else 'a worker'
            if spec['board'].get('scoped_budget'):
                report['spending'] = self.host.gw.scope_usage('canvas:' + rid)
                report['cost_usd'] = None if report['spending']['unsettled_requests'] else report['spending']['recorded_usd']
            return report

    def latest(self, bid):
        with self.db() as c:
            row = c.execute("SELECT id FROM canvas_runs WHERE board=? ORDER BY updated DESC LIMIT 1", (bid,)).fetchone()
        return self.get(row[0]) if row else None

    def _step_task(self, rid, bid, sid):
        with self.db() as c:
            row = c.execute('SELECT spec,board FROM canvas_runs WHERE id=?', (rid,)).fetchone()
        if not row or row[1] != bid: raise BoardError('Unknown drawing run')
        step = next((s for s in json.loads(row[0])['board']['steps'] if s['id'] == sid), None)
        if not step: raise BoardError('Unknown drawing step')
        task = self.host.store._conn().execute('SELECT id FROM tasks WHERE idem_key=?', (task_key(rid, step),)).fetchone()
        return self.host.store.get(task[0]) if task else None

    def step_results(self, rid, bid, sid, after=0):
        from .results import list_files
        task = self._step_task(rid, bid, sid)
        if not task: return {'state': 'pending', 'logs': [], 'files': [], 'next_after': 0, 'has_more': False}
        # Tool output is paged across attempts; only the committed attempt's files
        # are offered as results. Failed/interrupted work never looks completed.
        # Bound in SQL, before decoding: tool arguments may contain an entire
        # generated file and must not make a results page arbitrarily large.
        rows = self.host.store._conn().execute('''SELECT id,fence,ts,substr(tool,1,200) AS tool,
            CASE WHEN length(args)<=8192 THEN args ELSE NULL END AS args,
            length(args)>8192 AS args_truncated, substr(output,1,4000) AS output,
            length(output)>4000 AS output_truncated FROM outputs
            WHERE task_id=? AND id>? ORDER BY id LIMIT 51''', (task['id'], max(0, int(after))))
        logs = [{**dict(r), 'args': json.loads(r['args']) if r['args'] else None} for r in rows]
        more = len(logs) > 50; logs = logs[:50]
        files = list_files(self.host.home, task) if task['state'] == 'completed' else {'files': [], 'available': False}
        return {**files, 'state': task['state'], 'attempt': task['attempt'], 'fence': task['fence'],
                'error': task.get('failure'), 'logs': logs,
                'next_after': logs[-1]['id'] if logs else max(0, int(after)), 'has_more': more}

    def result_file(self, rid, bid, sid, path, expected):
        from .results import read_file
        task = self._step_task(rid, bid, sid)
        if not task or task['state'] != 'completed': raise BoardError('Only a completed step has result files')
        result = read_file(self.host.home, task, path, expected)
        current = self._step_task(rid, bid, sid)
        if current['state'] != 'completed' or current['fence'] != task['fence']:
            raise BoardError('Step changed; refresh results')
        return result

    def _save(self, rid, report):
        with self.db() as c:
            c.execute("UPDATE canvas_runs SET report=?,updated=? WHERE id=?", (json.dumps(report), time.time(), rid))

    def start(self, board, rid, timeout=900):
        frozen = self.host.agents.list()
        validate_board(board, {a["id"]: a for a in frozen})
        # Persist only referenced agents; unrelated edits cannot change run identity.
        frozen = [a for a in frozen if a["id"] in {s["agent"] for s in board["steps"]}]
        if board.get('agent_bindings') is not None and {a['id']: a for a in frozen} != board['agent_bindings']:
            raise BoardError('Agent configuration changed; check the setup again')
        spec = {"board": board, "agents": frozen}
        raw = json.dumps(spec, sort_keys=True)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        with self.lock, self.db() as c:
            row = c.execute("SELECT digest FROM canvas_runs WHERE id=?", (rid,)).fetchone()
            if row:
                if row[0] != digest:
                    raise BoardError("Run identity conflicts with changed drawing or agent configuration")
                return {"run_id": rid, "report": self.get(rid)}
            previous = self.latest(board["id"])
            if previous and previous["state"] in ("running", "interrupted"):
                raise BoardError("Resume or cancel the existing drawing run before starting another")
            report = {"run_id": rid, "board": board["id"], "state": "running",
                      "steps": {s["id"]: {"state": "pending"} for s in board["steps"]}}
            c.execute("INSERT INTO canvas_runs VALUES(?,?,?,?,?,?)", (rid, board["id"], raw, digest, json.dumps(report), time.time()))
        self._launch(rid, spec, timeout)
        return {"run_id": rid}

    def resume(self, rid, bid, timeout=900):
        with self.lock, self.db() as c:
            row = c.execute("SELECT spec,board FROM canvas_runs WHERE id=?", (rid,)).fetchone()
            if not row or row[1] != bid:
                raise BoardError("Unknown drawing run")
            if rid in self.active or self.get(rid)["state"] != "interrupted":
                raise BoardError("Only an interrupted run can be resumed")
            spec = json.loads(row[0])
            # Existing durable task outcomes stay authoritative. Failed or uncertain
            # attempts are never approved or retried here.
            report = self.get(rid)
            report["state"] = "running"
            self._save(rid, report)
            self._launch(rid, spec, timeout)
        return {"run_id": rid}

    def _launch(self, rid, spec, timeout):
        host = self.host
        current = host.canvas_resources() if any(s.get('resource') for s in spec['board']['steps']) else {}
        for step in spec['board']['steps']:
            resource = step.get('resource')
            if not resource: continue
            agent = next(a for a in spec['agents'] if a['id'] == step['agent'])
            now = current.get(agent['endpoint'])
            if not now or now.get('unavailable') or resource_constraints(now) != resource_constraints(resource):
                report = self.get(rid)
                report.update(state='interrupted', error='Local placement changed; restore the model or cancel and check a new setup')
                self._save(rid, report)
                raise BoardError(report['error'])
            host.store.tenant_set(resource['tenant'], max_active=resource['slots'])
        stop = threading.Event()
        with self.lock:
            if self.get(rid)["state"] not in ("running", "interrupted"): return
            self.active[rid] = stop
        host._ensure_worker()

        def go():
            try:
                class FrozenAgents:
                    def list(self):
                        return spec["agents"]

                def progress(sid, state):
                    with self.lock:
                        rep = self.get(rid)
                        rep["steps"][sid] = {"state": state}
                        self._save(rid, rep)

                result = BoardRunner(host.store, FrozenAgents(), host.gw).run(
                    spec["board"], rid, timeout=timeout, on_event=progress,
                    cancelled=stop.is_set, interrupted=host.worker_stop.is_set)
                result["state"] = "done" if result["ok"] else "cancelled" if stop.is_set() else "interrupted" if host.worker_stop.is_set() else "failed"
                self._save(rid, result)
            except Exception as exc:
                rep = self.get(rid)
                rep.update(state="error", error=str(exc))
                self._save(rid, rep)
            finally:
                with self.lock:
                    self.active.pop(rid, None)

        threading.Thread(target=go, daemon=True, name="canvas-" + rid).start()

    def cancel(self, rid, bid):
        with self.lock, self.db() as c:
            row = c.execute("SELECT spec,board FROM canvas_runs WHERE id=?", (rid,)).fetchone()
            if not row or row[1] != bid:
                raise BoardError("Unknown drawing run")
            if self.get(rid)["state"] not in ("running", "interrupted"):
                raise BoardError("Only a running or interrupted run can be cancelled")
            if rid in self.active:
                self.active[rid].set()
            rep = self.get(rid)
            rep["state"] = "cancelled"
            self._save(rid, rep)
            spec = json.loads(row[0])
            for step in spec["board"]["steps"]:
                task = self.host.store._conn().execute("SELECT id FROM tasks WHERE idem_key=?", (task_key(rid, step),)).fetchone()
                if task: self.host.store.cancel(task[0])
        return {"run_id": rid, "state": "cancelled"}
