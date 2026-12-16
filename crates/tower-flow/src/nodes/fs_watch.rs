use anyhow::{ensure, Result};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{fs::File, io::Read, path::Path};

#[cfg(unix)]
fn open_file(root: &Path, path: &str) -> Result<File> {
    use std::{ffi::CString, os::{fd::{AsRawFd, FromRawFd}, unix::fs::OpenOptionsExt}};
    let mut file = std::fs::OpenOptions::new().read(true).custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW).open("/")?;
    let components: Vec<_> = root.components().filter_map(|part| match part {
        std::path::Component::RootDir => None,
        _ => Some(part.as_os_str().as_encoded_bytes()),
    }).chain(path.split('/').map(str::as_bytes)).collect();
    for (index, part) in components.iter().enumerate() {
        ensure!(!matches!(*part, b"." | b".."), "unsafe filesystem root");
        let part = CString::new(*part)?;
        let directory = if index + 1 < components.len() { libc::O_DIRECTORY } else { 0 };
        // SAFETY: valid open descriptor and NUL-terminated path; no creation flags.
        let descriptor = unsafe { libc::openat(file.as_raw_fd(), part.as_ptr(), libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC | directory) };
        if descriptor < 0 { return Err(std::io::Error::last_os_error().into()); }
        // SAFETY: openat returned an owned descriptor.
        file = unsafe { File::from_raw_fd(descriptor) };
    }
    Ok(file)
}
#[cfg(not(unix))]
fn open_file(_root: &Path, _path: &str) -> Result<File> { anyhow::bail!("secure filesystem watcher unavailable on this platform") }

pub fn snapshot(root: &Path, path: &str) -> Result<Value> {
    ensure!(root.is_absolute(), "filesystem root must be absolute");
    super::validate_relative(path)?;
    let file = match open_file(root, path) {
        Ok(file) => file,
        Err(err) if err.downcast_ref::<std::io::Error>().is_some_and(|e| e.kind() == std::io::ErrorKind::NotFound) =>
            return Ok(json!({"exists":false,"size":null,"mtime_ms":null,"sha256":null})),
        Err(err) => return Err(err),
    };
    const MAX: u64 = 16 * 1024 * 1024;
    let metadata = file.metadata()?;
    ensure!(metadata.is_file() && metadata.len() <= MAX, "watch requires a regular file up to 16 MiB");
    let modified = metadata.modified()?;
    let mut digest = Sha256::new();
    let mut file = file.take(MAX + 1);
    let size = std::io::copy(&mut file, &mut digest)?;
    let after = file.get_ref().metadata()?;
    ensure!(size <= MAX && size == metadata.len() && after.len() == size && after.modified()? == modified, "watched file changed while being read");
    let mtime = modified.duration_since(std::time::UNIX_EPOCH).map_or_else(|e| -(e.duration().as_millis() as i64), |d| d.as_millis() as i64);
    Ok(json!({"exists":true,"size":size,"mtime_ms":mtime,"sha256":format!("{:x}",digest.finalize())}))
}
