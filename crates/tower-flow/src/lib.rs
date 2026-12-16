pub mod bus;
pub mod executor;
pub mod nodes;
pub mod schema;
pub mod store;

pub use bus::BusError;
pub use schema::SchemaError;
pub use store::StoreError;

use anyhow::{ensure, Result};
use serde_json::Value;
use sha2::{Digest, Sha256};

pub fn now() -> i64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |duration| duration.as_millis() as i64)
}

pub fn id() -> Result<String> {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).map_err(|_| anyhow::anyhow!("randomness unavailable"))?;
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    let hex = bytes.iter().map(|b| format!("{b:02x}")).collect::<String>();
    Ok(format!("{}-{}-{}-{}-{}", &hex[..8], &hex[8..12], &hex[12..16], &hex[16..20], &hex[20..]))
}

pub fn hash(value: &Value) -> String {
    format!("{:x}", Sha256::digest(value.to_string().as_bytes()))
}

pub const FLOOR: &str = "floor-automation";
pub const FRAME_MAX: usize = 1024 * 1024;
pub const VALUE_MAX: usize = 64 * 1024;

pub fn limit(value: Value) -> Result<Value> {
    ensure!(value.to_string().len() <= VALUE_MAX, "adapter value exceeds 64 KiB");
    Ok(value)
}

pub(crate) fn valid_key(key: &str) -> bool {
    (1..=128).contains(&key.len()) && key.bytes().all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}
