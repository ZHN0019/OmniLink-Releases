//! Process-only OmniLink transport. Never changes persisted RustDesk proxy settings.
use crate::config::Socks5Server;
use std::{
    io::Read,
    path::{Path, PathBuf},
    time::Duration,
};

fn private_json(path: &Path, limit: u64) -> Option<serde_json::Value> {
    let metadata = std::fs::symlink_metadata(path).ok()?;
    if !metadata.is_file() || metadata.file_type().is_symlink() || metadata.len() > limit {
        return None;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o077 != 0 {
            return None;
        }
    }
    let mut data = Vec::new();
    std::fs::File::open(path)
        .ok()?
        .take(limit + 1)
        .read_to_end(&mut data)
        .ok()?;
    if data.len() as u64 > limit {
        return None;
    }
    serde_json::from_slice(&data).ok()
}

fn path() -> Option<PathBuf> {
    if let Some(binding) = std::env::var_os("OMNILINK_NETWORK_BINDING") {
        let binding = PathBuf::from(binding);
        if !binding.is_absolute() {
            return None;
        }
        return Some(binding.parent()?.join("native-engine.json"));
    }
    // Protected host metadata is installed by the existing signed helper. It
    // supplies only a profile path, never code or a process to execute as root.
    #[cfg(windows)]
    let root = PathBuf::from(std::env::var_os("ProgramFiles")?).join("OmniLink/remote-engine");
    #[cfg(not(windows))]
    let root = PathBuf::from("/usr/lib/omnilink/remote-engine");
    if let Some(host) = private_json(&root.join("host.json"), 32768) {
        let profile = PathBuf::from(host["profile_directory"].as_str()?);
        if !profile.is_absolute() {
            return None;
        }
        return Some(profile.join("embedded-network/native-engine.json"));
    }
    // Linux's root service drops to the logged-in desktop user for capture.
    // That worker cannot read root-only host.json. Resolve its own profile;
    // descriptor permissions, loopback endpoint and lease checks
    // below still apply. Never expose the protected host credentials to it.
    #[cfg(target_os = "linux")]
    {
        let config = match std::env::var_os("XDG_CONFIG_HOME") {
            Some(directory) if !directory.is_empty() => PathBuf::from(directory),
            _ => PathBuf::from(std::env::var_os("HOME")?).join(".config"),
        };
        return user_descriptor(&config);
    }
    #[cfg(not(target_os = "linux"))]
    None
}

#[cfg(any(target_os = "linux", test))]
fn user_descriptor(config: &Path) -> Option<PathBuf> {
    config
        .is_absolute()
        .then(|| config.join("com.omnilink.app/embedded-network/native-engine.json"))
}

pub(crate) struct Binding {
    pub server: Socks5Server,
    pub datagrams: bool,
}
pub(crate) fn tailnet_address(address: std::net::SocketAddr) -> bool {
    match address.ip() {
        std::net::IpAddr::V4(ip) => ip.octets()[0] == 100 && (64..=127).contains(&ip.octets()[1]),
        std::net::IpAddr::V6(ip) => ip.segments()[..3] == [0xfd7a, 0x115c, 0xa1e0],
    }
}
pub(crate) fn binding_for(address: std::net::SocketAddr) -> Option<Binding> {
    if !tailnet_address(address) {
        return None;
    }
    read(&path()?)
}
pub(crate) fn socks_for(target: &str) -> Option<Socks5Server> {
    binding_for(target.parse().ok()?).map(|binding| binding.server)
}
pub(crate) fn tcp_only() -> bool {
    read(&match path() {
        Some(path) => path,
        None => return false,
    })
    .is_some_and(|binding| !binding.datagrams)
}
pub(crate) fn udp_enabled() -> bool {
    path()
        .and_then(|path| read(&path))
        .is_some_and(|binding| binding.datagrams)
}
fn read(path: &Path) -> Option<Binding> {
    // A dead core must not leave a permanent proxy behind. A running service
    // refreshes this private descriptor every two seconds, including after GUI exit.
    if std::fs::metadata(path)
        .ok()?
        .modified()
        .ok()?
        .elapsed()
        .ok()?
        > Duration::from_secs(10)
    {
        return None;
    }
    let value = private_json(path, 4096)?;
    if let Some(expiry) = value.get("expires_at_unix") {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .ok()?
            .as_secs();
        let expiry = expiry.as_u64()?;
        if expiry <= now || expiry > now.saturating_add(15) {
            return None;
        }
    }
    let address = value["address"]
        .as_str()?
        .parse::<std::net::SocketAddr>()
        .ok()?;
    let username = value["username"].as_str()?;
    let password = value["password"].as_str()?;
    if !address.ip().is_loopback()
        || address.port() == 0
        || username != "omnilink"
        || password.len() != 64
        || !password.bytes().all(|v| v.is_ascii_hexdigit())
    {
        return None;
    }
    Some(Binding {
        server: Socks5Server {
            proxy: address.to_string(),
            username: username.into(),
            password: password.into(),
        },
        datagrams: value["datagrams"].as_bool().unwrap_or(false),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn desktop_worker_uses_only_an_absolute_private_profile() {
        assert!(user_descriptor(Path::new("relative-profile")).is_none());
        let directory = std::env::temp_dir().join("omnilink-worker-config");
        assert_eq!(
            user_descriptor(&directory),
            Some(directory.join("com.omnilink.app/embedded-network/native-engine.json"))
        );
    }
    #[test]
    fn descriptor_rejects_nonlocal_endpoints_and_malformed_credentials() {
        let root =
            std::env::temp_dir().join(format!("omnilink-adapter-test-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("descriptor.json");
        for (address, password, valid) in [
            ("127.0.0.1:12345", "a".repeat(64), true),
            ("100.64.1.1:12345", "a".repeat(64), false),
            ("127.0.0.1:0", "a".repeat(64), false),
            ("127.0.0.1:12345", "injected\r\nheader".into(), false),
        ] {
            std::fs::write(
                &path,
                serde_json::json!({"address":address,"username":"omnilink","password":password})
                    .to_string(),
            )
            .unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
            }
            assert_eq!(read(&path).is_some(), valid);
        }
        let _ = std::fs::remove_file(path);
        let _ = std::fs::remove_dir(root);
    }
    #[test]
    fn copying_a_descriptor_does_not_renew_its_embedded_expiry() {
        let root =
            std::env::temp_dir().join(format!("omnilink-expiry-test-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("descriptor.json");
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs();
        for (expiry, accepted) in [(now - 1, false), (now + 10, true), (now + 3600, false)] {
            std::fs::write(&path,serde_json::json!({"address":"127.0.0.1:12345","username":"omnilink","password":"a".repeat(64),"datagrams":true,"expires_at_unix":expiry}).to_string()).unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
            }
            assert_eq!(read(&path).is_some(), accepted);
        }
        let _ = std::fs::remove_file(path);
        let _ = std::fs::remove_dir(root);
    }
}
