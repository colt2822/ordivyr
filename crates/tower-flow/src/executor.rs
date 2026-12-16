use crate::{
    bus::Event, hash, id, limit, now,
    nodes::{self, Failure, NodeAdapter, NodeContext, Profiles},
    schema::{Definition, Node, Trigger},
    store::{self, Run, Step, Store},
    valid_key,
};
use anyhow::{anyhow, ensure, Result};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
    sync::{Arc, Mutex, MutexGuard},
    time::Duration,
};
use tokio::{sync::Semaphore, task::JoinSet};

type LogSink = dyn Fn(&str, &str, &str, &str) + Send + Sync;

pub struct Executor {
    store: Mutex<Store>,
    profiles: Profiles,
    room: PathBuf,
    permits: Arc<Semaphore>,
    driver: tokio::sync::Mutex<()>,
    log: Arc<LogSink>,
}

struct Claim {
    step: Step,
    node: Node,
    definition: Definition,
    token: String,
    input: Value,
}

enum Outcome {
    Output(Value),
    Emit(Event),
    Failed(Failure),
}

impl Executor {
    pub fn open(root: impl AsRef<Path>, room: impl Into<PathBuf>) -> Result<Self> {
        let profiles = Profiles::load(root.as_ref())?;
        Ok(Self::new(Store::open(root)?, profiles, room))
    }

    pub fn new(store: Store, profiles: Profiles, room: impl Into<PathBuf>) -> Self {
        Self {
            store: Mutex::new(store),
            profiles,
            room: room.into(),
            permits: Arc::new(Semaphore::new(4)),
            driver: tokio::sync::Mutex::new(()),
            log: Arc::new(|_, _, _, _| {}),
        }
    }

    pub fn with_log_sink(mut self, sink: impl Fn(&str, &str, &str, &str) + Send + Sync + 'static) -> Self {
        self.log = Arc::new(sink);
        self
    }

    fn store(&self) -> Result<MutexGuard<'_, Store>> {
        self.store.lock().map_err(|_| anyhow!("Flow writer unavailable"))
    }

    pub fn run(&self, run_id: &str) -> Result<Run> { self.store()?.run(run_id) }
    pub fn steps(&self, run_id: &str) -> Result<Vec<Step>> { self.store()?.steps(run_id) }
    pub fn events(&self, run_id: &str, after: i64) -> Result<Vec<(i64, String, Value)>> {
        self.store()?.events(run_id, after)
    }

    pub fn snapshot(&self, id: &str) -> Result<Value> {
        let mut store = self.store()?;
        let tx = store.db.transaction()?;
        let run = store::get_run(&tx, id)?;
        let definition = store::definition_for(&tx, &run)?.0;
        let steps = store::steps(&tx, id)?;
        let cursor: i64 = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM floor_events WHERE run_id=?1", [id], |r| r.get(0))?;
        Ok(json!({"run":run,"definition":definition,"steps":steps,"cursor":cursor.to_string()}))
    }

    pub fn list(&self, kind: &str, filter: &str, cursor: Value) -> Result<Value> {
        let store = self.store()?;
        let db = &store.db;
        let mut items: Vec<(Value, Value)> = match kind {
            "list_flows" => {
                let mut stmt = db.prepare("SELECT id,MAX(revision) FROM workflows WHERE id>?1 GROUP BY id ORDER BY id LIMIT 51")?;
                let rows = stmt.query_map([cursor.as_str().unwrap_or("")], |r| Ok((r.get::<_,String>(0)?,r.get::<_,i64>(1)?)))?;
                rows.map(|row| {
                    let (id, revision) = row?;
                    let definition = store::load_revision(db,&id,revision)?.0;
                    Ok((json!(id),json!({"id":id,"revision":revision,"definition":definition})))
                }).collect::<Result<_>>()?
            }
            "list_runs" => {
                let mut stmt = db.prepare("SELECT * FROM workflow_runs WHERE workflow_id=?1 AND
                    (?2 IS NULL OR (created_at_ms,id)<(?2,?3)) ORDER BY created_at_ms DESC,id DESC LIMIT 51")?;
                let rows = stmt.query_map(params![filter,cursor[0].as_i64(),cursor[1].as_str()], store::read_run)?;
                rows.map(|row| {
                    let run = row?;
                    Ok((json!([run.created_at_ms,run.id]),json!(run)))
                }).collect::<Result<_>>()?
            }
            "list_bus" => {
                let mut stmt = db.prepare("SELECT seq,payload_json,created_at_ms,delivered_at_ms FROM floor_events
                    WHERE kind='BUS' AND (source_floor_id=?1 OR target_floor_id=?1) AND (?2 IS NULL OR seq<?2)
                    ORDER BY seq DESC LIMIT 51")?;
                let rows = stmt.query_map(params![filter,cursor.as_i64()], |r| Ok((r.get::<_,i64>(0)?,r.get::<_,String>(1)?,r.get::<_,i64>(2)?,r.get::<_,Option<i64>>(3)?)))?;
                rows.map(|row| {
                    let (seq, raw, created, delivered) = row?;
                    let e: Event = serde_json::from_str(&raw)?;
                    Ok((json!(seq),json!({"seq":seq,"source_floor_id":e.source_floor_id,"target_floor_id":e.target_floor_id,
                        "topic":e.topic,"version":e.version,"payload":e.payload,"created_at_ms":created,"delivered_at_ms":delivered})))
                }).collect::<Result<_>>()?
            }
            _ => anyhow::bail!("unknown list operation"),
        };
        let next = if items.len() > 50 { items.pop(); items.last().unwrap().0.clone() } else { Value::Null };
        Ok(json!({"items":items.into_iter().map(|(_, item)| item).collect::<Vec<_>>(),"next_cursor":next}))
    }

    pub fn create_flow(&self, definition: Definition, expected_revision: i64, key: &str) -> Result<i64> {
        ensure!(valid_key(key), "invalid idempotency key");
        let mut value = serde_json::to_value(&definition)?;
        ensure!(value.to_string().len() <= 256 * 1024, "definition exceeds 256 KiB");
        let fingerprint = hash(&json!([&value, expected_revision]));
        let key = format!("client:{key}");
        self.store()?.write(|tx| {
            if let Some((revision, old)) = tx.query_row("SELECT revision,request_sha256 FROM workflows WHERE idempotency_key=?1", [&key],
                |r| Ok((r.get(0)?,r.get::<_,String>(1)?))).optional()? {
                ensure!(fingerprint == old, "workflow idempotency conflict");
                return Ok(revision);
            }
            definition.compile()?;
            ensure!(!nodes::has_secret(&value, &self.profiles.secrets()), "definition contains a configured credential");
            let hashes = self.profiles.keys(&definition)?;
            let digest = hash(&value);
            value["profile_hashes"] = hashes;
            let revision = current_revision(tx, &definition.id)?;
            ensure!(revision == expected_revision, "workflow revision conflict");
            tx.execute("INSERT INTO workflows VALUES(?1,?2,?3,?4,?5,?6,?7)",
                params![definition.id,revision+1,value.to_string(),digest,key,fingerprint,now()])?;
            Ok(revision + 1)
        })
    }

    pub fn trigger(&self, workflow: &str, trigger_id: &str, payload: Value, key: &str) -> Result<Run> {
        ensure!(valid_key(key) && payload.is_object(), "invalid trigger request");
        let fingerprint = hash(&json!(["trigger", trigger_id, payload]));
        let key = format!("client:{key}");
        self.store()?.write(|tx| {
            if let Some(run) = dedupe(tx, workflow, &key, &fingerprint)? { return Ok(run); }
            let payload = limit(payload)?;
            ensure!(!nodes::has_secret(&payload, &self.profiles.secrets()), "trigger contains a configured credential");
            let revision = current_revision(tx, workflow)?;
            let (definition, hashes) = load_revision(tx, workflow, revision)?;
            let trigger = definition.triggers.iter().find(|t| t.id() == trigger_id && matches!(t, Trigger::Manual {..} | Trigger::Webhook {..}))
                .ok_or_else(|| anyhow!("manual or webhook trigger unavailable"))?;
            self.check_profiles(&definition, &hashes)?;
            self.admit(tx, &definition, revision, Admission {
                trigger: envelope(trigger, payload, now()), key: &key, fingerprint: &fingerprint, replay: None,
            })
        })
    }

    fn check_profiles(&self, definition: &Definition, hashes: &Value) -> Result<()> {
        ensure!(self.profiles.keys(definition)? == *hashes, "adapter profile drift");
        Ok(())
    }

    pub fn replay(&self, run_id: &str, from: &str, confirm_effects: bool, key: &str) -> Result<Run> {
        ensure!(valid_key(key), "invalid idempotency key");
        let fingerprint = hash(&json!(["replay",run_id,from,confirm_effects]));
        let key = format!("client:{key}");
        self.store()?.write(|tx| {
            let source = store::get_run(tx, run_id)?;
            if let Some(run) = dedupe(tx, &source.workflow_id, &key, &fingerprint)? { return Ok(run); }
            ensure!(store::settled(&source.state), "source run is active");
            let (definition, hashes) = store::definition_for(tx, &source)?;
            self.check_profiles(&definition, &hashes)?;
            let ancestors = definition.compile()?;
            let steps = store::latest(tx, run_id)?;
            ensure!(definition.nodes.iter().all(|node| steps.contains_key(&node.id)), "source run is missing execution rows");
            ensure!(steps.get(from).is_some_and(|s| matches!(s.state.as_str(), "SUCCEEDED" | "FAILED")), "source node is ineligible");
            ensure!(store::eligibility(&definition, from, &steps) == Some(true), "source node has blocked predecessors");
            let reset: BTreeSet<_> = ancestors.iter().filter(|(node, parents)| node.as_str() == from || parents.contains(from))
                .map(|(node, _)| node.as_str()).collect();
            ensure!(reset.iter().all(|node| steps[*node].state != "NEEDS_REVIEW"), "replay includes an uncertain effect");
            ensure!(confirm_effects || reset.iter().all(|node| steps[*node].effect == "PURE"), "replay requires effect confirmation");
            let copies = steps.iter().filter(|(node, _)| !reset.contains(node.as_str())).map(|(node, step)| (node.as_str(), step)).collect();
            self.admit(tx, &definition, source.workflow_revision, Admission {
                trigger: source.trigger, key: &key, fingerprint: &fingerprint,
                replay: Some(Replay { run_id, from, copies }),
            })
        })
    }

    fn admit(&self, db: &Connection, definition: &Definition, revision: i64, admission: Admission<'_>) -> Result<Run> {
        let run = id()?;
        let trigger_id = nodes::string(&admission.trigger, "id")?;
        db.execute("INSERT INTO workflow_runs(id,workflow_id,workflow_revision,trigger_id,trigger_json,idempotency_key,request_sha256,state,replay_of_run_id,replay_from_node_id,created_at_ms)
            VALUES(?1,?2,?3,?4,?5,?6,?7,'QUEUED',?8,?9,?10)",
            params![run,definition.id,revision,trigger_id,admission.trigger.to_string(),admission.key,admission.fingerprint,
                admission.replay.as_ref().map(|r|r.run_id),admission.replay.as_ref().map(|r|r.from),now()])?;
        store::run_event(db, &run)?;
        for node in &definition.nodes {
            let copy = admission.replay.as_ref().and_then(|replay| replay.copies.get(node.id.as_str()).copied());
            db.execute("INSERT INTO step_executions(run_id,node_id,attempt,state,max_retries,idempotency_key,effect,input_json,output_json,error_json,reused_from_run_id,finished_at_ms)
                VALUES(?1,?2,0,?3,?4,?5,?6,?7,?8,?9,?10,?11)",
                params![run,node.id,copy.map_or("PENDING", |s| &s.state), if copy.is_some() { 0 } else { node.retry.max_retries },
                    hash(&json!([run,node.id])),nodes::effect(node,self.profiles.for_node(node)?).name(),
                    copy.and_then(|s|s.input.as_ref()).map(Value::to_string), copy.and_then(|s|s.output.as_ref()).map(Value::to_string),
                    copy.and_then(|s|s.error.as_ref()).map(Value::to_string), copy.map(|s|&s.run_id),copy.and_then(|s|s.finished_at_ms)])?;
            store::step_event(db, &run, &node.id, 0)?;
        }
        store::settle(db, &run, definition)?;
        store::get_run(db, &run)
    }

    pub fn emit(&self, event: &Event, key: &str) -> Result<i64> {
        ensure!(valid_key(key), "invalid idempotency key");
        ensure!(!nodes::has_secret(&json!(event), &self.profiles.secrets()), "bus event contains a configured credential");
        self.store()?.write(|tx| store::bus_insert(tx, event, &format!("client:{key}")))
    }

    pub fn dispatch_bus(&self) -> Result<usize> {
        self.store()?.write(|tx| {
            let mut stmt = tx.prepare("SELECT seq,payload_json,created_at_ms FROM floor_events WHERE kind='BUS' AND delivered_at_ms IS NULL ORDER BY seq LIMIT 100")?;
            let batch = stmt.query_map([], |r| Ok((r.get::<_,i64>(0)?,r.get::<_,String>(1)?,r.get::<_,i64>(2)?)))?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            let revisions = active_revisions(tx)?;
            for (seq, payload, created) in &batch {
                let event: Event = serde_json::from_str(payload)?;
                for (workflow, revision) in &revisions {
                    let (definition, hashes) = load_revision(tx, workflow, *revision)?;
                    for trigger in &definition.triggers {
                        if let Trigger::FloorEvent { source_floor_id, topic, version, .. } = trigger {
                            if !event.matches_subscription(source_floor_id, &definition.floor_id, topic, *version) {
                                continue;
                            }
                            self.check_profiles(&definition, &hashes)?;
                            let value = envelope(trigger, json!(event), *created);
                            let key = format!("bus:{seq}:{revision}:{}", trigger.id());
                            self.admit(tx, &definition, *revision, Admission { fingerprint: &hash(&value), trigger: value, key: &key, replay: None })?;
                        }
                    }
                }
                tx.execute("UPDATE floor_events SET delivered_at_ms=?2 WHERE seq=?1", params![seq,now()])?;
            }
            Ok(batch.len())
        })
    }

    /// Advance durable timers and drive queued work until all admitted runs settle.
    pub async fn drain(self: &Arc<Self>) -> Result<()> {
        let _driver = self.driver.lock().await;
        let mut jobs = JoinSet::new();
        loop {
            self.dispatch_bus()?;
            while jobs.len() < 4 {
                let Ok(permit) = Arc::clone(&self.permits).try_acquire_owned() else { break; };
                let Some(claim) = self.claim()? else { break; };
                // The driver owns every task. Cancelling it leaves claims for recovery.
                let engine = Arc::clone(self);
                jobs.spawn(async move {
                    let _permit = permit;
                    engine.execute(claim).await
                });
            }
            let active: bool = self.store()?.db.query_row("SELECT EXISTS(SELECT 1 FROM workflow_runs WHERE state IN ('QUEUED','RUNNING'))", [], |r| r.get(0))?;
            if !active && jobs.is_empty() {
                let pending: bool = self.store()?.db.query_row("SELECT EXISTS(SELECT 1 FROM floor_events WHERE kind='BUS' AND delivered_at_ms IS NULL)", [], |r| r.get(0))?;
                if !pending { return Ok(()); }
            }
            tokio::select! {
                completed = jobs.join_next(), if !jobs.is_empty() => {
                    if let Some(result) = completed { result??; }
                }
                _ = tokio::time::sleep(Duration::from_millis(20)) => {}
            }
        }
    }

    fn claim(&self) -> Result<Option<Claim>> {
        self.store()?.write(|tx| {
            let due = store::query_steps(tx, "SELECT * FROM step_executions WHERE state IN ('RETRY_WAIT','WAITING') AND ready_at_ms<=?1 ORDER BY ready_at_ms,run_id,node_id LIMIT 64", [now()])?;
            for step in due {
                let (state, output) = if step.state == "WAITING" { ("SUCCEEDED", Some(json!({"elapsed":true}).to_string())) } else { ("READY", None) };
                tx.execute("UPDATE step_executions SET state=?4,output_json=?5,finished_at_ms=?6 WHERE run_id=?1 AND node_id=?2 AND attempt=?3",
                    params![step.run_id,step.node_id,step.attempt,state,output,output.as_ref().map(|_|now())])?;
                store::step_event(tx,&step.run_id,&step.node_id,step.attempt)?;
                if output.is_some() {
                    let (def, _) = store::definition_for(tx, &store::get_run(tx,&step.run_id)?)?;
                    store::settle(tx,&step.run_id,&def)?;
                }
            }
            loop {
                let mut candidates = store::query_steps(tx, "SELECT s.* FROM step_executions s WHERE s.state='READY'
                    AND (SELECT COUNT(*) FROM step_executions r WHERE r.run_id=s.run_id AND r.state='RUNNING')<2
                    ORDER BY s.ready_at_ms,s.run_id,s.node_id LIMIT 1", [])?;
                let Some(step) = candidates.pop() else { return Ok(None); };
                let run = store::get_run(tx, &step.run_id)?;
                let (definition, hashes) = store::definition_for(tx, &run)?;
                let node = definition.nodes.iter().find(|n| n.id == step.node_id).ok_or_else(|| anyhow!("missing step node"))?.clone();
                let input = self.check_profiles(&definition, &hashes).and_then(|()| self.resolve(tx, &definition, &node, &run, &step));
                let input = match input {
                    Ok(input) => input,
                    Err(error) => {
                        let error = nodes::redact(json!({"message":error.to_string()}), &self.profiles.secrets());
                        tx.execute("UPDATE step_executions SET state='FAILED',error_json=?4,finished_at_ms=?5 WHERE run_id=?1 AND node_id=?2 AND attempt=?3",
                            params![step.run_id,step.node_id,step.attempt,error.to_string(),now()])?;
                        store::step_event(tx,&step.run_id,&step.node_id,step.attempt)?;
                        store::settle(tx,&step.run_id,&definition)?;
                        continue;
                    }
                };
                let token = id()?;
                let started = now();
                if tx.execute("UPDATE workflow_runs SET state='RUNNING',started_at_ms=?2 WHERE id=?1 AND state='QUEUED'",
                    params![run.id,started])? == 1 { store::run_event(tx,&run.id)?; }
                let delay = nodes::delay_branch::duration(&node, &input);
                let state = if delay.is_some() { "WAITING" } else { "RUNNING" };
                tx.execute("UPDATE step_executions SET state=?4,claim_token=?5,input_json=?6,started_at_ms=?7,ready_at_ms=COALESCE(?8,ready_at_ms)
                    WHERE run_id=?1 AND node_id=?2 AND attempt=?3 AND state='READY'",
                    params![step.run_id,step.node_id,step.attempt,state,delay.is_none().then_some(&token),
                        nodes::redact_input(&input).to_string(),started,delay.map(|ms|started+ms)])?;
                store::step_event(tx,&step.run_id,&step.node_id,step.attempt)?;
                if delay.is_none() { return Ok(Some(Claim { step, node, definition, token, input })); }
            }
        })
    }

    fn resolve(&self, db: &Connection, definition: &Definition, node: &Node, run: &Run, step: &Step) -> Result<Value> {
        let secrets = self.profiles.secrets();
        if let Some(input) = &step.input {
            ensure!(!nodes::has_secret(input, &secrets), "frozen input contains a configured credential");
            return Ok(input.clone());
        }
        let ancestors = definition.compile()?;
        let previous = store::latest(db, &run.id)?;
        let values = ancestors[&node.id].iter().map(|parent| {
            let step = previous.get(parent).ok_or_else(|| store::StoreError::MissingStep {
                run_id: run.id.clone(),
                node_id: parent.clone(),
            })?;
            let output = if step.state == "SUCCEEDED" { step.output.as_ref() } else { None };
            Ok((parent, json!({"state":step.state,"output":output})))
        }).collect::<Result<BTreeMap<_, _>>>()?;
        nodes::render(node, &ancestors[&node.id], &json!({"trigger":run.trigger,"steps":values}), &secrets)
    }

    async fn execute(&self, claim: Claim) -> Result<()> {
        let secrets = self.profiles.secrets();
        let result = if claim.node.kind == "floor_emit" {
            let trigger = self.run(&claim.step.run_id)?.trigger;
            match Event::from_step(&claim.input, &trigger, &claim.step.run_id) {
                Ok(event) if !nodes::has_secret(&json!(event), &secrets) => Outcome::Emit(event),
                Ok(_) => Outcome::Failed(Failure::permanent("bus event contains a configured credential")),
                Err(error) => Outcome::Failed(Failure::permanent(error)),
            }
        } else {
            let profile = self.profiles.for_node(&claim.node)?;
            let context = NodeContext {
                input: &claim.input,
                profile,
                effect_key: &claim.step.key,
                room: &self.room,
                secrets: &secrets,
            };
            let work = claim.node.execute(context, |stream, text| {
                self.record_cli_output(&claim, stream, text)?;
                (self.log)(&claim.step.run_id, &claim.node.id, stream, text);
                Ok(())
            });
            match tokio::time::timeout(Duration::from_millis(claim.node.timeout_ms), work).await {
                Ok(Ok(value)) => match limit(nodes::redact(value,&secrets)) {
                    Ok(value) => Outcome::Output(value),
                    Err(error) => Outcome::Failed(Failure::permanent(error)),
                },
                Ok(Err(error)) => Outcome::Failed(error),
                Err(_) => Outcome::Failed(Failure::transient("adapter timed out")),
            }
        };
        self.complete(&claim, result, &secrets)
    }

    fn record_cli_output(&self, claim: &Claim, stream: &str, text: &str) -> Result<()> {
        let path = match stream {
            "stdout" => "$.stdout",
            "stderr" => "$.stderr",
            _ => anyhow::bail!("invalid CLI stream"),
        };
        let step = &claim.step;
        self.store()?.write(|tx| {
            let updated = tx.execute(
                "UPDATE step_executions
                 SET output_json=json_set(COALESCE(output_json,'{}'),?5,?6)
                 WHERE run_id=?1 AND node_id=?2 AND attempt=?3 AND claim_token=?4 AND state='RUNNING'",
                params![step.run_id,step.node_id,step.attempt,claim.token,path,text],
            )?;
            ensure!(updated == 1, "CLI claim is no longer active");
            store::step_event(tx, &step.run_id, &step.node_id, step.attempt)
        })
    }

    fn complete(&self, claim: &Claim, result: Outcome, secrets: &[String]) -> Result<()> {
        let step = &claim.step;
        self.store()?.write(|tx| {
            let current: bool = tx.query_row("SELECT EXISTS(SELECT 1 FROM step_executions WHERE run_id=?1 AND node_id=?2 AND attempt=?3 AND state='RUNNING' AND claim_token=?4)",
                params![step.run_id,step.node_id,step.attempt,claim.token], |r|r.get(0))?;
            if !current { return Ok(()); }
            let result = match result {
                Outcome::Emit(event) => match store::bus_insert(tx,&event,&format!("step:{}",step.key)) {
                    Ok(seq) => Outcome::Output(json!({"seq":seq})),
                    Err(error) if error.downcast_ref::<rusqlite::Error>().is_some() => return Err(error),
                    Err(error) => Outcome::Failed(Failure::permanent(error)),
                },
                result => result,
            };
            let (state, output, error, retry) = match result {
                Outcome::Output(output) => ("SUCCEEDED",Some(output),None,false),
                Outcome::Failed(failure) => {
                    let retry = failure.transient && step.effect != "UNSAFE" && step.retries_used < step.max_retries;
                    let state = if failure.uncertain && !retry && step.effect != "PURE" { "NEEDS_REVIEW" } else { "FAILED" };
                    (state,None,Some(nodes::redact(json!({"message":failure.message}),secrets)),retry)
                }
                Outcome::Emit(_) => anyhow::bail!("bus result was not finalized"),
            };
            tx.execute("UPDATE step_executions SET state=?5,claim_token=NULL,output_json=COALESCE(?6,output_json),error_json=?7,finished_at_ms=?8
                WHERE run_id=?1 AND node_id=?2 AND attempt=?3 AND claim_token=?4",
                params![step.run_id,step.node_id,step.attempt,claim.token,state,output.map(|v|v.to_string()),error.map(|v|v.to_string()),now()])?;
            store::step_event(tx,&step.run_id,&step.node_id,step.attempt)?;
            if retry { store::schedule_retry(tx,step,&claim.node.retry)?; }
            store::settle(tx,&step.run_id,&claim.definition)
        })
    }
}

struct Admission<'a> {
    trigger: Value,
    key: &'a str,
    fingerprint: &'a str,
    replay: Option<Replay<'a>>,
}

struct Replay<'a> {
    run_id: &'a str,
    from: &'a str,
    copies: BTreeMap<&'a str,&'a Step>,
}

fn current_revision(db: &Connection, workflow: &str) -> Result<i64> {
    Ok(db.query_row("SELECT COALESCE(MAX(revision),0) FROM workflows WHERE id=?1", [workflow], |r|r.get(0))?)
}

fn active_revisions(db: &Connection) -> Result<Vec<(String,i64)>> {
    let mut stmt = db.prepare("SELECT id,MAX(revision) FROM workflows GROUP BY id ORDER BY id")?;
    let rows = stmt.query_map([], |r| Ok((r.get(0)?,r.get(1)?)))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

fn load_revision(db: &Connection, workflow: &str, revision: i64) -> Result<(Definition, Value)> {
    store::load_revision(db, workflow, revision)
}

fn dedupe(db: &Connection, workflow: &str, key: &str, fingerprint: &str) -> Result<Option<Run>> {
    let row = db.query_row("SELECT id,request_sha256 FROM workflow_runs WHERE workflow_id=?1 AND idempotency_key=?2",
        params![workflow,key], |r| Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?))).optional()?;
    row.map(|(id, old)| {
        ensure!(old == fingerprint, "run idempotency conflict");
        store::get_run(db,&id)
    }).transpose()
}

fn envelope(trigger: &Trigger, payload: Value, at: i64) -> Value {
    json!({"id":trigger.id(),"type":trigger.kind(),"payload":payload,"occurred_at_ms":at})
}
