"""Apply the small OmniLink host integration patch to exactly the pinned OSS source."""
import argparse
import subprocess
from pathlib import Path

SOURCE = '95cca3f661f635b3cc85c04935fe8d96d8f432ef'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--source',type=Path,required=True)
args = parser.parse_args()
assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=args.source,text=True).strip()==SOURCE

def replace(path, old, new):
    file=args.source/path
    text=file.read_text(encoding='utf-8')
    assert text.count(old)==1, f'Pinned source context differs: {path}'
    file.write_text(text.replace(old,new),encoding='utf-8')

# This override is read only, process scoped and expires if the userspace core
# stops. Existing proxy files and the rollback engine remain unchanged.
adapter = Path(__file__).with_name('rustdesk_network_adapter.rs')
(args.source/'libs/hbb_common/src/omnilink_network.rs').write_text(adapter.read_text(encoding='utf-8'),encoding='utf-8')
datagrams = Path(__file__).with_name('rustdesk_datagram_adapter.rs')
(args.source/'libs/hbb_common/src/omnilink_udp.rs').write_text(datagrams.read_text(encoding='utf-8'),encoding='utf-8')
with (args.source/'libs/hbb_common/src/lib.rs').open('a',encoding='utf-8') as file:
    file.write('\nmod omnilink_network;\npub mod omnilink_udp;\n')
replace('libs/hbb_common/src/config.rs', '    pub fn get_network_type() -> NetworkType {', '''    pub fn get_network_type() -> NetworkType {
        // Older local cores retain their authenticated TCP fallback.
        if crate::omnilink_network::tcp_only() { return NetworkType::ProxySocks; }''')
replace('libs/hbb_common/src/config.rs','''    pub fn get_nat_type() -> i32 {
''','''    pub fn get_nat_type() -> i32 {
        // An admitted userspace overlay has no physical NAT mapping. The
        // loopback SOCKS connection's source ports cannot classify this path.
        if crate::omnilink_network::udp_enabled() {
            return crate::rendezvous_proto::NatType::ASYMMETRIC as i32;
        }
''')
replace('libs/hbb_common/src/socket_client.rs',
        'use tokio::net::{ToSocketAddrs, UdpSocket};',
        'use tokio::net::ToSocketAddrs;\nuse crate::omnilink_udp::UdpSocket;')
replace('libs/hbb_common/src/socket_client.rs', '''    if let Some(conf) = Config::get_socks() {
        return Ok(Stream::Tcp(''', '''    if let Some(conf) = crate::omnilink_network::socks_for(&target.to_string()).or_else(Config::get_socks) {
        return Ok(Stream::Tcp(''')
replace('libs/hbb_common/src/socket_client.rs', '''async fn test_target(target: &str) -> ResultType<SocketAddr> {
''', '''async fn test_target(target: &str) -> ResultType<SocketAddr> {
    if let Ok(address) = target.parse::<SocketAddr>() {
        if crate::omnilink_network::binding_for(address).is_some() { return Ok(address); }
    }
''')
replace('libs/hbb_common/src/socket_client.rs', ''') -> ResultType<(FramedSocket, TargetAddr<'static>)> {
''', ''') -> ResultType<(FramedSocket, TargetAddr<'static>)> {
    if let Ok(address) = target.parse::<SocketAddr>() {
        if crate::omnilink_network::binding_for(address).is_some_and(|binding| binding.datagrams) {
            return Ok((FramedSocket::new_omnilink(address).await?, address.into_target_addr()?.to_owned()));
        }
    }
''')
replace('libs/hbb_common/src/socket_client.rs', ''') -> ResultType<Option<(FramedSocket, TargetAddr<'static>)>> {
''', ''') -> ResultType<Option<(FramedSocket, TargetAddr<'static>)>> {
    if let Ok(address) = target.parse::<SocketAddr>() {
        if crate::omnilink_network::binding_for(address).is_some_and(|binding| binding.datagrams) {
            return Ok(Some((FramedSocket::new_omnilink(address).await?, address.into_target_addr()?.to_owned())));
        }
    }
''')
replace('libs/hbb_common/src/udp.rs', '''pub enum FramedSocket {
''', '''pub enum FramedSocket {
    Omni(crate::omnilink_udp::UdpSocket),
''')
replace('libs/hbb_common/src/udp.rs', '''impl FramedSocket {
''', '''impl FramedSocket {
    pub async fn new_omnilink(address: SocketAddr) -> ResultType<Self> {
        let socket = crate::omnilink_udp::UdpSocket::bind(crate::config::Config::get_any_listen_addr(address.is_ipv4())).await?;
        socket.connect(address).await?;
        Ok(Self::Omni(socket))
    }
''')
replace('libs/hbb_common/src/udp.rs', '''            Self::ProxySocks(f) => f.send((send_data, addr)).await?,''', '''            Self::Omni(f) => match addr { TargetAddr::Ip(address) => { f.send_to(&send_data, address).await?; }, _ => return Err(anyhow!("Overlay datagrams require an explicit IP")), },
            Self::ProxySocks(f) => f.send((send_data, addr)).await?,''')
replace('libs/hbb_common/src/udp.rs', '''            Self::ProxySocks(f) => f.send((Bytes::from(msg), addr)).await?,''', '''            Self::Omni(f) => match addr { TargetAddr::Ip(address) => { f.send_to(msg, address).await?; }, _ => return Err(anyhow!("Overlay datagrams require an explicit IP")), },
            Self::ProxySocks(f) => f.send((Bytes::from(msg), addr)).await?,''')
replace('libs/hbb_common/src/udp.rs', '''            Self::ProxySocks(f) => match f.next().await {''', '''            Self::Omni(f) => {
                let mut bytes = vec![0;65507];
                match f.recv_from(&mut bytes).await {
                    Ok((length,address)) => Some(Ok((BytesMut::from(&bytes[..length]), address.into_target_addr().ok()?.to_owned()))),
                    Err(error) => Some(Err(anyhow!(error))),
                }
            },
            Self::ProxySocks(f) => match f.next().await {''')
for path in ['src/common.rs', 'src/client.rs']:
    replace(path, '        net::UdpSocket,', '')
    with (args.source/path).open('a',encoding='utf-8') as file:
        file.write('\nuse hbb_common::omnilink_udp::UdpSocket;\n')
replace('src/kcp_stream.rs', 'tokio::{self, net::UdpSocket, sync::mpsc, sync::oneshot}',
        'tokio::{self, sync::mpsc, sync::oneshot}')
with (args.source/'src/kcp_stream.rs').open('a',encoding='utf-8') as file:
    file.write('\nuse hbb_common::omnilink_udp::UdpSocket;\n')
replace('src/rendezvous_mediator.rs', 'socket: Arc<tokio::net::UdpSocket>,',
        'socket: Arc<hbb_common::omnilink_udp::UdpSocket>,')

# Upstream disables UDP by default for every custom rendezvous server. Enable
# this default only while our authenticated, short-lived overlay lease exists;
# an explicitly disabled user switch and ordinary destinations keep upstream
# behavior. Do not persist a process transport policy into RustDesk settings.
replace('src/common.rs', '''pub fn get_local_option(key: &str) -> String {
    let v = LocalConfig::get_option(key);''', '''pub fn get_local_option(key: &str) -> String {
    let v = LocalConfig::get_option(key);
    if key == keys::OPTION_ENABLE_UDP_PUNCH && v.is_empty()
        && hbb_common::omnilink_udp::managed_udp_enabled() {
        return "Y".to_owned();
    }''')

replace('src/client.rs', '''        self.peer_relay =
            config::option2bool("force-always-relay", &self.get_option("force-always-relay"))
                || force_relay;''', '''        self.peer_relay = hbb_common::omnilink_udp::force_relay(
            config::option2bool("force-always-relay", &self.get_option("force-always-relay")),
            force_relay,
        );''')

# Direct access is exposed only by the authenticated userspace core. Opening the
# embedded engine must never create an additional listener on the physical LAN.
replace('src/rendezvous_mediator.rs',
        'match hbb_common::tcp::listen_any(port as _).await {',
        'match hbb_common::tokio::net::TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, port as u16)).await {')

# A no-op here stops automatic tray respawns on Linux as well as explicit --tray.
# Keep the upstream implementation available for reviewing the exact delta.
replace('src/tray.rs', 'pub fn start_tray() {', '''pub fn start_tray() {
    // OmniLink owns the only system tray. Keep --service and --server intact.
}

#[allow(dead_code)]
fn upstream_start_tray() {''')

# The embedded core is updated together with OmniLink's verified package, rather
# than independently replacing itself with a stock client and restoring its tray.
replace('src/common.rs', 'pub fn check_software_update() {', '''pub fn check_software_update() {
    if cfg!(feature = "flutter") { return; } // OmniLink manages this embedded build.''')

# RustDesk uses its install location when starting privileged desktop workers.
# The embedded engine lives in an administrator-owned directory, never an AppImage
# mount or the writable desktop application's directory. Existing IDs/config remain.
replace('src/platform/windows.rs', '''pub fn get_install_info() -> (String, String, String, String) {
    get_install_info_with_subkey(get_valid_subkey())
}''', '''pub fn get_install_info() -> (String, String, String, String) {
    let root = std::env::var_os("ProgramFiles").map(std::path::PathBuf::from)
        .unwrap_or_else(|| "C:/Program Files".into()).join("OmniLink/remote-engine");
    let executable = root.join("rustdesk.exe");
    if std::env::current_exe().ok().and_then(|p| p.canonicalize().ok())
        == executable.canonicalize().ok() && executable.is_file() {
        return (get_valid_subkey(), root.to_string_lossy().into(), String::new(), executable.to_string_lossy().into());
    }
    get_install_info_with_subkey(get_valid_subkey())
}''')

# Record authenticated desktop session lifetime for OmniLink's independent privacy
# watchdog. Markers carry no peer identity and stale/crashed sessions expire.
replace('src/server/connection.rs', '        self.authorized = true;', '''        self.authorized = true;
        if self.file_transfer.is_none() && !self.is_port_forward() && !self.view_camera && !self.terminal {
            omnilink_privacy_marker(self.inner.id, true);
        }''')
replace('src/server/connection.rs', '''impl Drop for Connection {
    fn drop(&mut self) {''', '''impl Drop for Connection {
    fn drop(&mut self) {
        omnilink_privacy_marker(self.inner.id, false);''')
with (args.source/'src/server/connection.rs').open('a',encoding='utf-8') as file:
    file.write(r'''

fn omnilink_privacy_marker(id: i32, active: bool) {
    use std::sync::{Arc, Mutex, atomic::{AtomicBool, Ordering}};
    lazy_static::lazy_static! { static ref MARKERS: Mutex<std::collections::HashMap<i32, Arc<AtomicBool>>> = Mutex::new(std::collections::HashMap::new()); }
    let Ok(mut markers) = MARKERS.lock() else { return; };
    if let Some(flag) = markers.remove(&id) { flag.store(false, Ordering::SeqCst); }
    if !active { return; }
    #[cfg(windows)]
    let protected = std::env::var_os("ProgramFiles").map(std::path::PathBuf::from).unwrap_or_else(|| "C:/Program Files".into()).join("OmniLink/remote-engine/privacy-sessions");
    #[cfg(not(windows))]
    let protected = std::path::PathBuf::from("/usr/lib/omnilink/remote-engine/privacy-sessions");
    // Service workers write in their protected runtime, where the desktop can
    // read non-secret lifetime markers. Unprivileged workers use their own config.
    let probe = protected.join(format!("{}-{}", std::process::id(), id));
    let root = if std::fs::create_dir_all(&protected).is_ok() && std::fs::write(probe, b"1").is_ok() {
        protected
    } else {
        let Some(root) = hbb_common::config::Config::file().parent().map(|p| p.join("omnilink-sessions")) else { return; };
        root
    };
    if std::fs::create_dir_all(&root).is_err() { return; }
    let path = root.join(format!("{}-{}", std::process::id(), id));
    let alive = Arc::new(AtomicBool::new(true));
    markers.insert(id, alive.clone());
    std::thread::spawn(move || {
        while alive.load(Ordering::SeqCst) {
            let _ = std::fs::write(&path, b"1");
            std::thread::sleep(std::time::Duration::from_secs(2));
        }
        let _ = std::fs::remove_file(path);
    });
}
''')

# Limit the native library to the same kind the official Flutter runner loads.
replace('Cargo.toml', 'crate-type = ["cdylib", "staticlib", "rlib"]', 'crate-type = ["cdylib"]')
print('Pinned RustDesk OSS source patched: no tray; protected embedded Windows runtime; existing host/config behavior retained.')
