use anyhow::{bail, Context, Result};
use interprocess::local_socket::{prelude::*, Name, Stream};
use serde::{Deserialize, Serialize};
use std::{fs, path::PathBuf};

#[derive(Serialize, Deserialize)]
pub struct Entry {
    pub name: String,
    pub pid: u32,
    pub socket: String,
}

pub fn validate(name: &str) -> Result<()> {
    if name.is_empty()
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
    {
        bail!("session name must contain only letters, digits, '-' or '_'");
    }
    Ok(())
}
pub fn dir() -> Result<PathBuf> {
    if let Some(p) = std::env::var_os("ABHOST_DIR") {
        return Ok(p.into());
    }
    #[cfg(windows)]
    let base = std::env::var_os("LOCALAPPDATA").context("LOCALAPPDATA is not set")?;
    #[cfg(not(windows))]
    let base = std::env::var_os("HOME").context("HOME is not set")?;
    #[cfg(windows)]
    let path = PathBuf::from(base).join("agentbridge").join("sessions");
    #[cfg(not(windows))]
    let path = PathBuf::from(base).join(".agentbridge").join("sessions");
    Ok(path)
}
pub fn path(name: &str) -> Result<PathBuf> {
    validate(name)?;
    Ok(dir()?.join(format!("{name}.json")))
}
pub fn socket(name: &str) -> Result<String> {
    validate(name)?;
    #[cfg(windows)]
    {
        Ok(format!(r"\\.\pipe\agentbridge-{name}"))
    }
    #[cfg(not(windows))]
    {
        Ok(dir()?
            .join(format!("{name}.sock"))
            .to_string_lossy()
            .into_owned())
    }
}
pub fn local_name(socket: &str) -> Result<Name<'_>> {
    #[cfg(windows)]
    {
        Ok(socket
            .strip_prefix(r"\\.\pipe\")
            .unwrap_or(socket)
            .to_ns_name::<interprocess::local_socket::GenericNamespaced>()?)
    }
    #[cfg(not(windows))]
    {
        Ok(socket.to_fs_name::<interprocess::local_socket::GenericFilePath>()?)
    }
}
pub fn connect(name: &str) -> Result<Stream> {
    let entry: Entry = serde_json::from_slice(
        &fs::read(path(name)?).with_context(|| format!("session '{name}' does not exist"))?,
    )?;
    Stream::connect(local_name(&entry.socket)?)
        .with_context(|| format!("session '{name}' is not running"))
}
pub fn list() -> Result<Vec<Entry>> {
    let dir = dir()?;
    fs::create_dir_all(&dir)?;
    let mut entries = Vec::new();
    for item in fs::read_dir(dir)? {
        let item = item?;
        let path = item.path();
        if path.extension().and_then(|x| x.to_str()) != Some("json") {
            continue;
        }
        let entry = fs::read(&path)
            .ok()
            .and_then(|s| serde_json::from_slice::<Entry>(&s).ok());
        if let Some(entry) = entry {
            if crate::client::request(&entry.name, serde_json::json!({"cmd":"info"})).is_ok() {
                entries.push(entry);
                continue;
            }
        }
        let _ = fs::remove_file(path);
    }
    Ok(entries)
}
