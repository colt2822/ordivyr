use anyhow::{anyhow, bail, ensure, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

#[derive(Debug, thiserror::Error)]
pub enum SchemaError {
    #[error("workflow contains a cycle")]
    Cycle,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Definition {
    pub schema_version: u32,
    pub id: String,
    pub name: String,
    pub floor_id: String,
    pub triggers: Vec<Trigger>,
    pub nodes: Vec<Node>,
    pub edges: Vec<Edge>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Trigger {
    Manual { id: String },
    Webhook { id: String },
    Cron { id: String, expression: String },
    FloorEvent { id: String, source_floor_id: String, topic: String, version: u32 },
    FsWatch { id: String, profile: String, path: String },
}

impl Trigger {
    pub fn id(&self) -> &str {
        match self {
            Self::Manual { id } | Self::Webhook { id } | Self::Cron { id, .. }
            | Self::FloorEvent { id, .. } | Self::FsWatch { id, .. } => id,
        }
    }
    pub fn kind(&self) -> &'static str {
        match self {
            Self::Manual { .. } => "manual",
            Self::Webhook { .. } => "webhook",
            Self::Cron { .. } => "cron",
            Self::FloorEvent { .. } => "floor_event",
            Self::FsWatch { .. } => "fs_watch",
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Node {
    pub id: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub config: Value,
    #[serde(default)]
    pub retry: Retry,
    #[serde(default = "timeout")]
    pub timeout_ms: u64,
}

fn timeout() -> u64 { 30000 }

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Retry {
    pub max_retries: u32,
    pub base_ms: i64,
    pub max_ms: i64,
}
impl Default for Retry {
    fn default() -> Self { Self { max_retries: 0, base_ms: 1000, max_ms: 30000 } }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Edge {
    pub from: String,
    pub to: String,
    #[serde(default = "success")]
    pub on: String,
}
fn success() -> String { "success".into() }

pub fn valid_id(id: &str, separator: u8) -> bool {
    let bytes = id.as_bytes();
    (1..=48).contains(&bytes.len()) && bytes[0].is_ascii_lowercase()
        && bytes.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == separator)
}

impl Definition {
    pub fn compile(&self) -> Result<BTreeMap<String, BTreeSet<String>>> {
        ensure!(self.schema_version == 1 && self.floor_id == crate::FLOOR && valid_id(&self.id, b'-')
            && (1..=120).contains(&self.name.chars().count()), "invalid workflow metadata");
        ensure!((1..=16).contains(&self.triggers.len()) && (1..=64).contains(&self.nodes.len())
            && self.edges.len() <= 256, "invalid graph size");
        let mut trigger_ids = BTreeSet::new();
        for trigger in &self.triggers {
            ensure!(valid_id(trigger.id(), b'_') && trigger_ids.insert(trigger.id()), "invalid or duplicate trigger id");
            match trigger {
                Trigger::Cron { expression, .. } => { crate::bus::Cron::parse(expression)?; }
                Trigger::FloorEvent { source_floor_id, topic, version, .. } => {
                    let topic = crate::bus::contract_topic(source_floor_id, topic);
                    ensure!(crate::bus::contract(source_floor_id, crate::FLOOR, topic, *version).is_some(), "unknown bus subscription");
                }
                Trigger::FsWatch { path, .. } => crate::nodes::validate_relative(path)?,
                _ => {}
            }
        }
        let mut nodes = BTreeMap::new();
        for node in &self.nodes {
            ensure!(valid_id(&node.id, b'_') && nodes.insert(node.id.as_str(), node).is_none(), "invalid or duplicate node id");
            ensure!((100..=120000).contains(&node.timeout_ms) && node.retry.max_retries <= 5
                && (100..=60000).contains(&node.retry.base_ms)
                && (node.retry.base_ms..=300000).contains(&node.retry.max_ms), "invalid timeout or retry policy");
            crate::nodes::validate_node(node)?;
        }
        let mut incoming: BTreeMap<_, usize> = nodes.keys().map(|id| (*id, 0)).collect();
        let mut outgoing: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
        let mut edges = BTreeSet::new();
        for edge in &self.edges {
            let source = nodes.get(edge.from.as_str()).ok_or_else(|| anyhow!("unknown edge source"))?;
            let degree = incoming.get_mut(edge.to.as_str()).ok_or_else(|| anyhow!("unknown edge destination"))?;
            ensure!(edge.from != edge.to && edges.insert((&edge.from, &edge.to, &edge.on)), "self-edge or duplicate edge");
            ensure!(if source.kind == "branch" { crate::nodes::branch_port(source, &edge.on) } else { edge.on == "success" }, "invalid edge port");
            *degree += 1;
            outgoing.entry(&edge.from).or_default().push(&edge.to);
        }
        let mut ancestors: BTreeMap<String, BTreeSet<String>> = nodes.keys()
            .map(|id| (id.to_string(), BTreeSet::new())).collect();
        let mut ready: BTreeSet<_> = incoming.iter().filter_map(|(id, degree)| (*degree == 0).then_some(*id)).collect();
        let mut visited = 0;
        while let Some(source) = ready.pop_first() {
            visited += 1;
            let mut inherited = ancestors[source].clone();
            inherited.insert(source.to_owned());
            for target in outgoing.get(source).into_iter().flatten() {
                let degree = incoming.get_mut(target).ok_or_else(|| anyhow!("invalid edge destination"))?;
                *degree -= 1;
                if *degree == 0 { ready.insert(target); }
                ancestors.get_mut(*target).ok_or_else(|| anyhow!("invalid edge destination"))?.extend(inherited.clone());
            }
        }
        if visited != self.nodes.len() {
            return Err(SchemaError::Cycle.into());
        }
        for node in &self.nodes {
            for field in crate::nodes::template_fields(node) {
                transform(field, &ancestors[&node.id], None)?;
            }
        }
        Ok(ancestors)
    }
}

// Expressions have no calls, indexing, filters, statements, or loaders. The token
// and nesting bounds apply both at admission and when reading persisted revisions.
static LEXER: LazyLock<regex::Regex> = LazyLock::new(|| {
    regex::Regex::new(r#"^\s*(?:("(?:[^"\\]|\\.)*")|(-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)|([a-zA-Z_][a-zA-Z_0-9]*(?:\.[a-zA-Z_][a-zA-Z_0-9]*)*)|(==|!=|>=|<=|[()<>]))"#)
        .expect("constant expression lexer")
});

#[derive(Debug)]
enum Expr {
    Literal(Value),
    Path(Vec<String>),
    Not(Box<Expr>),
    Binary(String, Box<Expr>, Box<Expr>),
}
impl Expr {
    fn parse(source: &str, ancestors: &BTreeSet<String>) -> Result<Self> {
        let mut rest = source.trim();
        let mut tokens = Vec::new();
        while !rest.is_empty() {
            let captures = LEXER.captures(rest).ok_or_else(|| anyhow!("invalid expression token"))?;
            let whole = captures.get(0).ok_or_else(|| anyhow!("invalid expression token"))?;
            tokens.push(whole.as_str().trim());
            ensure!(tokens.len() <= 128, "expression exceeds token limit");
            rest = rest[whole.end()..].trim_start();
        }
        let mut parser = Parser { tokens: &tokens, pos: 0, ancestors };
        let expr = parser.expression(0, 0)?;
        ensure!(parser.pos == tokens.len(), "unexpected expression token");
        Ok(expr)
    }
    fn eval(&self, context: &Value) -> Result<Value> {
        match self {
            Self::Literal(value) => Ok(value.clone()),
            Self::Path(path) => {
                let mut value = context;
                for key in path { value = value.get(key).ok_or_else(|| anyhow!("undefined expression path"))?; }
                Ok(value.clone())
            }
            Self::Not(inner) => Ok(json!(!boolean(&inner.eval(context)?)?)),
            Self::Binary(op, left, right) => {
                let left = left.eval(context)?;
                if op == "and" { return Ok(json!(boolean(&left)? && boolean(&right.eval(context)?)?)); }
                if op == "or" { return Ok(json!(boolean(&left)? || boolean(&right.eval(context)?)?)); }
                let right = right.eval(context)?;
                let order = match (&left, &right) {
                    (Value::String(a), Value::String(b)) => Some(a.cmp(b)),
                    (Value::Number(a), Value::Number(b)) => a.as_f64().zip(b.as_f64()).and_then(|(a,b)| a.partial_cmp(&b)),
                    _ => None,
                };
                Ok(json!(match op.as_str() {
                    "==" => left == right || order.is_some_and(|o| o.is_eq()),
                    "!=" => left != right && !order.is_some_and(|o| o.is_eq()),
                    ">" | ">=" | "<" | "<=" => {
                        let order = order.ok_or_else(|| anyhow!("comparison needs two numbers or two strings"))?;
                        match op.as_str() { ">" => order.is_gt(), ">=" => order.is_ge(), "<" => order.is_lt(), _ => order.is_le() }
                    }
                    _ => bail!("invalid operator"),
                }))
            }
        }
    }
}

fn boolean(value: &Value) -> Result<bool> {
    value.as_bool().ok_or_else(|| anyhow!("condition must be boolean"))
}

struct Parser<'a> { tokens: &'a [&'a str], pos: usize, ancestors: &'a BTreeSet<String> }
impl Parser<'_> {
    fn expression(&mut self, minimum: u8, depth: u8) -> Result<Expr> {
        ensure!(depth < 32, "expression exceeds nesting limit");
        let token = *self.tokens.get(self.pos).ok_or_else(|| anyhow!("expected expression"))?;
        self.pos += 1;
        let mut left = match token {
            "(" => {
                let inner = self.expression(0, depth + 1)?;
                ensure!(self.tokens.get(self.pos) == Some(&")"), "unclosed parenthesis");
                self.pos += 1;
                inner
            }
            "not" => Expr::Not(Box::new(self.expression(3, depth + 1)?)),
            _ => match serde_json::from_str::<Value>(token) {
                Ok(value) => Expr::Literal(value),
                Err(_) => {
                    let path: Vec<_> = token.split('.').map(str::to_owned).collect();
                    match path.first().map(String::as_str) {
                        Some("trigger") => ensure!(path.get(1).is_some_and(|key| matches!(key.as_str(), "id" | "type" | "payload" | "occurred_at_ms")), "invalid trigger field"),
                        Some("steps") => ensure!(path.get(1).is_some_and(|id| self.ancestors.contains(id))
                            && path.get(2).is_some_and(|key| matches!(key.as_str(), "state" | "output")), "expression must refer to a predecessor"),
                        _ => bail!("unknown expression name"),
                    }
                    Expr::Path(path)
                }
            }
        };
        while let Some(&op) = self.tokens.get(self.pos) {
            let precedence = match op { "or" => 1, "and" => 2, "==" | "!=" | ">" | ">=" | "<" | "<=" => 3, _ => break };
            if precedence < minimum { break; }
            self.pos += 1;
            let right = self.expression(precedence + 1, depth + 1)?;
            left = Expr::Binary(op.to_owned(), Box::new(left), Box::new(right));
        }
        Ok(left)
    }
}

pub fn transform(value: &Value, ancestors: &BTreeSet<String>, context: Option<&Value>) -> Result<Value> {
    match value {
        Value::Object(map) if map.contains_key("$expr") => {
            ensure!(map.len() == 1, "expression object must contain exactly one key");
            let expr = Expr::parse(map["$expr"].as_str().ok_or_else(|| anyhow!("expected expression string"))?, ancestors)?;
            context.map_or(Ok(Value::Null), |ctx| expr.eval(ctx))
        }
        Value::Object(map) => Ok(Value::Object(map.iter().map(|(key, value)| Ok((key.clone(), transform(value, ancestors, context)?))).collect::<Result<_>>()?)),
        Value::Array(values) => Ok(Value::Array(values.iter().map(|value| transform(value, ancestors, context)).collect::<Result<_>>()?)),
        Value::String(text) => {
            ensure!(!text.contains("{%") && !text.contains("{#"), "template statements are disabled");
            let mut rest = text.as_str();
            let mut rendered = String::new();
            let mut environment = minijinja::Environment::empty();
            environment.set_fuel(Some(10_000));
            environment.set_undefined_behavior(minijinja::UndefinedBehavior::Strict);
            while let Some((literal, tail)) = rest.split_once("{{") {
                let (expression, remaining) = tail.split_once("}}").ok_or_else(|| anyhow!("unclosed interpolation"))?;
                let expr = Expr::parse(expression, ancestors)?;
                rendered.push_str(literal);
                if let Some(ctx) = context {
                    let value = expr.eval(ctx)?;
                    let display = match value {
                        Value::String(text) => text,
                        value => value.to_string(),
                    };
                    // Only the validated evaluator sees workflow source. The
                    // formatter receives data and has no template loader.
                    let formatted = environment.render_str(
                        "{{ value }}",
                        minijinja::context! { value => display },
                    )?;
                    rendered.push_str(&formatted);
                }
                ensure!(rendered.len() <= crate::VALUE_MAX, "render exceeds 64 KiB");
                rest = remaining;
            }
            rendered.push_str(rest);
            Ok(Value::String(rendered))
        }
        _ => Ok(value.clone()),
    }
}
