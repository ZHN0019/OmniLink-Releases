//! Fixed-port registration for a native rendezvous server. The control socket
//! owns the listener; no credentials or datagram contents enter diagnostics.
pub use crate::omnilink_registration_wire::GATEWAY_ENABLE_ENV;
use crate::omnilink_registration_wire::{
    LOCAL_REGISTRATION_PORT, NATIVE_REGISTRATION_STATUS_FILE, NATIVE_UDP_LISTEN_COMMAND,
    NATIVE_UDP_REGISTRATION_PORT, VERSION,
};
use std::{
    io::{self, Read},
    net::{IpAddr, Ipv4Addr, SocketAddr},
    path::Path,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpStream, UdpSocket},
};

pub fn tailnet_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => ip.octets()[0] == 100 && (64..128).contains(&ip.octets()[1]),
        IpAddr::V6(ip) => ip.segments()[..3] == [0xfd7a, 0x115c, 0xa1e0],
    }
}
pub fn registration_listener_port(port: u16) -> bool {
    port == NATIVE_UDP_REGISTRATION_PORT || port == LOCAL_REGISTRATION_PORT
}
pub fn available(path: &Path) -> bool {
    binding(path).is_ok()
        && path
            .parent()
            .and_then(|p| read_private(&p.join("native-engine.json"), true).ok())
            .is_some_and(|v| v["registration_udp"].as_bool() == Some(true))
}
pub fn listener_ready(path: &Path) -> bool {
    available(path)
        && path
            .parent()
            .and_then(|p| read_private(&p.join(NATIVE_REGISTRATION_STATUS_FILE), true).ok())
            .is_some_and(|v| v["listeners"].as_u64() == Some(1))
}
pub(super) struct RegistrationBinding {
    address: SocketAddr,
    username: String,
    pub(super) password: String,
}
pub struct RegistrationSocket {
    socket: UdpSocket,
    control: TcpStream,
}
fn invalid() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidData,
        "Invalid native UDP registration binding",
    )
}
fn read_private(path: &Path, fresh: bool) -> io::Result<serde_json::Value> {
    let metadata = std::fs::symlink_metadata(path)?;
    if !metadata.is_file() || metadata.file_type().is_symlink() || metadata.len() > 4096 {
        return Err(invalid());
    }
    if fresh && metadata.modified()?.elapsed().map_err(|_| invalid())? > Duration::from_secs(10) {
        return Err(invalid());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o077 != 0 {
            return Err(invalid());
        }
    }
    let mut data = Vec::new();
    std::fs::File::open(path)?
        .take(4097)
        .read_to_end(&mut data)?;
    if data.len() > 4096 {
        return Err(invalid());
    }
    serde_json::from_slice(&data).map_err(|_| invalid())
}
pub(super) fn binding(path: &Path) -> io::Result<RegistrationBinding> {
    if !path.is_absolute() {
        return Err(invalid());
    }
    let core = read_private(path, false)?;
    let endpoint = |value: &serde_json::Value| -> io::Result<SocketAddr> {
        let addr: SocketAddr = value
            .as_str()
            .ok_or_else(invalid)?
            .parse()
            .map_err(|_| invalid())?;
        if !addr.ip().is_loopback() || addr.port() == 0 {
            return Err(invalid());
        }
        Ok(addr)
    };
    let hex = |value: &serde_json::Value| {
        value
            .as_str()
            .is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
    };
    endpoint(&core["control_address"])?;
    let addresses = core["addresses"].as_array().ok_or_else(invalid)?;
    if core["protocol_version"].as_u64() != Some(VERSION as u64)
        || !hex(&core["capability"])
        || !hex(&core["binary_sha256"])
        || addresses.len() > 4
        || !addresses.iter().all(|v| {
            v.as_str()
                .and_then(|s| s.parse().ok())
                .is_some_and(tailnet_ip)
        })
    {
        return Err(invalid());
    }
    if core["ready"].as_bool() != Some(true) {
        return Err(io::Error::new(
            io::ErrorKind::NotConnected,
            "Native network is not ready",
        ));
    }
    let native = read_private(
        &path
            .parent()
            .ok_or_else(invalid)?
            .join("native-engine.json"),
        true,
    )?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| invalid())?
        .as_secs();
    let expiry = native["expires_at_unix"].as_u64().ok_or_else(invalid)?;
    let username = native["username"].as_str().ok_or_else(invalid)?;
    let password = native["password"].as_str().ok_or_else(invalid)?;
    if username != "omnilink"
        || password != core["capability"].as_str().ok_or_else(invalid)?
        || expiry <= now
        || expiry > now.saturating_add(15)
    {
        return Err(invalid());
    }
    Ok(RegistrationBinding {
        address: endpoint(&native["address"])?,
        username: username.into(),
        password: password.into(),
    })
}
pub(super) fn encode(peer: SocketAddr, payload: &[u8]) -> io::Result<Vec<u8>> {
    if !tailnet_ip(peer.ip()) || peer.port() < 1024 {
        return Err(invalid());
    }
    let mut packet = vec![0, 0, 0];
    match peer.ip() {
        IpAddr::V4(ip) => {
            packet.push(1);
            packet.extend_from_slice(&ip.octets());
        }
        IpAddr::V6(ip) => {
            packet.push(4);
            packet.extend_from_slice(&ip.octets());
        }
    }
    packet.extend_from_slice(&peer.port().to_be_bytes());
    if packet.len() + payload.len() > 65507 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Registration datagram too large",
        ));
    }
    packet.extend_from_slice(payload);
    Ok(packet)
}
pub(super) fn decode(packet: &[u8]) -> Option<(SocketAddr, &[u8])> {
    if packet.len() < 4 || packet[..3] != [0, 0, 0] {
        return None;
    }
    let size = match packet[3] {
        1 => 4,
        4 => 16,
        _ => return None,
    };
    let address = packet.get(4..4 + size)?;
    let ip = match size {
        4 => IpAddr::from(<[u8; 4]>::try_from(address).ok()?),
        16 => IpAddr::from(<[u8; 16]>::try_from(address).ok()?),
        _ => return None,
    };
    let port = packet.get(4 + size..6 + size)?;
    let peer = SocketAddr::new(ip, u16::from_be_bytes([port[0], port[1]]));
    if !tailnet_ip(peer.ip()) || peer.port() < 1024 {
        return None;
    }
    Some((peer, &packet[6 + size..]))
}
impl RegistrationSocket {
    pub async fn listen_from(path: &Path) -> io::Result<Self> {
        let binding = binding(path)?;
        tokio::time::timeout(Duration::from_secs(5), Self::connect(binding))
            .await
            .map_err(|_| {
                io::Error::new(io::ErrorKind::TimedOut, "Native UDP registration timed out")
            })?
    }
    async fn connect(binding: RegistrationBinding) -> io::Result<Self> {
        let socket = UdpSocket::bind((Ipv4Addr::LOCALHOST, 0)).await?;
        let mut control = TcpStream::connect(binding.address).await?;
        control.write_all(&[5, 1, 2]).await?;
        let mut response = [0; 2];
        control.read_exact(&mut response).await?;
        if response != [5, 2] {
            return Err(invalid());
        }
        let mut auth = vec![1, binding.username.len() as u8];
        auth.extend_from_slice(binding.username.as_bytes());
        auth.push(binding.password.len() as u8);
        auth.extend_from_slice(binding.password.as_bytes());
        control.write_all(&auth).await?;
        control.read_exact(&mut response).await?;
        if response != [1, 0] {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "Native UDP registration authentication failed",
            ));
        }
        let mut request = vec![5, NATIVE_UDP_LISTEN_COMMAND, 0, 1, 127, 0, 0, 1];
        request.extend_from_slice(&socket.local_addr()?.port().to_be_bytes());
        request.extend_from_slice(&NATIVE_UDP_REGISTRATION_PORT.to_be_bytes());
        control.write_all(&request).await?;
        let mut reply = [0; 10];
        control.read_exact(&mut reply).await?;
        if reply[..8] != [5, 0, 0, 1, 127, 0, 0, 1] {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "Native UDP registration is not available",
            ));
        }
        let port = u16::from_be_bytes([reply[8], reply[9]]);
        if port == 0 {
            return Err(invalid());
        }
        socket.connect((Ipv4Addr::LOCALHOST, port)).await?;
        Ok(Self { socket, control })
    }
    pub async fn send_to(&self, payload: &[u8], peer: SocketAddr) -> io::Result<usize> {
        self.socket.send(&encode(peer, payload)?).await?;
        Ok(payload.len())
    }
    pub async fn recv_from(&self, buffer: &mut [u8]) -> io::Result<(usize, SocketAddr)> {
        let mut packet = vec![0; 65507];
        let mut probe = [0; 1];
        for _ in 0..16 {
            let length = tokio::select! {
                _ = self.control.peek(&mut probe) => return Err(io::Error::new(io::ErrorKind::ConnectionAborted, "Native registration control ended")),
                value = self.socket.recv(&mut packet) => value?,
            };
            if let Some((peer, payload)) = decode(&packet[..length]) {
                if payload.len() > buffer.len() {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "Registration receive buffer is too small",
                    ));
                }
                buffer[..payload.len()].copy_from_slice(payload);
                return Ok((payload.len(), peer));
            }
        }
        Err(invalid())
    }
}
