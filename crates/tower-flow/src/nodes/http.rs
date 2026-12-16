use super::{Failure, Profile};
use anyhow::{ensure, Result};
use reqwest::{Client, Url};
use serde_json::{json, Value};
use std::{net::{IpAddr, SocketAddr}, time::Duration};

pub fn literal_ip(url: &Url) -> Option<IpAddr> {
    url.host_str()?.trim_matches(['[', ']']).parse().ok()
}
pub fn origin_url(origin: &str) -> Result<Url> {
    let url = Url::parse(origin)?;
    ensure!(matches!(url.scheme(), "http" | "https") && url.has_host() && url.username().is_empty()
        && url.password().is_none() && !origin.split('/').nth(2).is_some_and(|host| host.contains('@'))
        && url.path() == "/" && url.query().is_none() && url.fragment().is_none(), "invalid HTTP origin");
    Ok(url)
}
pub fn validate_path(path: &str) -> Result<()> {
    ensure!(path.starts_with('/') && !path.starts_with("//") && path.len() <= 2048
        && path.bytes().all(|b| b.is_ascii_alphanumeric() || b"/-._~".contains(&b))
        && !path.split('/').any(|s| matches!(s, "." | "..")), "invalid literal URL path");
    Ok(())
}
pub fn under_prefix(path: &str, prefix: &str) -> bool {
    path == prefix || (path.starts_with(prefix) && (prefix.ends_with('/') || path.as_bytes().get(prefix.len()) == Some(&b'/')))
}
pub fn sensitive_header(k: &str) -> bool {
    matches!(k.to_ascii_lowercase().as_str(), "authorization" | "proxy-authorization" | "cookie" | "set-cookie" | "x-api-key" | "api-key")
}
pub fn validate_options(c: &Value) -> Result<()> {
    if let Some(v) = c.get("headers") {
        let headers = v.as_object().ok_or_else(|| anyhow::anyhow!("headers must be an object"))?;
        ensure!(headers.len() <= 32, "too many headers");
        for (key, value) in headers {
            ensure!(!sensitive_header(key), "use an owner-managed credential reference for authentication");
            let header = reqwest::header::HeaderName::from_bytes(key.as_bytes())?;
            ensure!(!matches!(header.as_str(), "host" | "content-length" | "transfer-encoding" | "connection" | "upgrade" | "te" | "trailer"), "reserved HTTP header");
            let value = value.as_str().ok_or_else(|| anyhow::anyhow!("expected header string"))?;
            reqwest::header::HeaderValue::from_str(value)?;
        }
    }
    ensure!(c.get("expected_status").is_none_or(|v| v.as_u64().is_some_and(|n| (100..=599).contains(&n))), "invalid status assertion");
    ensure!(c.get("response").is_none_or(|v| matches!(v.as_str(), Some("json" | "text"))), "invalid response format");
    Ok(())
}

pub async fn client(url: &Url, allowed: &[IpAddr], timeout: Duration) -> Result<Client, Failure> {
    let host = url.host_str().ok_or_else(|| Failure::permanent("missing HTTP host"))?;
    let port = url.port_or_known_default().ok_or_else(|| Failure::permanent("missing HTTP port"))?;
    let mut builder = Client::builder().no_proxy().redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never()).timeout(timeout);
    // An explicit IP allowlist applies to every address, including loopback,
    // link-local (including metadata), and IPv6 unique-local addresses.
    if let Some(ip) = literal_ip(url) {
        if !allowed.contains(&ip) { return Err(Failure::permanent("address outside profile allowlist")); }
    } else {
        let resolved = tokio::time::timeout(timeout, tokio::net::lookup_host((host, port))).await
            .map_err(|_| Failure::before_dispatch("DNS lookup timed out"))?
            .map_err(|_| Failure::before_dispatch("DNS lookup failed"))?;
        let addresses: Vec<SocketAddr> = resolved.filter(|address| allowed.contains(&address.ip())).collect();
        if addresses.is_empty() { return Err(Failure::permanent("DNS returned no allowed addresses")); }
        builder = builder.resolve_to_addrs(host, &addresses);
    }
    builder.build().map_err(|_| Failure::permanent("could not configure HTTP client"))
}

pub async fn response_body(mut response: reqwest::Response, as_text: bool) -> Result<Value, Failure> {
    let mut buffer = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| Failure::transient("HTTP response interrupted"))? {
        if buffer.len() + chunk.len() > crate::VALUE_MAX { return Err(Failure::permanent("HTTP response exceeds 64 KiB")); }
        buffer.extend_from_slice(&chunk);
    }
    if as_text {
        String::from_utf8(buffer).map(Value::String).map_err(|_| Failure::permanent("HTTP response is not UTF-8"))
    } else {
        serde_json::from_slice(&buffer).map_err(|_| Failure::permanent("HTTP response is not JSON"))
    }
}

pub async fn run(c: &Value, profile: &Profile, effect_key: &str, timeout: Duration) -> Result<Value, Failure> {
    let Profile::Http { origin, allowed_ips, credential_env, dedupe_header, .. } = profile else { return Err(Failure::permanent("invalid HTTP profile")); };
    let mut url = origin_url(origin).map_err(Failure::permanent)?;
    url.set_path(super::string(c, "path").map_err(Failure::permanent)?);
    let client = client(&url, allowed_ips, timeout).await?;
    let mut request = if c["method"] == "POST" { client.post(url).json(&c["body"]) } else { client.get(url) };
    if let Some(headers) = c["headers"].as_object() {
        for (name, value) in headers {
            request = request.header(name, value.as_str().ok_or_else(|| Failure::permanent("invalid header"))?);
        }
    }
    if let Some(name) = credential_env { request = request.bearer_auth(std::env::var(name).map_err(|_| Failure::permanent("profile credential unavailable"))?); }
    if let Some(name) = dedupe_header { request = request.header(name, effect_key); }
    let response = request.send().await.map_err(|_| Failure::transient("HTTP transport failed"))?;
    let status = response.status();
    if (status.as_u16() == 429 || status.is_server_error())
        && c["expected_status"].as_u64() != Some(u64::from(status.as_u16())) {
        return Err(Failure::transient(format!("HTTP status {status}")));
    }
    if let Some(expected) = c["expected_status"].as_u64() {
        if u64::from(status.as_u16()) != expected { return Err(Failure::permanent(format!("unexpected HTTP status {status}"))); }
    } else if !status.is_success() {
        return Err(Failure::permanent(format!("HTTP status {status}")));
    }
    let body = response_body(response, c["response"] == "text").await?;
    Ok(json!({"status":status.as_u16(),"body":body}))
}
