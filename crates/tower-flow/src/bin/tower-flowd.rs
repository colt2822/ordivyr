use anyhow::{ensure, Result};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{io::{self, BufRead, Write}, path::PathBuf, sync::Arc, time::Duration};
use tower_flow::{bus::Event, executor::Executor, schema::Definition, FRAME_MAX};

#[derive(Deserialize)]
struct Request {
    id: String,
    op: String,
    body: Value,
}

fn dispatch(engine: &Executor, req: &Request) -> Result<(u16, Value)> {
    let b = &req.body;
    let string = |name: &str| b[name].as_str().ok_or_else(|| anyhow::anyhow!("missing {name}"));
    let receipt = |run: tower_flow::store::Run| {
        (202, json!({"run_id":run.id,"workflow_id":run.workflow_id,"revision":run.workflow_revision}))
    };
    Ok(match req.op.as_str() {
        "ping" => (200, json!({})),
        "create_flow" => {
            let definition: Definition = serde_json::from_value(b["definition"].clone())?;
            let id = definition.id.clone();
            let digest = tower_flow::hash(&serde_json::to_value(&definition)?);
            let revision = engine.create_flow(definition, b["expected_revision"].as_i64()
                .ok_or_else(|| anyhow::anyhow!("invalid expected revision"))?, string("key")?)?;
            (201, json!({"id":id,"revision":revision,"definition_sha256":digest}))
        }
        "trigger" => receipt(engine.trigger(string("id")?, string("trigger_id")?, b["payload"].clone(), string("key")?)?),
        "replay" => receipt(engine.replay(string("run_id")?, string("node_id")?,
            b["confirm_effects"].as_bool().unwrap_or(false), string("key")?)?),
        "emit" => {
            let event: Event = serde_json::from_value(b["event"].clone())?;
            (202, json!({"seq":engine.emit(&event, string("key")?)?}))
        }
        "list_flows" | "list_runs" | "list_bus" => (200, engine.list(&req.op, string("filter")?, b["cursor"].clone())?),
        "get_run" => (200, engine.snapshot(string("run_id")?)?),
        "read_events" => {
            let id = string("run_id")?;
            // Read state first so a terminal result cannot race ahead of its event.
            let state = engine.run(id)?.state;
            let events = engine.events(id, b["after"].as_i64().unwrap_or(0))?;
            (200, json!({"state":state,"events":events}))
        }
        _ => (404, json!({"code":"not_found","error":"Unknown operation"})),
    })
}

fn error_reply(err: anyhow::Error) -> (u16, Value) {
    let message = err.to_string();
    let (status, code) = if matches!(err.downcast_ref::<rusqlite::Error>(), Some(rusqlite::Error::QueryReturnedNoRows))
        || message == "manual or webhook trigger unavailable" {
        (404, "not_found")
    } else if err.is::<rusqlite::Error>() || err.is::<tower_flow::StoreError>() {
        (503, "engine_unavailable")
    } else if err.is::<tower_flow::BusError>() || message.contains("conflict") || message.starts_with("source ")
        || message.starts_with("replay ") || message == "adapter profile drift" {
        (409, "conflict")
    } else {
        (422, "invalid_request")
    };
    let message = if status == 503 { "Flow storage unavailable".into() } else { message };
    (status, json!({"code":code,"error":message}))
}

fn reply(out: &mut impl Write, id: &str, status: u16, body: Value) -> Result<()> {
    let frame = json!({"id":id,"status":status,"body":body}).to_string();
    if frame.len() < FRAME_MAX {
        writeln!(out, "{frame}")?;
    } else {
        // Large snapshots are split across individually bounded transport frames.
        let mut remaining = frame.as_str();
        while !remaining.is_empty() {
            let mut end = remaining.len().min(FRAME_MAX / 8);
            while !remaining.is_char_boundary(end) { end -= 1; }
            let (part, rest) = remaining.split_at(end);
            writeln!(out, "{}", json!({"id":id,"part":part,"more":!rest.is_empty()}))?;
            remaining = rest;
        }
    }
    out.flush()?;
    Ok(())
}

#[tokio::main(worker_threads = 2)]
async fn main() -> Result<()> {
    let root = PathBuf::from(std::env::args_os().nth(1).ok_or_else(|| anyhow::anyhow!("Tower root required"))?);
    let engine = Arc::new(Executor::open(root.join("flow"),root.join("floors/floor-automation/rooms/flows"))?);
    let worker = Arc::clone(&engine);
    let driver = tokio::spawn(async move {
        loop {
            if let Err(error) = worker.drain().await {
                eprintln!("Tower Flow worker: {error}");
                tokio::time::sleep(Duration::from_secs(1)).await;
            } else {
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        }
    });
    let result = tokio::task::spawn_blocking(move || -> Result<()> {
        let mut input = io::stdin().lock();
        let mut output = io::stdout().lock();
        loop {
            let mut frame = Vec::new();
            let n = std::io::Read::take(&mut input, FRAME_MAX as u64).read_until(b'\n', &mut frame)?;
            if n == 0 { break; }
            ensure!(frame.last() == Some(&b'\n'), "invalid frame length");
            let request: Request = serde_json::from_slice(&frame)?;
            let (status, body) = dispatch(&engine, &request).unwrap_or_else(error_reply);
            reply(&mut output, &request.id, status, body)?;
        }
        Ok(())
    }).await;
    driver.abort();
    result?
}
