pub(crate) mod delay_branch;
mod cli_agent;
mod http;
mod local_llm;
mod fs_watch;

pub use fs_watch::snapshot;
use anyhow::{anyhow, ensure, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{collections::{BTreeMap, BTreeSet}, net::IpAddr, path::{Path, PathBuf}, time::Duration};
use crate::schema::{Definition, Node, Trigger, transform};

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Profile {
    Http { origin: String, allowed_ips: Vec<IpAddr>, methods: Vec<String>, path_prefixes: Vec<String>, effect: Effect, credential_env: Option<String>, dedupe_header: Option<String> },
    LocalLlm { origin: String, model: String },
    FsWatch { root: PathBuf },
    CliAgent { command: String, launcher: PathBuf },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum Effect { Pure, Deduplicated, Unsafe }
impl Effect {
    pub fn name(self) -> &'static str {
        match self { Self::Pure => "PURE", Self::Deduplicated => "DEDUPLICATED", Self::Unsafe => "UNSAFE" }
    }
}

#[derive(Default)]
pub struct Profiles(pub BTreeMap<String, Profile>);
impl Profiles {
    pub fn load(root: &Path) -> Result<Self> {
        let path = root.join("profiles.json");
        let file = match std::fs::File::open(&path) {
            Ok(file) => file,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Self::default()),
            Err(error) => return Err(error.into()),
        };
        let meta = file.metadata()?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            // SAFETY: geteuid takes no arguments and has no memory preconditions.
            ensure!(meta.mode() & 0o077 == 0 && meta.uid() == unsafe { libc::geteuid() }, "profiles must be owner-only");
        }
        ensure!(meta.is_file() && meta.len() <= 256 * 1024, "invalid profile file");
        let profiles: BTreeMap<String, Profile> = serde_json::from_reader(file)?;
        for profile in profiles.values() { profile.validate()?; }
        Ok(Self(profiles))
    }

    pub fn keys(&self, definition: &Definition) -> Result<Value> {
        let mut hashes = BTreeMap::new();
        for node in &definition.nodes {
            let profile = self.for_node(node)?;
            ensure!(node.retry.max_retries == 0 || effect(node, profile) != Effect::Unsafe, "unsafe effects cannot retry");
            if let (Some(id), Some(p)) = (Self::key(node), self.named(node)) { hashes.insert(id, crate::hash(&serde_json::to_value(p)?)); }
        }
        for trigger in &definition.triggers {
            if let Trigger::FsWatch { profile, .. } = trigger {
                let p = self.0.get(profile).ok_or_else(|| anyhow!("unknown watch profile"))?;
                ensure!(matches!(p, Profile::FsWatch { .. }), "wrong watch profile type");
                hashes.insert(profile.as_str(), crate::hash(&serde_json::to_value(p)?));
            }
        }
        Ok(json!(hashes))
    }

    fn key<'a>(node: &'a Node) -> Option<&'a str> {
        if node.kind == "cli_agent" { Some("cli_agent") } else { node.config["profile"].as_str() }
    }

    fn named<'a>(&'a self, node: &Node) -> Option<&'a Profile> {
        self.0.get(Self::key(node)?)
    }

    pub fn for_node(&self, node: &Node) -> Result<Option<&Profile>> {
        let profile = self.named(node);
        ensure!(match node.kind.as_str() {
            "http" => matches!(profile, Some(Profile::Http { .. })),
            "local_llm" => matches!(profile, Some(Profile::LocalLlm { .. })),
            "fs_watch" => matches!(profile, Some(Profile::FsWatch { .. })),
            "cli_agent" => matches!(profile, Some(Profile::CliAgent { .. })),
            _ => true,
        }, "missing or incompatible owner-managed adapter profile");
        if let Some(profile) = profile { profile.validate()?; }
        if let Some(Profile::Http { methods, path_prefixes, dedupe_header, .. }) = profile {
            ensure!(!node.config["headers"].as_object().is_some_and(|headers| headers.keys().any(|key| dedupe_header.as_ref().is_some_and(|name| key.eq_ignore_ascii_case(name)))), "custom header conflicts with dedupe header");
            ensure!(methods.iter().any(|m| node.config["method"] == *m)
                && path_prefixes.iter().any(|p| node.config["path"].as_str().is_some_and(|path| http::under_prefix(path, p))),
                "HTTP method or path outside profile");
        }
        Ok(profile)
    }

    pub fn secrets(&self) -> Vec<String> {
        self.0.values().filter_map(|profile| match profile {
            Profile::Http { credential_env: Some(name), .. } => std::env::var(name).ok().filter(|secret| !secret.is_empty()),
            _ => None,
        }).collect()
    }
}

impl Profile {
    pub fn validate(&self) -> Result<()> {
        match self {
            Self::Http { origin, allowed_ips, methods, path_prefixes, effect, credential_env, dedupe_header } => {
                http::origin_url(origin)?;
                ensure!(!allowed_ips.is_empty() && !methods.is_empty() && !path_prefixes.is_empty(), "empty HTTP profile scope");
                ensure!(methods.iter().all(|m| matches!(m.as_str(), "GET" | "POST")), "invalid profile method");
                for prefix in path_prefixes { http::validate_path(prefix)?; }
                ensure!(dedupe_header.is_some() == (*effect == Effect::Deduplicated), "dedupe header required exactly for deduplicated effects");
                if let Some(name) = dedupe_header {
                    ensure!(reqwest::header::HeaderName::from_bytes(name.as_bytes()).is_ok() && !http::sensitive_header(name)
                        && !matches!(name.to_ascii_lowercase().as_str(), "host" | "content-length" | "transfer-encoding" | "connection"), "invalid dedupe header");
                }
                if let Some(name) = credential_env {
                    ensure!(!name.is_empty() && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'), "invalid credential reference");
                }
            }
            Self::LocalLlm { origin, model } => {
                ensure!(http::literal_ip(&http::origin_url(origin)?).is_some_and(|ip| ip.is_loopback()), "model profile origin must be loopback");
                ensure!(!model.trim().is_empty() && model.len() <= 200, "invalid model");
            }
            Self::FsWatch { root } => ensure!(root.is_absolute(), "filesystem root must be absolute"),
            Self::CliAgent { command, launcher } => {
                ensure!(launcher.is_absolute() && launcher.is_file(), "CLI confinement launcher must be an absolute executable");
                ensure!(cli_agent::command_allowed(command), "unsupported CLI command");
            }
        }
        Ok(())
    }
}

pub fn effect(node: &Node, profile: Option<&Profile>) -> Effect {
    match (node.kind.as_str(), profile) {
        ("http", Some(Profile::Http { effect, .. })) => *effect,
        ("cli_agent" | "floor_emit", _) => Effect::Unsafe,
        _ => Effect::Pure,
    }
}

pub fn fields(value: &Value, required: &[&str], optional: &[&str]) -> Result<()> {
    let object = value.as_object().ok_or_else(|| anyhow!("expected JSON object"))?;
    ensure!(required.iter().all(|key| object.contains_key(*key))
        && object.keys().all(|key| required.contains(&key.as_str()) || optional.contains(&key.as_str())), "missing or unknown object fields");
    Ok(())
}
pub fn string<'a>(value: &'a Value, name: &str) -> Result<&'a str> {
    value[name].as_str().filter(|value| !value.is_empty()).ok_or_else(|| anyhow!("expected non-empty {name} string"))
}
pub fn validate_relative(path: &str) -> Result<()> {
    ensure!(path.len() <= 1024 && !path.contains(['\\', '\0']) && path.split('/').all(|p| !matches!(p, "" | "." | "..")),
        "invalid relative path");
    Ok(())
}

pub fn branch_port(node: &Node, port: &str) -> bool {
    match node.config["cases"].as_object() {
        Some(cases) => port == "default" || cases.contains_key(port),
        None => matches!(port, "true" | "false"),
    }
}
pub fn validate_node(node: &Node) -> Result<()> {
    let c = &node.config;
    match node.kind.as_str() {
        "http" => {
            fields(c, &["profile", "method", "path"], &["body", "headers", "expected_status", "response"])?;
            string(c, "profile")?;
            ensure!(matches!(string(c, "method")?, "GET" | "POST") && (c["method"] != "GET" || c.get("body").is_none()), "invalid HTTP method/body");
            http::validate_path(string(c, "path")?)?;
            http::validate_options(c)?;
        }
        "local_llm" => { fields(c, &["profile", "prompt"], &["structured_json", "mode"])?; string(c, "profile")?; string(c, "prompt")?;
            ensure!(c.get("mode").is_none_or(|v| matches!(v.as_str(), Some("chat" | "completion"))), "invalid model mode");
            ensure!(c.get("structured_json").is_none_or(Value::is_boolean), "structured_json must be boolean"); }
        "cli_agent" => { fields(c, &["task"], &[])?; string(c, "task")?; }
        "fs_watch" => { fields(c, &["profile", "path"], &[])?; string(c, "profile")?; validate_relative(string(c, "path")?)?; }
        "delay" => { fields(c, &["duration_ms"], &[])?; ensure!(c["duration_ms"].as_u64().is_some_and(|ms| ms <= 86400000), "invalid delay"); }
        "branch" => {
            fields(c, &[], &["condition", "cases"])?;
            ensure!(c.as_object().is_some_and(|m| m.len() == 1), "branch requires a condition or cases");
            if let Some(cases) = c.get("cases") {
                let cases = cases.as_object().ok_or_else(|| anyhow!("branch cases must be an object"))?;
                ensure!((1..=16).contains(&cases.len()), "invalid branch case count");
                for (port, condition) in cases {
                    ensure!(crate::schema::valid_id(port, b'_') && !matches!(port.as_str(), "default" | "true" | "false" | "success"), "invalid case port");
                    fields(condition, &["$expr"], &[])?;
                }
            } else { fields(&c["condition"], &["$expr"], &[])?; }
        }
        "floor_emit" => {
            fields(c, &["target_floor_id", "topic", "version", "payload"], &[])?;
            let version = c["version"].as_u64().and_then(|v| u32::try_from(v).ok()).ok_or_else(|| anyhow!("invalid event version"))?;
            ensure!(crate::bus::contract(crate::FLOOR, string(c, "target_floor_id")?, string(c, "topic")?, version).is_some(), "unknown outbound bus contract");
            ensure!(node.retry.max_retries == 0, "floor emit cannot retry");
        }
        _ => anyhow::bail!("unknown node type"),
    }
    Ok(())
}

pub fn template_fields(node: &Node) -> Vec<&Value> {
    let key = match node.kind.as_str() {
        "http" => "body", "local_llm" => "prompt", "cli_agent" => "task",
        "branch" if node.config.get("cases").is_some() => "cases",
        "branch" => "condition", "floor_emit" => "payload", _ => return vec![],
    };
    node.config.get(key).into_iter().collect()
}

pub fn render(node: &Node, ancestors: &BTreeSet<String>, context: &Value, secrets: &[String]) -> Result<Value> {
    let mut input = node.config.clone();
    for key in ["body", "prompt", "task", "condition", "cases", "payload"] {
        if let Some(value) = input.get_mut(key) { *value = transform(value, ancestors, Some(context))?; }
    }
    if node.kind == "cli_agent" {
        let task = string(&input, "task")?;
        cli_agent::validate_task(task)?;
    }
    if node.kind == "branch" {
        if let Some(cases) = input["cases"].as_object() {
            ensure!(cases.values().all(Value::is_boolean), "case conditions must be boolean");
        } else { ensure!(input["condition"].is_boolean(), "branch condition must be boolean"); }
    }
    ensure!(!has_secret(&input, secrets), "input contains a configured credential");
    crate::limit(input)
}

pub fn has_secret(value: &Value, secrets: &[String]) -> bool {
    match value {
        Value::String(text) => secrets.iter().any(|secret| text.contains(secret)),
        Value::Object(map) => map.iter().any(|(key, value)| secrets.iter().any(|s| key.contains(s)) || has_secret(value, secrets)),
        Value::Array(values) => values.iter().any(|value| has_secret(value, secrets)),
        _ => false,
    }
}

pub fn redact(value: Value, secrets: &[String]) -> Value {
    match value {
        Value::String(mut text) => { for secret in secrets { text = text.replace(secret, "[REDACTED]"); } Value::String(text) }
        Value::Array(values) => Value::Array(values.into_iter().map(|v| redact(v, secrets)).collect()),
        Value::Object(map) => Value::Object(map.into_iter().filter_map(|(k,v)| {
            (!secrets.iter().any(|s| k.contains(s))).then(|| (k.clone(), if http::sensitive_header(&k) { json!("[REDACTED]") } else { redact(v, secrets) }))
        }).collect()),
        _ => value,
    }
}

pub struct Failure { pub message: String, pub transient: bool, pub uncertain: bool }
impl Failure {
    pub fn permanent(message: impl ToString) -> Self { Self { message: message.to_string(), transient: false, uncertain: false } }
    pub fn before_dispatch(message: impl ToString) -> Self { Self { message: message.to_string(), transient: true, uncertain: false } }
    pub fn transient(message: impl ToString) -> Self { Self { message: message.to_string(), transient: true, uncertain: true } }
}

pub(crate) struct NodeContext<'a> {
    pub input: &'a Value,
    pub profile: Option<&'a Profile>,
    pub effect_key: &'a str,
    pub room: &'a Path,
    pub secrets: &'a [String],
}

pub(crate) trait NodeAdapter {
    async fn execute(
        &self,
        context: NodeContext<'_>,
        log: impl Fn(&str, &str) -> Result<()> + Send + Sync,
    ) -> Result<Value, Failure>;
}

impl NodeAdapter for Node {
    async fn execute(
        &self,
        context: NodeContext<'_>,
        log: impl Fn(&str, &str) -> Result<()> + Send + Sync,
    ) -> Result<Value, Failure> {
        let NodeContext { input, profile, effect_key, room, secrets } = context;
        let timeout = Duration::from_millis(self.timeout_ms);
        match (self.kind.as_str(), profile) {
            ("http", Some(profile @ Profile::Http { .. })) => http::run(input, profile, effect_key, timeout).await,
            ("local_llm", Some(profile @ Profile::LocalLlm { .. })) => local_llm::run(input, profile, timeout).await,
            ("cli_agent", Some(Profile::CliAgent { command, launcher })) => cli_agent::run(input, launcher, command, room, secrets, log).await,
            ("fs_watch", Some(Profile::FsWatch { root })) => {
                let root = root.clone();
                let path = string(input, "path").map_err(Failure::permanent)?.to_owned();
                tokio::task::spawn_blocking(move || snapshot(&root, &path)).await.map_err(Failure::permanent)?.map_err(Failure::permanent)
            }
            ("branch", _) => Ok(delay_branch::branch(input)),
            _ => Err(Failure::permanent("adapter unavailable")),
        }
    }
}

pub(crate) fn redact_input(input: &Value) -> Value {
    let mut input = input.clone();
    if let Some(headers) = input.get_mut("headers") {
        *headers = redact(std::mem::take(headers), &[]);
    }
    input
}
