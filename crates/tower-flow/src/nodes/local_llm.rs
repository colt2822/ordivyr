use super::{http, Failure, Profile};
use std::time::Duration;
use serde_json::{json, Value};

pub async fn run(c: &Value, profile: &Profile, timeout: Duration) -> Result<Value, Failure> {
    let Profile::LocalLlm { origin, model } = profile else { return Err(Failure::permanent("invalid model profile")); };
    let mut url = http::origin_url(origin).map_err(Failure::permanent)?;
    let ip = http::literal_ip(&url).filter(|ip| ip.is_loopback()).ok_or_else(|| Failure::permanent("model endpoint must be loopback"))?;
    let completion = c["mode"] == "completion";
    url.set_path(if completion { "/v1/completions" } else { "/v1/chat/completions" });
    let client = http::client(&url, &[ip], timeout).await?;
    let prompt = super::string(c, "prompt").map_err(Failure::permanent)?;
    let mut body = json!({"model":model,"max_tokens":1024,"stream":false});
    if completion {
        body["prompt"] = json!(prompt);
    } else {
        body["messages"] = json!([{"role":"user","content":prompt}]);
        if c["structured_json"] == true {
            body["response_format"] = json!({"type":"json_object"});
        }
    }
    let response = client.post(url).json(&body).send().await.map_err(|_| Failure::transient("model transport failed"))?;
    let status = response.status();
    if status.as_u16() == 429 || status.is_server_error() { return Err(Failure::transient(format!("model status {status}"))); }
    if !status.is_success() { return Err(Failure::permanent(format!("model status {status}"))); }
    let body = http::response_body(response, false).await?;
    let choice = &body["choices"][0];
    let content = if completion { &choice["text"] } else { &choice["message"]["content"] };
    let text = content.as_str().ok_or_else(|| Failure::permanent("model response missing text"))?;
    let mut result = json!({"text":text,"model":model});
    if c["structured_json"] == true {
        let parsed: Value = serde_json::from_str(text).map_err(|_| Failure::permanent("model did not return JSON"))?;
        if !parsed.is_object() { return Err(Failure::permanent("model did not return a JSON object")); }
        result["json"] = parsed;
    }
    Ok(result)
}
