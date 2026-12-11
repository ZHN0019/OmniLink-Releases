//! Authenticated local preface from the embedded core. Never trust a plain
//! PROXY header, forwarded HTTP field, or a claimed remote address.
use crate::omnilink_registration_udp::{binding, tailnet_ip};
use crate::omnilink_registration_wire::{
    GATEWAY_ENABLE_ENV, REGISTRATION_PROXY_BYTES, REGISTRATION_PROXY_MAGIC,
};
use hmac::{Hmac, Mac};
use sha2::Sha256;
use std::{
    io,
    net::{IpAddr, Ipv6Addr, SocketAddr},
    path::PathBuf,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::{io::AsyncReadExt, net::TcpStream};

fn invalid() -> io::Error {
    io::Error::new(
        io::ErrorKind::PermissionDenied,
        "Invalid local registration preface",
    )
}
pub(crate) fn decode(header: &[u8], capability: &str, now: u64) -> io::Result<SocketAddr> {
    if header.len() != REGISTRATION_PROXY_BYTES || header[..8] != REGISTRATION_PROXY_MAGIC {
        return Err(invalid());
    }
    let mut mac = Hmac::<Sha256>::new_from_slice(capability.as_bytes()).map_err(|_| invalid())?;
    mac.update(&header[..34]);
    mac.verify_slice(&header[34..]).map_err(|_| invalid())?;
    let stamp = u64::from_be_bytes(header[26..34].try_into().map_err(|_| invalid())?);
    if stamp.abs_diff(now) > 10 {
        return Err(invalid());
    }
    let ip = Ipv6Addr::from(<[u8; 16]>::try_from(&header[8..24]).map_err(|_| invalid())?);
    let ip = ip
        .to_ipv4_mapped()
        .map(IpAddr::V4)
        .unwrap_or(IpAddr::V6(ip));
    let port = u16::from_be_bytes(header[24..26].try_into().map_err(|_| invalid())?);
    if !tailnet_ip(ip) || port < 1024 {
        return Err(invalid());
    }
    Ok(SocketAddr::new(ip, port))
}
pub async fn peer_address(stream: &mut TcpStream, peer: SocketAddr) -> io::Result<SocketAddr> {
    if std::env::var(GATEWAY_ENABLE_ENV).as_deref() != Ok("1") {
        return Ok(peer);
    }
    let path = std::env::var_os("OMNILINK_NETWORK_BINDING")
        .map(PathBuf::from)
        .ok_or_else(invalid)?;
    let mut prefix = [0u8; 8];
    // Native TCP and the upstream self-test retain their original framing.
    // An enabled core writes its whole preface before forwarding client data.
    let matched = tokio::time::timeout(Duration::from_secs(3), async {
        loop {
            let count = stream.peek(&mut prefix).await?;
            if count == 0 {
                return Err(invalid());
            }
            if prefix[..count] != REGISTRATION_PROXY_MAGIC[..count] {
                return Ok(false);
            }
            if count == 8 {
                return Ok(true);
            }
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    })
    .await
    .map_err(|_| invalid())??;
    if !matched {
        return Ok(peer);
    }
    if !peer.ip().to_canonical().is_loopback() {
        return Err(invalid());
    }
    let mut header = [0u8; REGISTRATION_PROXY_BYTES];
    tokio::time::timeout(Duration::from_secs(3), stream.read_exact(&mut header))
        .await
        .map_err(|_| invalid())??;
    let broker = binding(&path)?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| invalid())?
        .as_secs();
    decode(&header, &broker.password, now)
}
