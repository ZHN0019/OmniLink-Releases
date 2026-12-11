//! Added to the pinned OSS registration server. Native UDP remains available
//! for its self-test and ordinary clients; overlay peers keep their real virtual
//! addresses through the authenticated core instead of being NATed to loopback.
use hbb_common::{
    bytes::BytesMut, protobuf::Message,
    rendezvous_proto::RendezvousMessage, udp::FramedSocket, ResultType,
};
use crate::omnilink_registration_udp::{
    registration_listener_port, tailnet_ip, RegistrationSocket, GATEWAY_ENABLE_ENV,
};
use std::net::SocketAddr;

pub struct RegistrationGatewaySocket {
    native: FramedSocket,
    overlay: Option<RegistrationSocket>,
}
impl RegistrationGatewaySocket {
    pub async fn new(native: FramedSocket, port: i32) -> ResultType<Self> {
        let required = std::env::var(GATEWAY_ENABLE_ENV).as_deref() == Ok("1")
            && u16::try_from(port).is_ok_and(registration_listener_port);
        let overlay = if required {
            let path = std::env::var_os("OMNILINK_NETWORK_BINDING").map(std::path::PathBuf::from)
                .ok_or_else(|| hbb_common::anyhow::anyhow!("Native registration binding is missing"))?;
            Some(RegistrationSocket::listen_from(&path).await?)
        } else { None };
        Ok(Self { native, overlay })
    }
    pub async fn next(&mut self) -> Option<ResultType<(BytesMut, SocketAddr)>> {
        if let Some(overlay) = &self.overlay {
            let mut packet = vec![0;65507];
            tokio_select(overlay, &mut self.native, &mut packet).await
        } else {
            self.native.next().await.map(|result| result.map(|(bytes, peer)| (BytesMut::from(bytes.as_ref()), peer.into())).map_err(Into::into))
        }
    }
    pub async fn send(&mut self, message: &RendezvousMessage, peer: SocketAddr) -> ResultType<()> {
        if let Some(overlay) = &self.overlay {
            if tailnet_ip(peer.ip()) {
                overlay.send_to(&message.write_to_bytes()?,peer).await?;
                return Ok(());
            }
        }
        self.native.send(message,peer).await
    }
}
async fn tokio_select(overlay: &RegistrationSocket, native: &mut FramedSocket, packet: &mut [u8]) -> Option<ResultType<(BytesMut,SocketAddr)>> {
    hbb_common::tokio::select! {
        value=native.next()=>value.map(|result|result.map(|(bytes,peer)|(BytesMut::from(bytes.as_ref()),peer.into())).map_err(Into::into)),
        value=overlay.recv_from(packet)=>Some(value.map(|(length,peer)|(BytesMut::from(&packet[..length]),peer)).map_err(Into::into)),
    }
}
