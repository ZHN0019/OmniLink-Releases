"""Patch only the pinned registration server; do not launch it or touch host data."""
import argparse,hashlib,json,pathlib,subprocess

SOURCE_COMMIT='73523b31cfd25d77dee862e6fc9f5e1fb5e485ef'
PINNED_BLOBS={'Cargo.toml':'e5162eeeeaa165f9b6db18e2ad4a96f7d8b12031','src/lib.rs':'8da29a2d662fdc63d35896891c8f1b6d4d786a35','src/rendezvous_server.rs':'dff45eb70c0b4d66dccf0fa7df6f86982d0db558'}

def patch(source):
    source=source.resolve()
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=source,text=True).strip()==SOURCE_COMMIT,'Unexpected gateway source revision'
    originals={}
    for name,digest in PINNED_BLOBS.items():
        path=source/name;data=path.read_bytes().replace(b'\r\n',b'\n')
        assert hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()==digest,'Unexpected gateway source content: '+name
        originals[name]=data.decode()
    cargo=originals['Cargo.toml'].replace('[dependencies]\n','[dependencies]\nhmac = "0.12"\nsha2 = "0.10"\ntokio = { version = "1", features = ["net", "io-util", "time", "macros"] }\n',1)
    lib=originals['src/lib.rs']+'\nmod omnilink_gateway_udp;\nmod omnilink_registration_udp;\nmod omnilink_registration_wire;\nmod omnilink_registration_proxy;\n'
    server=originals['src/rendezvous_server.rs']
    server=server.replace('socket: &mut FramedSocket','socket: &mut RegistrationGatewaySocket').replace("socket: Option<&'a mut FramedSocket>","socket: Option<&'a mut RegistrationGatewaySocket>")
    server='use crate::omnilink_gateway_udp::RegistrationGatewaySocket;\n'+server
    old='''async fn create_udp_listener(port: i32, rmem: usize) -> ResultType<FramedSocket> {
    let addr = SocketAddr::new(IpAddr::V6(Ipv6Addr::UNSPECIFIED), port as _);
    if let Ok(s) = FramedSocket::new_reuse(&addr, true, rmem).await {
        log::debug!("listen on udp {:?}", s.local_addr());
        return Ok(s);
    }
    let addr = SocketAddr::new(IpAddr::V4(Ipv4Addr::UNSPECIFIED), port as _);
    let s = FramedSocket::new_reuse(&addr, true, rmem).await?;
    log::debug!("listen on udp {:?}", s.local_addr());
    Ok(s)
}'''
    new=old.replace('ResultType<FramedSocket>','ResultType<RegistrationGatewaySocket>').replace('return Ok(s);','return RegistrationGatewaySocket::new(s,port).await;').replace('    Ok(s)\n}','    RegistrationGatewaySocket::new(s,port).await\n}')
    assert server.count(old)==1,'Gateway UDP factory changed'
    server=server.replace(old,new)
    assert server.count('socket: &mut RegistrationGatewaySocket')==4
    assert server.count("socket: Option<&'a mut RegistrationGatewaySocket>")==2
    assert server.count('RegistrationGatewaySocket::new(s,port).await')==2
    def replace(old,new):
        nonlocal server
        assert server.count(old)==1,'Pinned UDP integration context changed'
        server=server.replace(old,new)
    replace('''        let mut sink;
        if ws {''','''        let mut stream = stream;
        if !ws {
            addr = crate::omnilink_registration_proxy::peer_address(&mut stream, addr).await?;
        }
        let mut sink;
        if ws {''')
    replace('''                Some(rendezvous_message::Union::PunchHoleRequest(ph)) => {
                    // UDP PunchHoleRequest is intentionally unsupported.''','''                Some(rendezvous_message::Union::TestNatRequest(_)) => {
                    let mut message = RendezvousMessage::new();
                    message.set_test_nat_response(TestNatResponse { port: addr.port() as _, ..Default::default() });
                    socket.send(&message, addr).await?;
                }
                Some(rendezvous_message::Union::PunchHoleRequest(ph)) => {
                    // UDP PunchHoleRequest is intentionally unsupported.''')
    replace('''            let same_intranet: bool = !ws
''','''            // A validated virtual source and target are already routable. Do
            // not replace them with physical LAN addresses or loopback NAT.
            let overlay_udp = crate::omnilink_registration_udp::tailnet_ip(addr.ip())
                && crate::omnilink_registration_udp::tailnet_ip(peer_addr.ip())
                && (1024..=65535).contains(&ph.udp_port) && !ph.force_relay;
            let same_intranet: bool = !overlay_udp && !ws
''')
    replace('''                    nat_type: ph.nat_type,
                    relay_server,
''','''                    nat_type: if overlay_udp { NatType::ASYMMETRIC.into() } else { ph.nat_type },
                    udp_port: if overlay_udp { ph.udp_port } else { 0 },
                    force_relay: ph.force_relay,
                    relay_server,
''')
    replace('''        msg_out.set_punch_hole_response(p);
        if let Some(socket) = socket {
            socket.send(&msg_out, addr_a).await?;
        } else {
            self.send_to_tcp(msg_out, addr_a).await;
        }
        Ok(())
    }

    #[inline]
    async fn handle_local_addr''','''        let tcp_reply = socket.is_some()
            && crate::omnilink_registration_udp::tailnet_ip(addr.ip())
            && crate::omnilink_registration_udp::tailnet_ip(addr_a.ip())
            && self.tcp_punch.lock().await.contains_key(&try_into_v4(addr_a));
        p.is_udp = tcp_reply;
        msg_out.set_punch_hole_response(p);
        if tcp_reply {
            self.send_to_tcp(msg_out, addr_a).await;
        } else if let Some(socket) = socket {
            socket.send(&msg_out, addr_a).await?;
        } else {
            self.send_to_tcp(msg_out, addr_a).await;
        }
        Ok(())
    }

    #[inline]
    async fn handle_local_addr''')
    # Wire numbers come from the exact hbb_common revision pinned by the engine.
    # Add only fields required by UDP/KCP; unknown legacy fields stay compatible.
    common=source/'libs/hbb_common'
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=common,text=True).strip()=='83419b6549636ee39dacef7776c473f5802e08d6'
    subprocess.run(['git','diff','--exit-code','--','protos/rendezvous.proto'],cwd=common,check=True,stdout=subprocess.DEVNULL)
    proto_path=common/'protos/rendezvous.proto'
    proto=proto_path.read_text(encoding='utf-8')
    additions={'PunchHoleRequest':'  int32 udp_port = 7;\n  bool force_relay = 8;','PunchHole':'  int32 udp_port = 4;\n  bool force_relay = 5;','PunchHoleResponse':'  bool is_udp = 9;'}
    for message,fields in additions.items():
        import re
        pattern=r'(message '+message+r'\s*\{)'
        proto,count=re.subn(pattern,lambda m:m[1]+'\n'+fields,proto,count=1)
        assert count==1,'Missing pinned protobuf message'
    for name,text in [('Cargo.toml',cargo),('src/lib.rs',lib),('src/rendezvous_server.rs',server)]:
        (source/name).write_text(text,encoding='utf-8')
    adapter=pathlib.Path(__file__).with_name('rustdesk_gateway_udp.rs').read_bytes()
    (source/'src/omnilink_gateway_udp.rs').write_bytes(adapter)
    scripts=pathlib.Path(__file__).parent
    (source/'src/omnilink_registration_udp.rs').write_bytes((scripts/'rustdesk_registration_transport.rs').read_bytes())
    (source/'src/omnilink_registration_wire.rs').write_bytes((scripts/'generated/rustdesk_registration_wire.rs').read_bytes())
    (source/'src/omnilink_registration_proxy.rs').write_bytes((scripts/'rustdesk_registration_proxy.rs').read_bytes())
    proto_path.write_text(proto,encoding='utf-8')
    lock=scripts.parent/'deploy/rendezvous-server/Cargo.lock'
    if lock.is_file():
        (source/'Cargo.lock').write_bytes(lock.read_bytes())
    return {'upstream_commit':SOURCE_COMMIT,'adapter_sha256':hashlib.sha256(adapter).hexdigest(),'native_udp_retained':True,'host_runtime_changed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--source',type=pathlib.Path,required=True);a=p.parse_args()
    print(json.dumps(patch(a.source)),flush=True)
