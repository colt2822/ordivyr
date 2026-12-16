use crate::{bus::{BusError, Event}, hash, id, now, schema::Definition, FLOOR};
use anyhow::{ensure, Result};
use rusqlite::{params, Connection, OptionalExtension, Row, Transaction, TransactionBehavior::Immediate};
use serde::Serialize;
use serde_json::{json, Value};
use std::{collections::BTreeMap, fs::{File, OpenOptions}, path::Path, time::Duration};

#[derive(Debug, thiserror::Error)]
pub enum StoreError {
    #[error("SQLite did not select WAL (selected {0})")]
    WalUnavailable(String),
    #[error("unsupported Flow schema version {0}")]
    UnsupportedSchema(i64),
    #[error("run {run_id} is missing the execution row for node {node_id}")]
    MissingStep { run_id: String, node_id: String },
}

pub struct Store {
    pub(crate) db: Connection,
    _lock: File,
}

#[derive(Clone, Debug, Serialize)]
pub struct Run {
    pub id: String,
    pub workflow_id: String,
    pub workflow_revision: i64,
    pub trigger_id: String,
    pub trigger: Value,
    pub state: String,
    pub replay_of_run_id: Option<String>,
    pub replay_from_node_id: Option<String>,
    pub created_at_ms: i64,
    pub started_at_ms: Option<i64>,
    pub finished_at_ms: Option<i64>,
}

#[derive(Clone, Debug, Serialize)]
pub struct Step {
    pub run_id: String,
    pub node_id: String,
    pub attempt: u32,
    pub state: String,
    pub retries_used: u32,
    pub max_retries: u32,
    pub effect: String,
    pub ready_at_ms: Option<i64>,
    pub started_at_ms: Option<i64>,
    pub finished_at_ms: Option<i64>,
    pub input: Option<Value>,
    pub output: Option<Value>,
    pub error: Option<Value>,
    pub reused_from_run_id: Option<String>,
    #[serde(skip)]
    pub(crate) key: String,
}

fn json_column(row: &Row<'_>, name: &str) -> rusqlite::Result<Option<Value>> {
    row.get::<_, Option<String>>(name)?.map(|s| serde_json::from_str(&s).map_err(|e|
        rusqlite::Error::FromSqlConversionFailure(0, rusqlite::types::Type::Text, Box::new(e))
    )).transpose()
}

pub(crate) fn read_run(row: &Row<'_>) -> rusqlite::Result<Run> {
    Ok(Run {
        id: row.get("id")?, workflow_id: row.get("workflow_id")?,
        workflow_revision: row.get("workflow_revision")?, trigger_id: row.get("trigger_id")?,
        trigger: json_column(row, "trigger_json")?.unwrap_or(Value::Null), state: row.get("state")?,
        replay_of_run_id: row.get("replay_of_run_id")?, replay_from_node_id: row.get("replay_from_node_id")?,
        created_at_ms: row.get("created_at_ms")?, started_at_ms: row.get("started_at_ms")?,
        finished_at_ms: row.get("finished_at_ms")?,
    })
}

fn read_step(row: &Row<'_>) -> rusqlite::Result<Step> {
    Ok(Step {
        run_id: row.get("run_id")?, node_id: row.get("node_id")?, attempt: row.get("attempt")?,
        state: row.get("state")?, retries_used: row.get("retries_used")?, max_retries: row.get("max_retries")?,
        effect: row.get("effect")?, key: row.get("idempotency_key")?,
        ready_at_ms: row.get("ready_at_ms")?, started_at_ms: row.get("started_at_ms")?,
        finished_at_ms: row.get("finished_at_ms")?, input: json_column(row, "input_json")?,
        output: json_column(row, "output_json")?, error: json_column(row, "error_json")?,
        reused_from_run_id: row.get("reused_from_run_id")?,
    })
}

impl Store {
    /// Open the private Flow directory and recover after taking exclusive ownership.
    #[cfg(unix)]
    pub fn open(root: impl AsRef<Path>) -> Result<Self> {
        use std::os::{fd::AsRawFd, unix::fs::{DirBuilderExt, OpenOptionsExt, MetadataExt}};
        let root = root.as_ref();
        let mut directory = std::fs::DirBuilder::new();
        directory.mode(0o700);
        match directory.create(root) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(e.into()),
        }
        let meta = std::fs::symlink_metadata(root)?;
        // SAFETY: geteuid has no arguments or memory preconditions.
        let uid = unsafe { libc::geteuid() };
        ensure!(meta.is_dir() && meta.uid() == uid && meta.mode() & 0o077 == 0, "Flow directory must be owner-only");
        let open = |name: &str| -> Result<File> {
            let file = OpenOptions::new().read(true).write(true).create(true).mode(0o600)
                .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK).open(root.join(name))?;
            let meta = file.metadata()?;
            ensure!(meta.is_file() && meta.uid() == uid && meta.mode() & 0o077 == 0, "Flow file must be owner-only");
            Ok(file)
        };
        let lock = open("engine.lock")?;
        // SAFETY: lock owns a valid descriptor for the lifetime of the store.
        if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        let database = "tower-flow.sqlite3";
        open(database)?;
        let db = Connection::open(root.join(database))?;
        db.busy_timeout(Duration::from_secs(5))?;
        let mode: String = db.query_row("PRAGMA journal_mode=WAL", [], |r| r.get(0))?;
        if !mode.eq_ignore_ascii_case("wal") {
            return Err(StoreError::WalUnavailable(mode).into());
        }
        db.execute_batch("PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;")?;
        let version: i64 = db.query_row("PRAGMA user_version", [], |r| r.get(0))?;
        if !matches!(version, 0 | 1) {
            return Err(StoreError::UnsupportedSchema(version).into());
        }
        if version == 0 { db.execute_batch(include_str!("migration.sql"))?; }
        let mut store = Self { db, _lock: lock };
        store.recover()?;
        Ok(store)
    }

    #[cfg(not(unix))]
    pub fn open(_root: impl AsRef<Path>) -> Result<Self> {
        anyhow::bail!("Flow storage requires Unix file locking")
    }

    pub(crate) fn write<T>(&mut self, f: impl FnOnce(&Transaction<'_>) -> Result<T>) -> Result<T> {
        let tx = self.db.transaction_with_behavior(Immediate)?;
        let result = f(&tx)?;
        tx.commit()?;
        Ok(result)
    }

    pub fn run(&self, run_id: &str) -> Result<Run> { get_run(&self.db, run_id) }

    pub fn steps(&self, run_id: &str) -> Result<Vec<Step>> { steps(&self.db, run_id) }

    pub fn events(&self, run_id: &str, after: i64) -> Result<Vec<(i64, String, Value)>> {
        let mut stmt = self.db.prepare("SELECT seq,kind,payload_json FROM floor_events WHERE run_id=?1 AND seq>?2 ORDER BY seq LIMIT 100")?;
        let rows = stmt.query_map(params![run_id, after], |r| Ok((r.get(0)?, r.get(1)?, json_column(r, "payload_json")?.unwrap_or(Value::Null))))?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    }

    fn recover(&mut self) -> Result<()> {
        self.write(|tx| {
            let abandoned = query_steps(tx, "SELECT * FROM step_executions WHERE state='RUNNING' ORDER BY run_id,node_id", [])?;
            let mut stmt = tx.prepare("SELECT id FROM workflow_runs WHERE state='RUNNING' ORDER BY id")?;
            let running = stmt.query_map([], |row| row.get::<_, String>(0))?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            drop(stmt);
            let mut runs = BTreeMap::new();
            for run_id in running {
                let definition = definition_for(tx, &get_run(tx, &run_id)?)?.0;
                runs.insert(run_id, definition);
            }
            for step in abandoned {
                let revision = runs.get(&step.run_id)
                    .ok_or_else(|| anyhow::anyhow!("running step has no running workflow run"))?;
                let node = revision.nodes.iter().find(|n| n.id == step.node_id).ok_or_else(|| anyhow::anyhow!("orphaned node"))?;
                let retry = step.effect != "UNSAFE" && step.retries_used < step.max_retries;
                let state = if retry { "INTERRUPTED" } else if step.effect == "PURE" { "FAILED" } else { "NEEDS_REVIEW" };
                tx.execute("UPDATE step_executions SET state=?4,claim_token=NULL,finished_at_ms=?5,error_json=?6 WHERE run_id=?1 AND node_id=?2 AND attempt=?3",
                    params![step.run_id, step.node_id, step.attempt, state, now(), json!({"message":"engine interrupted"}).to_string()])?;
                step_event(tx, &step.run_id, &step.node_id, step.attempt)?;
                if retry { schedule_retry(tx, &step, &node.retry)?; }
            }
            for (run_id, definition) in runs { settle(tx, &run_id, &definition)?; }
            Ok(())
        })
    }
}

pub(crate) fn get_run(db: &Connection, id: &str) -> Result<Run> {
    Ok(db.query_row("SELECT * FROM workflow_runs WHERE id=?1", [id], read_run)?)
}
pub(crate) fn definition_for(db: &Connection, run: &Run) -> Result<(Definition, Value)> {
    load_revision(db, &run.workflow_id, run.workflow_revision)
}
pub(crate) fn load_revision(db: &Connection, workflow: &str, revision: i64) -> Result<(Definition, Value)> {
    let mut stored = db.query_row("SELECT definition_json FROM workflows WHERE id=?1 AND revision=?2",
        params![workflow, revision], |r| json_column(r, "definition_json"))?
        .ok_or_else(|| anyhow::anyhow!("missing workflow"))?;
    let hashes = stored.as_object_mut().and_then(|o| o.remove("profile_hashes")).unwrap_or(Value::Null);
    Ok((serde_json::from_value(stored)?, hashes))
}
pub(crate) fn steps(db: &Connection, run: &str) -> Result<Vec<Step>> {
    query_steps(db, "SELECT * FROM step_executions WHERE run_id=?1 ORDER BY node_id,attempt", [run])
}
pub(crate) fn query_steps(db: &Connection, sql: &str, bindings: impl rusqlite::Params) -> Result<Vec<Step>> {
    let mut stmt = db.prepare(sql)?;
    let rows = stmt.query_map(bindings, read_step)?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}
pub(crate) fn latest(db: &Connection, run: &str) -> Result<BTreeMap<String, Step>> {
    Ok(steps(db, run)?.into_iter().map(|step| (step.node_id.clone(), step)).collect())
}

fn event(db: &Connection, kind: &str, topic: &str, run: &str, node: Option<(&str,u32)>, payload: Value) -> Result<()> {
    db.execute("INSERT INTO floor_events(kind,source_floor_id,topic,schema_version,run_id,node_id,attempt,idempotency_key,request_sha256,payload_json,created_at_ms)
        VALUES(?1,?2,?3,1,?4,?5,?6,?7,?8,?9,?10)",
        params![kind,FLOOR,topic,run,node.map(|n| n.0),node.map(|n| n.1),id()?,hash(&payload),payload.to_string(),now()])?;
    Ok(())
}
pub(crate) fn run_event(db: &Connection, run: &str) -> Result<()> {
    event(db, "RUN", "run", run, None, json!(get_run(db, run)?))
}
pub(crate) fn step_event(db: &Connection, run: &str, node: &str, attempt: u32) -> Result<()> {
    let step = db.query_row("SELECT * FROM step_executions WHERE run_id=?1 AND node_id=?2 AND attempt=?3",
        params![run,node,attempt], read_step)?;
    event(db, "STEP", "step", run, Some((node,attempt)), json!(step))
}

pub(crate) fn schedule_retry(db: &Connection, step: &Step, policy: &crate::schema::Retry) -> Result<()> {
    let delay = policy.max_ms.min(policy.base_ms * (1_i64 << step.retries_used));
    db.execute("INSERT INTO step_executions(run_id,node_id,attempt,state,retries_used,max_retries,idempotency_key,effect,ready_at_ms,input_json)
        SELECT run_id,node_id,attempt+1,'RETRY_WAIT',retries_used+1,max_retries,idempotency_key,effect,?4,input_json
        FROM step_executions WHERE run_id=?1 AND node_id=?2 AND attempt=?3",
        params![step.run_id,step.node_id,step.attempt,now()+delay])?;
    step_event(db, &step.run_id, &step.node_id, step.attempt+1)
}

pub(crate) fn settled(state: &str) -> bool {
    matches!(state, "SUCCEEDED" | "FAILED" | "NEEDS_REVIEW" | "SKIPPED")
}

fn edge_active(edge: &crate::schema::Edge, step: &Step) -> bool {
    step.state == "SUCCEEDED" && match edge.on.as_str() {
        "success" => true,
        "true" | "false" => step.output.as_ref().and_then(|v| v["value"].as_bool()) == Some(edge.on == "true"),
        case => step.output.as_ref().is_some_and(|v| v["case"] == case),
    }
}

pub(crate) fn eligibility(definition: &Definition, node: &str, steps: &BTreeMap<String,Step>) -> Option<bool> {
    let mut active = false;
    let mut blocked = false;
    let mut root = true;
    for edge in definition.edges.iter().filter(|edge| edge.to == node) {
        root = false;
        let parent = steps.get(&edge.from)?;
        if !settled(&parent.state) { return None; }
        blocked |= matches!(parent.state.as_str(), "FAILED" | "NEEDS_REVIEW");
        active |= edge_active(edge, parent);
    }
    Some(root || (active && !blocked))
}

pub(crate) fn settle(db: &Connection, run: &str, definition: &Definition) -> Result<()> {
    let mut all = latest(db, run)?;
    for node in &definition.nodes {
        if !all.contains_key(&node.id) {
            return Err(StoreError::MissingStep { run_id: run.to_owned(), node_id: node.id.clone() }.into());
        }
    }
    loop {
        let mut changed = false;
        for node in &definition.nodes {
            if all[&node.id].state != "PENDING" { continue; }
            let Some(ready) = eligibility(definition, &node.id, &all) else { continue };
            let at = now();
            let state = if ready { "READY" } else { "SKIPPED" };
            let step = all.get_mut(&node.id).ok_or_else(|| StoreError::MissingStep {
                run_id: run.to_owned(), node_id: node.id.clone(),
            })?;
            db.execute("UPDATE step_executions SET state=?4,ready_at_ms=?5,finished_at_ms=?6 WHERE run_id=?1 AND node_id=?2 AND attempt=?3",
                params![run,node.id,step.attempt,state,ready.then_some(at),(!ready).then_some(at)])?;
            step_event(db, run, &node.id, step.attempt)?;
            step.state = state.into();
            changed = true;
        }
        if !changed { break; }
    }
    if all.values().all(|s| settled(&s.state)) {
        let state = if all.values().any(|s| s.state == "NEEDS_REVIEW") { "NEEDS_REVIEW" }
            else if all.values().any(|s| s.state == "FAILED") { "FAILED" } else { "SUCCEEDED" };
        if db.execute("UPDATE workflow_runs SET state=?2,finished_at_ms=?3 WHERE id=?1 AND state IN ('QUEUED','RUNNING')",
            params![run,state,now()])? == 1 { run_event(db, run)?; }
    }
    Ok(())
}

pub(crate) fn bus_insert(db: &Connection, event: &Event, key: &str) -> Result<i64> {
    event.validate()?;
    let payload = json!(event);
    let fingerprint = hash(&payload);
    if let Some((seq, old)) = db.query_row("SELECT seq,request_sha256 FROM floor_events WHERE kind='BUS' AND source_floor_id=?1 AND idempotency_key=?2",
        params![event.source_floor_id,key], |r| Ok((r.get(0)?,r.get::<_,String>(1)?))).optional()? {
        ensure!(old == fingerprint, "bus idempotency conflict");
        return Ok(seq);
    }
    // Route identity is tracked durably across restarts and across fresh run IDs.
    let seen: bool = db.query_row("SELECT EXISTS(SELECT 1 FROM floor_events WHERE kind='BUS' AND source_floor_id=?1 AND target_floor_id=?2 AND topic=?3 AND schema_version=?4 AND json_extract(payload_json,'$.correlation_id')=?5)",
        params![event.source_floor_id,event.target_floor_id,event.topic,event.version,event.correlation_id], |r| r.get(0))?;
    if seen {
        return Err(BusError::RepeatedRoute.into());
    }
    db.execute("INSERT INTO floor_events(kind,source_floor_id,target_floor_id,topic,schema_version,idempotency_key,request_sha256,payload_json,created_at_ms)
        VALUES('BUS',?1,?2,?3,?4,?5,?6,?7,?8)",
        params![event.source_floor_id,event.target_floor_id,event.topic,event.version,key,fingerprint,payload.to_string(),now()])?;
    Ok(db.last_insert_rowid())
}
