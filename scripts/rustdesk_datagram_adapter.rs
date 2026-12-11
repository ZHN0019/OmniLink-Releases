//! Native UDP for ordinary destinations; authenticated userspace UDP for an
//! explicitly approved overlay address. A single association retains its virtual
//! source port through the NAT test, peer punch and KCP session.
use std::{
    io,
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    ops::Deref,
    sync::RwLock,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{lookup_host, TcpStream, ToSocketAddrs, UdpSocket as NativeUdp},
    sync::{watch, OnceCell},
};

/// A process-only policy, valid only for the current authenticated core lease.
pub fn managed_udp_enabled() -> bool {
    crate::omnilink_network::udp_enabled()
}

/// Old OmniLink relay URLs left a cached per-peer relay preference. An admitted
/// automatic transport may ignore that cache, while an explicit relay request
/// and every session without the live UDP lease retain upstream behavior.
pub fn force_relay(saved: bool, explicit: bool) -> bool {
    select_force_relay(saved, explicit, managed_udp_enabled())
}
fn select_force_relay(saved: bool, explicit: bool, managed_udp: bool) -> bool {
    explicit || (saved && !managed_udp)
}

#[cfg(test)]
mod relay_policy_tests {
    #[test]
    fn explicit_relay_wins_and_expired_managed_policy_restores_saved_preference() {
        for saved in [false, true] {
            for explicit in [false, true] {
                assert_eq!(
                    super::select_force_relay(saved, explicit, false),
                    saved || explicit
                );
                assert_eq!(super::select_force_relay(saved, explicit, true), explicit);
            }
        }
    }
}

struct Association {
    socket: NativeUdp,
    _control: TcpStream,
}
fn invalid() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidData,
        "Invalid local datagram adapter response",
    )
}
fn encode(address: SocketAddr, data: &[u8]) -> io::Result<Vec<u8>> {
    if !crate::omnilink_network::tailnet_address(address) || address.port() < 1024 {
        return Err(invalid());
    }
    let mut packet = vec![0, 0, 0];
    match address.ip() {
        IpAddr::V4(ip) => {
            packet.push(1);
            packet.extend_from_slice(&ip.octets());
        }
        IpAddr::V6(ip) => {
            packet.push(4);
            packet.extend_from_slice(&ip.octets());
        }
    }
    packet.extend_from_slice(&address.port().to_be_bytes());
    packet.extend_from_slice(data);
    if packet.len() > 65507 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Datagram too large",
        ));
    }
    Ok(packet)
}
fn decode(packet: &[u8]) -> io::Result<(SocketAddr, &[u8])> {
    if packet.len() < 4 || packet[..3] != [0, 0, 0] {
        return Err(invalid());
    }
    let (ip, offset) = match packet[3] {
        1 if packet.len() >= 10 => (
            IpAddr::V4(Ipv4Addr::new(packet[4], packet[5], packet[6], packet[7])),
            8,
        ),
        4 if packet.len() >= 22 => {
            let mut bytes = [0; 16];
            bytes.copy_from_slice(&packet[4..20]);
            (IpAddr::V6(Ipv6Addr::from(bytes)), 20)
        }
        _ => return Err(invalid()),
    };
    let address = SocketAddr::new(ip, u16::from_be_bytes([packet[offset], packet[offset + 1]]));
    if !crate::omnilink_network::tailnet_address(address) || address.port() < 1024 {
        return Err(invalid());
    }
    Ok((address, &packet[offset + 2..]))
}
impl Association {
    async fn open(server: &crate::config::Socks5Server) -> io::Result<Self> {
        let endpoint = server.proxy.parse::<SocketAddr>().map_err(|_| invalid())?;
        if !endpoint.ip().is_loopback()
            || endpoint.port() == 0
            || server.username.len() > 255
            || server.password.len() > 255
        {
            return Err(invalid());
        }
        let socket = NativeUdp::bind("127.0.0.1:0").await?;
        let mut control = TcpStream::connect(endpoint).await?;
        control.write_all(&[5, 1, 2]).await?;
        let mut greeting = [0; 2];
        control.read_exact(&mut greeting).await?;
        if greeting != [5, 2] {
            return Err(invalid());
        }
        let mut auth = vec![1, server.username.len() as u8];
        auth.extend_from_slice(server.username.as_bytes());
        auth.push(server.password.len() as u8);
        auth.extend_from_slice(server.password.as_bytes());
        control.write_all(&auth).await?;
        control.read_exact(&mut greeting).await?;
        if greeting != [1, 0] {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "Local datagram adapter authentication failed",
            ));
        }
        // The core pins this real client port, preventing another local process
        // from injecting packets into a valid authenticated association.
        let mut request = vec![5, 3, 0, 1, 127, 0, 0, 1];
        request.extend_from_slice(&socket.local_addr()?.port().to_be_bytes());
        control.write_all(&request).await?;
        let mut reply = [0; 10];
        control.read_exact(&mut reply).await?;
        if reply[..4] != [5, 0, 0, 1] || reply[4..8] != [127, 0, 0, 1] {
            return Err(invalid());
        }
        let port = u16::from_be_bytes([reply[8], reply[9]]);
        if port == 0 {
            return Err(invalid());
        }
        socket.connect((Ipv4Addr::LOCALHOST, port)).await?;
        Ok(Self {
            socket,
            _control: control,
        })
    }
}

pub struct UdpSocket {
    native: NativeUdp,
    association: OnceCell<Association>,
    peer: RwLock<Option<SocketAddr>>,
    changed: watch::Sender<bool>,
}
// STUN and ordinary socket options keep their original native behavior.
impl Deref for UdpSocket {
    type Target = NativeUdp;
    fn deref(&self) -> &NativeUdp {
        &self.native
    }
}
impl UdpSocket {
    pub async fn bind<A: ToSocketAddrs>(address: A) -> io::Result<Self> {
        let native = NativeUdp::bind(address).await?;
        let (changed, _) = watch::channel(false);
        Ok(Self {
            native,
            association: OnceCell::new(),
            peer: RwLock::new(None),
            changed,
        })
    }
    async fn route(&self, address: SocketAddr) -> io::Result<Option<&Association>> {
        if !crate::omnilink_network::tailnet_address(address) {
            return Ok(None);
        }
        if let Some(association) = self.association.get() {
            return Ok(Some(association));
        }
        let binding = match crate::omnilink_network::binding_for(address) {
            Some(binding) => binding,
            None => return Ok(None),
        };
        if !binding.datagrams {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "This network core supports TCP only",
            ));
        }
        let association = self
            .association
            .get_or_try_init(|| async {
                tokio::time::timeout(
                    std::time::Duration::from_secs(8),
                    Association::open(&binding.server),
                )
                .await
                .map_err(|_| {
                    io::Error::new(io::ErrorKind::TimedOut, "Local datagram adapter timed out")
                })?
            })
            .await?;
        self.changed.send_replace(true);
        Ok(Some(association))
    }
    pub async fn connect<A: ToSocketAddrs>(&self, address: A) -> io::Result<()> {
        let address = lookup_host(address).await?.next().ok_or_else(invalid)?;
        if self.route(address).await?.is_none() {
            self.native.connect(address).await?;
        }
        *self.peer.write().map_err(|_| invalid())? = Some(address);
        Ok(())
    }
    pub fn peer_addr(&self) -> io::Result<SocketAddr> {
        self.peer
            .read()
            .map_err(|_| invalid())?
            .as_ref()
            .copied()
            .map(Ok)
            .unwrap_or_else(|| self.native.peer_addr())
    }
    pub fn local_addr(&self) -> io::Result<SocketAddr> {
        self.native.local_addr()
    }
    pub async fn send_to<A: ToSocketAddrs>(&self, data: &[u8], address: A) -> io::Result<usize> {
        let address = lookup_host(address).await?.next().ok_or_else(invalid)?;
        if let Some(association) = self.route(address).await? {
            association.socket.send(&encode(address, data)?).await?;
            Ok(data.len())
        } else {
            self.native.send_to(data, address).await
        }
    }
    pub async fn send(&self, data: &[u8]) -> io::Result<usize> {
        self.send_to(data, self.peer_addr()?).await
    }
    pub async fn recv_from(&self, buffer: &mut [u8]) -> io::Result<(usize, SocketAddr)> {
        let mut changed = self.changed.subscribe();
        loop {
            if let Some(association) = self.association.get() {
                let mut packet = vec![0; 65507];
                tokio::select! {
                    received=self.native.recv_from(buffer)=>return received,
                    received=association.socket.recv(&mut packet)=>{
                        let length=received?;
                        if let Ok((address,data))=decode(&packet[..length]){let copied=data.len().min(buffer.len());buffer[..copied].copy_from_slice(&data[..copied]);return Ok((copied,address));}
                    }
                }
            } else {
                tokio::select! {
                    received=self.native.recv_from(buffer)=>return received,
                    _=changed.changed()=>{}
                }
            }
        }
    }
    pub async fn recv(&self, buffer: &mut [u8]) -> io::Result<usize> {
        loop {
            let (length, address) = self.recv_from(buffer).await?;
            if self.peer_addr().map_or(true, |peer| peer == address) {
                return Ok(length);
            }
        }
    }
    pub fn try_recv_from(&self, buffer: &mut [u8]) -> io::Result<(usize, SocketAddr)> {
        if let Some(association) = self.association.get() {
            let mut packet = vec![0; 65507];
            for _ in 0..16 {
                match association.socket.try_recv(&mut packet) {
                    Ok(length) => {
                        if let Ok((address, data)) = decode(&packet[..length]) {
                            let copied = data.len().min(buffer.len());
                            buffer[..copied].copy_from_slice(&data[..copied]);
                            return Ok((copied, address));
                        }
                    }
                    Err(err) if err.kind() == io::ErrorKind::WouldBlock => break,
                    Err(err) => return Err(err),
                }
            }
        }
        self.native.try_recv_from(buffer)
    }
    pub fn try_recv(&self, buffer: &mut [u8]) -> io::Result<usize> {
        for _ in 0..16 {
            let (length, address) = self.try_recv_from(buffer)?;
            if self.peer_addr().map_or(true, |peer| peer == address) {
                return Ok(length);
            }
        }
        Err(io::Error::from(io::ErrorKind::WouldBlock))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn public_or_local_udp_keeps_native_behavior() {
        let sender = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let receiver = NativeUdp::bind("127.0.0.1:0").await.unwrap();
        sender
            .connect(receiver.local_addr().unwrap())
            .await
            .unwrap();
        sender.send(b"native").await.unwrap();
        let mut buffer = [0; 32];
        let (length, from) = receiver.recv_from(&mut buffer).await.unwrap();
        assert_eq!(&buffer[..length], b"native");
        assert_eq!(from, sender.local_addr().unwrap());
        receiver.send_to(b"reply", from).await.unwrap();
        assert_eq!(sender.recv(&mut buffer).await.unwrap(), 5);
        assert_eq!(&buffer[..5], b"reply");
        assert_eq!(
            sender.try_recv_from(&mut buffer).unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        assert_eq!(
            sender.try_recv(&mut buffer).unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        assert!(sender.association.get().is_none());
    }
    #[tokio::test]
    async fn authenticated_association_preserves_targets_source_port_and_control_lifetime() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let proxy = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (mut control, _) = listener.accept().await.unwrap();
            let mut greeting = [0; 3];
            control.read_exact(&mut greeting).await.unwrap();
            assert_eq!(greeting, [5, 1, 2]);
            control.write_all(&[5, 2]).await.unwrap();
            let version = control.read_u8().await.unwrap();
            assert_eq!(version, 1);
            let length = control.read_u8().await.unwrap();
            let mut user = vec![0; length as usize];
            control.read_exact(&mut user).await.unwrap();
            assert_eq!(&user, b"omnilink");
            let length = control.read_u8().await.unwrap();
            let mut password = vec![0; length as usize];
            control.read_exact(&mut password).await.unwrap();
            assert_eq!(&password, b"fixture-password");
            control.write_all(&[1, 0]).await.unwrap();
            let mut request = [0; 10];
            control.read_exact(&mut request).await.unwrap();
            assert_eq!(request[..8], [5, 3, 0, 1, 127, 0, 0, 1]);
            let client_port = u16::from_be_bytes([request[8], request[9]]);
            assert_ne!(client_port, 0);
            let relay = NativeUdp::bind("127.0.0.1:0").await.unwrap();
            let mut response = vec![5, 0, 0, 1, 127, 0, 0, 1];
            response.extend_from_slice(&relay.local_addr().unwrap().port().to_be_bytes());
            control.write_all(&response).await.unwrap();
            for target in ["100.64.1.2:21116", "[fd7a:115c:a1e0::2]:43210"] {
                let mut packet = vec![0; 4096];
                let (length, source) = relay.recv_from(&mut packet).await.unwrap();
                assert_eq!(source.port(), client_port);
                let (address, data) = decode(&packet[..length]).unwrap();
                assert_eq!(address.to_string(), target);
                assert_eq!(data, b"punch");
                relay.send_to(&packet[..length], source).await.unwrap();
            }
            let mut byte = [0];
            assert_eq!(control.read(&mut byte).await.unwrap(), 0);
        });
        let config = crate::config::Socks5Server {
            proxy: proxy.to_string(),
            username: "omnilink".into(),
            password: "fixture-password".into(),
        };
        let socket = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        socket
            .association
            .set(Association::open(&config).await.unwrap())
            .ok()
            .unwrap();
        for target in ["100.64.1.2:21116", "[fd7a:115c:a1e0::2]:43210"] {
            let target: SocketAddr = target.parse().unwrap();
            socket.send_to(b"punch", target).await.unwrap();
            let mut data = [0; 32];
            let (length, from) = socket.recv_from(&mut data).await.unwrap();
            assert_eq!(from, target);
            assert_eq!(&data[..length], b"punch");
        }
        drop(socket);
        tokio::time::timeout(std::time::Duration::from_secs(2), server)
            .await
            .unwrap()
            .unwrap();
    }
    #[test]
    fn datagrams_reject_fragments_dns_and_non_overlay_addresses() {
        for target in [
            "127.0.0.1:8080",
            "192.168.1.1:21116",
            "169.254.169.254:8080",
            "1.1.1.1:21116",
            "100.64.0.1:53",
        ] {
            assert!(encode(target.parse().unwrap(), b"x").is_err());
        }
        let mut packet = encode("100.64.0.1:21116".parse().unwrap(), b"x").unwrap();
        packet[2] = 1;
        assert!(decode(&packet).is_err());
        assert!(decode(&[0, 0, 0, 3, 1, b'x', 0, 80]).is_err());
    }
}
