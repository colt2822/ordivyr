use super::Failure;
use serde_json::{json, Value};
use std::{path::Path, process::Stdio};
use tokio::{io::{AsyncRead, AsyncReadExt}, process::Command};

const OUTPUT_LIMIT: usize = 8000;

/// CLI binaries a profile may name, either bare or as the basename of an absolute path.
pub const ALLOWED_COMMANDS: [&str; 3] = ["agy", "claude", "codex"];

/// True when `command` is an allowlisted name, or an absolute file whose basename is allowlisted.
pub fn command_allowed(command: &str) -> bool {
    let path = Path::new(command);
    if path.is_absolute() {
        path.is_file() && path.file_name().and_then(|n| n.to_str()).is_some_and(|n| ALLOWED_COMMANDS.contains(&n))
    } else {
        ALLOWED_COMMANDS.contains(&command)
    }
}

/// Reject tasks that a CLI could parse as an option (leading `-`, after whitespace) or that are malformed.
pub fn validate_task(task: &str) -> anyhow::Result<()> {
    anyhow::ensure!(!task.trim().is_empty() && task.chars().count() <= 4000 && !task.contains('\0'), "invalid CLI task");
    anyhow::ensure!(!task.trim_start().starts_with('-'), "CLI task must not begin with '-'");
    Ok(())
}

fn clipped_output(raw: &[u8], secrets: &[String], complete: bool) -> String {
    // Withhold a suffix that may be the start of a credential split across reads.
    let mut end = raw.len();
    if !complete {
        for secret in secrets {
            let secret = secret.as_bytes();
            let max_prefix = raw.len().min(secret.len().saturating_sub(1));
            if let Some(size) = (1..=max_prefix).rev().find(|&size| raw.ends_with(&secret[..size])) {
                end = end.min(raw.len() - size);
            }
        }
    }
    // Withholding a partial match must not cut through a complete match.
    while end < raw.len() {
        let earlier = secrets.iter().filter_map(|secret| {
            let bytes = secret.as_bytes();
            let low = end.saturating_sub(bytes.len().saturating_sub(1));
            (low..end).find(|&start| raw[start..].starts_with(bytes))
        }).min();
        match earlier {
            Some(start) => end = start,
            None => break,
        }
    }
    let mut text = String::from_utf8_lossy(&raw[..end]).into_owned();
    for secret in secrets {
        text = text.replace(secret, "[REDACTED]");
    }
    let mut encoded = 0;
    let mut clipped = String::new();
    for ch in text.chars() {
        encoded += if ch <= '\u{1f}' { 6 } else if matches!(ch, '"' | '\\') { 2 } else { ch.len_utf8() };
        if clipped.len() + ch.len_utf8() > OUTPUT_LIMIT || encoded > crate::VALUE_MAX / 3 {
            break;
        }
        clipped.push(ch);
    }
    clipped
}

async fn capture(
    mut reader: impl AsyncRead + Unpin,
    stream: &str,
    secrets: &[String],
    log: &(impl Fn(&str, &str) -> anyhow::Result<()> + Sync),
) -> anyhow::Result<String> {
    let limit = OUTPUT_LIMIT + secrets.iter().map(String::len).max().unwrap_or_default();
    let mut raw = Vec::new();
    let mut chunk = [0; 2048];
    let mut previous = String::new();
    let mut truncated = false;
    loop {
        let size = reader.read(&mut chunk).await?;
        let kept = size.min(limit - raw.len());
        raw.extend_from_slice(&chunk[..kept]);
        truncated |= size > kept;
        if kept > 0 || size == 0 {
            let output = clipped_output(&raw, secrets, size == 0 && !truncated);
            if output != previous {
                log(stream, &output)?;
                previous = output;
            }
        }
        if size == 0 {
            return Ok(previous);
        }
    }
}

pub async fn run(input: &Value, launcher: &Path, command: &str, room: &Path, secrets: &[String], log: impl Fn(&str, &str) -> anyhow::Result<()> + Send + Sync) -> Result<Value, Failure> {
    let task = super::string(input, "task").map_err(Failure::permanent)?;
    // Defense in depth: admission already checks this, but never trust stored input at spawn time.
    validate_task(task).map_err(Failure::permanent)?;
    if !command_allowed(command) { return Err(Failure::permanent("unsupported CLI command")); }
    let mut process = Command::new(launcher);
    process.arg(room).arg(command);
    match command {
        "agy" | "claude" => { process.args(["-p", task]); }
        "codex" => { process.args(["exec", "--", task]); }
        _ => { process.args(["--", task]); }
    }
    process.current_dir(room).env_clear().stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped()).kill_on_drop(true);
    for key in ["PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL",
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"] {
        if let Some(value) = std::env::var_os(key) { process.env(key, value); }
    }
    let mut child = process.spawn().map_err(|_| Failure::permanent("could not launch confined CLI"))?;
    let stdout = child.stdout.take().ok_or_else(|| Failure::transient("missing CLI stdout"))?;
    let stderr = child.stderr.take().ok_or_else(|| Failure::transient("missing CLI stderr"))?;
    let (status, stdout, stderr) = tokio::try_join!(
        async { Ok::<_, anyhow::Error>(child.wait().await?) },
        capture(stdout, "stdout", secrets, &log),
        capture(stderr, "stderr", secrets, &log),
    )
        .map_err(|_| Failure::transient("CLI acknowledgement lost"))?;
    if !status.success() { return Err(Failure::permanent(format!("CLI exited with {status}"))); }
    Ok(json!({"returncode":status.code(),"stdout":stdout,"stderr":stderr}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_leading_dash_tasks() {
        for task in ["--dangerously-skip-permissions", "-p x", "  --model evil", "\n\t-x"] {
            assert!(validate_task(task).is_err(), "{task:?} must be rejected");
        }
        assert!(validate_task("summarize - the report").is_ok());
    }

    #[tokio::test]
    async fn run_refuses_dash_task_and_unlisted_command_before_spawn() {
        let launcher = std::env::current_exe().unwrap();
        let room = std::env::temp_dir();
        for command in ["agy", "claude", "codex"] {
            let err = run(&json!({"task":"--version"}), &launcher, command, &room, &[], |_, _| Ok(())).await.unwrap_err();
            assert_eq!(err.message, "CLI task must not begin with '-'", "{command}");
        }
        let err = run(&json!({"task":"hello"}), &launcher, "rm", &room, &[], |_, _| Ok(())).await.unwrap_err();
        assert_eq!(err.message, "unsupported CLI command");
    }

    #[test]
    fn command_allowlist_is_by_basename() {
        assert!(command_allowed("claude") && !command_allowed("sh") && !command_allowed("../claude"));
        let exe = std::env::current_exe().unwrap();
        assert!(!command_allowed(exe.to_str().unwrap()), "absolute path with non-allowlisted basename");
    }
}
