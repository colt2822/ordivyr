use anyhow::{ensure, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeSet;

pub const MAX_HOPS: u8 = 8;

#[derive(Debug, thiserror::Error)]
pub enum BusError {
    #[error("bus event exceeds the maximum hop depth")]
    HopLimit,
    #[error("invalid bus correlation ID")]
    InvalidCorrelation,
    #[error("bus correlation already traversed this route")]
    RepeatedRoute,
}

/// Qualified routing key for a source floor and its contract topic.
pub fn route_topic(source_floor_id: &str, topic: &str) -> String {
    format!("floor.{source_floor_id}.{topic}")
}

pub(crate) fn contract_topic<'a>(source_floor_id: &str, topic: &'a str) -> &'a str {
    topic.strip_prefix("floor.")
        .and_then(|rest| rest.strip_prefix(source_floor_id))
        .and_then(|rest| rest.strip_prefix('.'))
        .unwrap_or(topic)
}

pub fn contract(source: &str, target: &str, topic: &str, version: u32) -> Option<&'static [&'static str]> {
    let floor = |value| matches!(value, "floor-rd" | "floor-factory" | "floor-outreach");
    match (topic, version) {
        ("automation.requested", 1) if floor(source) && target == crate::FLOOR => Some(&["request_id", "summary"]),
        ("floor.rd.artifact_ready", 1) if source == "floor-rd" && target == crate::FLOOR => Some(&["artifact_id", "sha256"]),
        ("automation.completed", 1) if source == crate::FLOOR && floor(target) => Some(&["run_id", "status"]),
        _ => None,
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Event {
    pub source_floor_id: String,
    pub target_floor_id: String,
    pub topic: String,
    pub version: u32,
    pub payload: Value,
    pub correlation_id: String,
    pub hop_depth: u8,
}

impl Event {
    pub fn route_topic(&self) -> String {
        route_topic(&self.source_floor_id, &self.topic)
    }

    pub(crate) fn matches_subscription(&self, source: &str, target: &str, topic: &str, version: u32) -> bool {
        self.source_floor_id == source && self.target_floor_id == target && self.version == version
            && self.topic == contract_topic(source, topic)
    }

    pub fn validate(&self) -> Result<()> {
        let fields = contract(&self.source_floor_id, &self.target_floor_id, &self.topic, self.version)
            .ok_or_else(|| anyhow::anyhow!("unknown bus contract"))?;
        crate::nodes::fields(&self.payload, fields, &[])?;
        for field in fields { crate::nodes::string(&self.payload, field)?; }
        if self.topic == "automation.completed" {
            ensure!(matches!(self.payload["status"].as_str(), Some("SUCCEEDED" | "FAILED" | "NEEDS_REVIEW")), "invalid event status");
        }
        if self.hop_depth > MAX_HOPS {
            return Err(BusError::HopLimit.into());
        }
        if !crate::valid_key(&self.correlation_id) {
            return Err(BusError::InvalidCorrelation.into());
        }
        crate::limit(json!(self))?;
        Ok(())
    }

    pub(crate) fn from_step(input: &Value, trigger: &Value, run_id: &str) -> Result<Self> {
        let prior = if trigger["type"] == "floor_event" {
            Some(serde_json::from_value::<Self>(trigger["payload"].clone())?)
        } else { None };
        let event: Self = serde_json::from_value(json!({
            "source_floor_id": crate::FLOOR, "target_floor_id":input["target_floor_id"],
            "topic":input["topic"], "version":input["version"], "payload":input["payload"],
            "correlation_id":prior.as_ref().map_or(run_id, |event| &event.correlation_id),
            "hop_depth":prior.map_or(1, |event| event.hop_depth.saturating_add(1)),
        }))?;
        event.validate()?;
        Ok(event)
    }
}

pub(crate) struct Cron([BTreeSet<u32>; 5], bool, bool);

impl Cron {
    pub fn parse(expression: &str) -> Result<Self> {
        let fields: Vec<_> = expression.split_whitespace().collect();
        ensure!(fields.len() == 5, "expected five UTC cron fields");
        let mut values = std::array::from_fn(|_| BTreeSet::new());
        for (index, (min, max)) in [(0,59), (0,23), (1,31), (1,12), (0,7)].into_iter().enumerate() {
            for part in fields[index].split(',') {
                let number = |s: &str| -> Result<u32> {
                    ensure!(!s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()), "invalid cron number");
                    Ok(s.parse()?)
                };
                let (range, stride) = match part.split_once('/') {
                    Some((range, count)) => (range, number(count)?),
                    None => (part, 1),
                };
                let (start, end) = match range {
                    "*" => (min, max),
                    _ => match range.split_once('-') {
                        Some((a,b)) => (number(a)?, number(b)?),
                        None => (number(range)?, if part.contains('/') { max } else { number(range)? }),
                    },
                };
                ensure!(stride > 0 && start >= min && end <= max && start <= end, "invalid cron range");
                values[index].extend((start..=end).step_by(stride as usize).map(|n| if index == 4 && n == 7 {0} else {n}));
            }
        }
        Ok(Self(values, fields[2].starts_with('*'), fields[4].starts_with('*')))
    }

    pub fn matches(&self, millis: i64) -> Result<bool> {
        let time = jiff::Timestamp::from_millisecond(millis)?.to_zoned(jiff::tz::TimeZone::UTC);
        let [minute, hour, day, month, weekday] = &self.0;
        let dom = day.contains(&(time.day() as u32));
        let dow = weekday.contains(&(time.weekday().to_sunday_zero_offset() as u32));
        Ok(minute.contains(&(time.minute() as u32)) && hour.contains(&(time.hour() as u32))
            && month.contains(&(time.month() as u32)) && if self.1 || self.2 { dom && dow } else { dom || dow })
    }
}
