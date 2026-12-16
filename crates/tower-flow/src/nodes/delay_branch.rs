use crate::schema::Node;
use serde_json::{json, Value};

pub(crate) fn duration(node: &Node, input: &Value) -> Option<i64> {
    (node.kind == "delay").then(|| input["duration_ms"].as_i64()).flatten()
}

pub(super) fn branch(input: &Value) -> Value {
    if let Some(cases) = input["cases"].as_object() {
        let port = cases.iter()
            .filter(|(_, value)| value.as_bool() == Some(true))
            .map(|(key, _)| key.as_str())
            .min()
            .unwrap_or("default");
        json!({"case":port})
    } else {
        json!({"value":input["condition"]})
    }
}
