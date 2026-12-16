#![cfg(unix)]

use anyhow::Result;
use axum::{
    http::StatusCode,
    routing::{get, post},
    Json, Router,
};
use serde_json::{json, Value};
use std::{
    net::{IpAddr, Ipv4Addr},
    path::PathBuf,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::{net::TcpListener, sync::Barrier, task::JoinHandle, time::timeout};
use tower_flow::{
    executor::Executor,
    nodes::{Effect, Profile, Profiles},
    schema::Definition,
    store::{Step, Store},
    SchemaError,
};

struct TestRoot(PathBuf);

impl TestRoot {
    fn new() -> Result<Self> {
        Ok(Self(
            std::env::temp_dir().join(format!("tower-flow-{}", tower_flow::id()?)),
        ))
    }

    fn open(&self, profiles: Profiles) -> Result<Arc<Executor>> {
        Ok(Arc::new(Executor::new(
            Store::open(&self.0)?,
            profiles,
            self.0.clone(),
        )))
    }
}

impl Drop for TestRoot {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

struct Server {
    origin: String,
    task: JoinHandle<()>,
}

impl Server {
    async fn start(router: Router) -> Result<Self> {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await?;
        let origin = format!("http://{}", listener.local_addr()?);
        let task = tokio::spawn(async move {
            let _ = axum::serve(listener, router).await;
        });
        Ok(Self { origin, task })
    }

    fn profiles(&self) -> Profiles {
        Profiles(
            [(
                "fixture".into(),
                Profile::Http {
                    origin: self.origin.clone(),
                    allowed_ips: vec![IpAddr::V4(Ipv4Addr::LOCALHOST)],
                    methods: vec!["GET".into(), "POST".into()],
                    path_prefixes: vec!["/".into()],
                    effect: Effect::Pure,
                    credential_env: None,
                    dedupe_header: None,
                },
            )]
            .into(),
        )
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.task.abort();
    }
}

fn definition(nodes: Value, edges: Value) -> Result<Definition> {
    Ok(serde_json::from_value(json!({
        "schema_version":1, "id":"fixture", "name":"Fixture", "floor_id":"floor-automation",
        "triggers":[{"id":"manual","type":"manual"}], "nodes":nodes, "edges":edges
    }))?)
}

fn http(id: &str, path: &str) -> Value {
    json!({"id":id,"type":"http","config":{"profile":"fixture","method":"GET","path":path}})
}

fn delay(id: &str) -> Value {
    json!({"id":id,"type":"delay","config":{"duration_ms":0}})
}

fn retrying(mut node: Value) -> Value {
    node["retry"] = json!({"max_retries":2,"base_ms":100,"max_ms":200});
    node
}

fn admit(engine: &Executor, definition: Definition) -> Result<String> {
    assert_eq!(engine.create_flow(definition, 0, "create")?, 1);
    Ok(engine
        .trigger("fixture", "manual", json!({}), "trigger")?
        .id)
}

async fn drain(engine: &Arc<Executor>) -> Result<()> {
    timeout(Duration::from_secs(5), engine.drain()).await??;
    Ok(())
}

fn step<'a>(steps: &'a [Step], node: &str, attempt: u32) -> Result<&'a Step> {
    steps
        .iter()
        .find(|s| s.node_id == node && s.attempt == attempt)
        .ok_or_else(|| anyhow::anyhow!("missing step {node} attempt {attempt}"))
}

#[test]
fn rejects_dag_cycles_at_admission() -> Result<()> {
    let root = TestRoot::new()?;
    let engine = root.open(Profiles::default())?;
    let cycle = definition(
        json!([delay("first"), delay("second")]),
        json!([
            {"from":"first","to":"second"},
            {"from":"second","to":"first"}
        ]),
    )?;
    let error = engine
        .create_flow(cycle, 0, "create")
        .expect_err("cycle accepted");
    assert!(matches!(
        error.downcast_ref::<SchemaError>(),
        Some(SchemaError::Cycle)
    ));
    Ok(())
}

#[tokio::test]
async fn fans_out_in_parallel_and_joins_both_outputs() -> Result<()> {
    // Each sibling waits for the other request, so serial execution stalls.
    let barrier = Arc::new(Barrier::new(2));
    let server = Server::start(Router::new().route(
        "/parallel",
        get(move || {
            let barrier = Arc::clone(&barrier);
            async move {
                barrier.wait().await;
                Json(json!({"ready":true}))
            }
        }),
    ))
    .await?;
    let root = TestRoot::new()?;
    let engine = root.open(server.profiles())?;
    let run = admit(
        &engine,
        definition(
            json!([
                delay("root"), http("left", "/parallel"), http("right", "/parallel"),
                {"id":"join","type":"branch","config":{"condition":{"$expr":
                    "steps.left.output.body.ready and steps.right.output.body.ready"}}}
            ]),
            json!([
                {"from":"root","to":"left"}, {"from":"root","to":"right"},
                {"from":"left","to":"join"}, {"from":"right","to":"join"}
            ]),
        )?,
    )?;
    drain(&engine).await?;
    assert_eq!(engine.run(&run)?.state, "SUCCEEDED");
    assert_eq!(
        step(&engine.steps(&run)?, "join", 0)?.output,
        Some(json!({"value":true}))
    );
    Ok(())
}

#[tokio::test]
async fn retries_transient_failures_with_exponential_backoff() -> Result<()> {
    let calls = Arc::new(AtomicUsize::new(0));
    let server = Server::start(Router::new().route(
        "/retry",
        get({
            let calls = Arc::clone(&calls);
            move || {
                let calls = Arc::clone(&calls);
                async move {
                    let status = if calls.fetch_add(1, Ordering::SeqCst) < 2 {
                        StatusCode::SERVICE_UNAVAILABLE
                    } else {
                        StatusCode::OK
                    };
                    (status, Json(json!({"attempted":true})))
                }
            }
        }),
    ))
    .await?;
    let root = TestRoot::new()?;
    let engine = root.open(server.profiles())?;
    let run = admit(
        &engine,
        definition(json!([retrying(http("request", "/retry"))]), json!([]))?,
    )?;
    drain(&engine).await?;
    let steps = engine.steps(&run)?;
    assert_eq!(calls.load(Ordering::SeqCst), 3);
    assert_eq!(step(&steps, "request", 2)?.state, "SUCCEEDED");
    for (attempt, delay) in [(1, 100), (2, 200)] {
        let prior = step(&steps, "request", attempt - 1)?;
        let next = step(&steps, "request", attempt)?;
        assert_eq!(prior.state, "FAILED");
        assert_eq!(prior.input, next.input);
        assert!(next
            .ready_at_ms
            .zip(prior.finished_at_ms)
            .is_some_and(|(ready, finished)| ready - finished >= delay));
    }
    Ok(())
}

#[tokio::test]
async fn recovers_an_abandoned_sqlite_claim_with_frozen_input() -> Result<()> {
    let server = Server::start(Router::new().route(
        "/recover",
        get(|| async { Json(json!({"recovered":true})) }),
    ))
    .await?;
    let root = TestRoot::new()?;
    let engine = root.open(server.profiles())?;
    let run = admit(
        &engine,
        definition(json!([retrying(http("request", "/recover"))]), json!([]))?,
    )?;
    drop(engine);

    // Commit the state the scheduler leaves if the process dies after a claim.
    let mut database = rusqlite::Connection::open(root.0.join("tower-flow.sqlite3"))?;
    let transaction = database.transaction()?;
    let frozen = json!({"profile":"fixture","method":"GET","path":"/recover"});
    transaction.execute(
        "UPDATE workflow_runs SET state='RUNNING',started_at_ms=?2 WHERE id=?1",
        rusqlite::params![run, tower_flow::now()],
    )?;
    transaction.execute(
        "UPDATE step_executions SET state='RUNNING',claim_token='lost-claim',input_json=?2
        WHERE run_id=?1 AND node_id='request' AND attempt=0",
        rusqlite::params![run, frozen.to_string()],
    )?;
    transaction.commit()?;
    drop(database);

    let engine = root.open(server.profiles())?;
    let recovered = engine.steps(&run)?;
    assert_eq!(step(&recovered, "request", 0)?.state, "INTERRUPTED");
    let retry = step(&recovered, "request", 1)?;
    assert_eq!(retry.state, "RETRY_WAIT");
    assert_eq!(retry.input.as_ref(), Some(&frozen));
    drain(&engine).await?;
    assert_eq!(engine.run(&run)?.state, "SUCCEEDED");
    assert_eq!(step(&engine.steps(&run)?, "request", 1)?.state, "SUCCEEDED");
    Ok(())
}

#[tokio::test]
async fn replay_reuses_persisted_upstream_output_and_runs_descendants() -> Result<()> {
    let root_calls = Arc::new(AtomicUsize::new(0));
    let tail_calls = Arc::new(AtomicUsize::new(0));
    let server = Server::start(
        Router::new()
            .route("/upstream", get({
                let calls = Arc::clone(&root_calls);
                move || {
                    let calls = Arc::clone(&calls);
                    async move { Json(json!({"count":calls.fetch_add(1, Ordering::SeqCst) + 1})) }
                }
            }))
            .route("/tail", post({
                let calls = Arc::clone(&tail_calls);
                move |Json(input): Json<Value>| {
                    let calls = Arc::clone(&calls);
                    async move { Json(json!({"count":calls.fetch_add(1, Ordering::SeqCst) + 1, "input":input})) }
                }
            })),
    )
    .await?;
    let root = TestRoot::new()?;
    let engine = root.open(server.profiles())?;
    let original = admit(
        &engine,
        definition(
            json!([
                http("upstream", "/upstream"),
                {"id":"mid","type":"branch","config":{"condition":{"$expr":"steps.upstream.output.body.count == 1"}}},
                {"id":"tail","type":"http","config":{
                    "profile":"fixture","method":"POST","path":"/tail",
                    "body":{
                        "label":"Upstream {{ steps.upstream.output.body.count }}",
                        "typed":{"$expr":"steps.upstream.output.body.count"}
                    }
                }}
            ]),
            json!([{"from":"upstream","to":"mid"},{"from":"mid","to":"tail","on":"true"}]),
        )?,
    )?;
    drain(&engine).await?;
    let replay = engine.replay(&original, "mid", false, "replay")?;
    assert_eq!(
        engine.replay(&original, "mid", false, "replay")?.id,
        replay.id
    );
    drain(&engine).await?;
    let steps = engine.steps(&replay.id)?;
    let upstream = step(&steps, "upstream", 0)?;
    assert_eq!(
        upstream.reused_from_run_id.as_deref(),
        Some(original.as_str())
    );
    assert_eq!(
        upstream.output,
        step(&engine.steps(&original)?, "upstream", 0)?.output
    );
    let mid = step(&steps, "mid", 0)?;
    assert!(mid.reused_from_run_id.is_none());
    assert_eq!(mid.output, Some(json!({"value":true})));
    assert_eq!(
        step(&steps, "tail", 0)?.output,
        Some(json!({"status":200,"body":{"count":2,"input":{"label":"Upstream 1","typed":1}}}))
    );
    assert_eq!(engine.run(&replay.id)?.state, "SUCCEEDED");
    assert_eq!(root_calls.load(Ordering::SeqCst), 1);
    assert_eq!(tail_calls.load(Ordering::SeqCst), 2);
    Ok(())
}

#[test]
fn shipped_starter_templates_compile() -> Result<()> {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../ordivyr/board/tower/flow_templates.json");
    let templates: Vec<Value> = serde_json::from_str(&std::fs::read_to_string(path)?)?;
    assert!(!templates.is_empty());
    for template in templates {
        let definition: Definition = serde_json::from_value(template["definition"].clone())?;
        definition.compile().map_err(|e| anyhow::anyhow!("template {} does not compile: {e}", definition.id))?;
    }
    Ok(())
}
