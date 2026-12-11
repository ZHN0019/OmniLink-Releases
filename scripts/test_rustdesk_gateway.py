"""Exercise a real patched hbbs in a disposable, network-isolated container.

The mock local core carries real TCP/UDP packets and fixture credentials only.
This verifies signalling, not WireGuard traversal, KCP video or user input.
"""
import argparse,hashlib,hmac,ipaddress,json,os,pathlib,queue,socket,struct,subprocess,tempfile,threading,time

CAP='a'*64
def exact(sock,size):
    value=b''
    while len(value)<size:
        part=sock.recv(size-len(value))
        if not part:raise EOFError('socket ended')
        value+=part
    return value
def varint(value):
    out=b''
    while value>127:out+=bytes([(value&127)|128]);value>>=7
    return out+bytes([value])
def field(number,value):
    if isinstance(value,int):return varint(number*8)+varint(value)
    if isinstance(value,str):value=value.encode()
    return varint(number*8+2)+varint(len(value))+value
def fields(data):
    def number():
        nonlocal index
        value=shift=0
        while True:
            byte=data[index];index+=1;value|=(byte&127)<<shift
            if byte<128:return value
            shift+=7
            assert shift<=63
    index=0;out={}
    while index<len(data):
        tag=number();wire=tag&7
        if wire==0:value=number()
        else:
            assert wire==2,'unexpected fixture protobuf wire type'
            size=number();value=data[index:index+size];index+=size
        out[tag>>3]=value
    return out
def frame(value):
    size=len(value)
    for width in range(1,5):
        if size<(1<<(width*8-2)):return ((size<<2)|(width-1)).to_bytes(width,'little')+value
    raise ValueError('oversized frame')
def receive_frame(sock):
    first=exact(sock,1);width=(first[0]&3)+1
    size=int.from_bytes(first+exact(sock,width-1),'little')>>2
    assert size<65536
    return fields(exact(sock,size))
def envelope(peer,payload):
    return b'\0\0\0\1'+socket.inet_aton(peer[0])+struct.pack('!H',peer[1])+payload
def preface(peer):
    raw=b'OMNIPRX1'+ipaddress.IPv6Address('::ffff:'+peer[0]).packed+struct.pack('!HQ',peer[1],int(time.time()))
    return raw+hmac.new(CAP.encode(),raw,hashlib.sha256).digest()

class Broker:
    def __init__(self):
        self.tcp=socket.socket();self.tcp.bind(('127.0.0.1',0));self.tcp.listen(1)
        self.udp=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);self.udp.bind(('127.0.0.1',0));self.udp.settimeout(5)
        self.ready=threading.Event();self.stop=threading.Event();self.errors=[]
        self.thread=threading.Thread(target=self.run,daemon=True);self.thread.start()
    def run(self):
        try:
            self.control,_=self.tcp.accept();self.control.settimeout(10)
            assert exact(self.control,3)==b'\5\1\2';self.control.sendall(b'\5\2')
            assert exact(self.control,75)==b'\1\10omnilink\100'+CAP.encode();self.control.sendall(b'\1\0')
            req=exact(self.control,12);assert req[:8]==b'\5\360\0\1\177\0\0\1' and req[10:]==struct.pack('!H',21116)
            self.client=('127.0.0.1',struct.unpack('!H',req[8:10])[0])
            self.control.sendall(b'\5\0\0\1\177\0\0\1'+struct.pack('!H',self.udp.getsockname()[1]));self.ready.set()
            self.stop.wait(30)
        except Exception as exc:self.errors.append(type(exc).__name__);self.ready.set()
    def send(self,peer,message):self.udp.sendto(envelope(peer,message),self.client)
    def receive(self,peer,kind):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            value,src=self.udp.recvfrom(65507);assert src==self.client and value[:4]==b'\0\0\0\1'
            target=(socket.inet_ntoa(value[4:8]),struct.unpack('!H',value[8:10])[0])
            msg=fields(value[10:])
            if target==peer and kind in msg:return fields(msg[kind])
        raise AssertionError('expected signalling response was not received')
    def close(self):
        self.stop.set();self.thread.join(2)
        if hasattr(self,'control'):self.control.close()
        self.tcp.close();self.udp.close()

def run(binary):
    with tempfile.TemporaryDirectory(prefix='omnilink-hbbs-fixture-') as tmp:
        root=pathlib.Path(tmp);broker=Broker();stop=threading.Event()
        def publish():
            while not stop.is_set():
                docs={'control.json':{'protocol_version':1,'control_address':'127.0.0.1:12345','capability':CAP,'binary_sha256':'b'*64,'ready':True,'addresses':['100.64.1.1']},
                      'native-engine.json':{'address':f'127.0.0.1:{broker.tcp.getsockname()[1]}','username':'omnilink','password':CAP,'datagrams':False,'expires_at_unix':int(time.time())+10}}
                for name,doc in docs.items():
                    target=root/name;temp=root/(name+'.tmp');temp.write_text(json.dumps(doc));temp.chmod(0o600);temp.replace(target)
                stop.wait(1)
        publisher=threading.Thread(target=publish,daemon=True);publisher.start()
        deadline=time.monotonic()+2
        while not (root/'native-engine.json').exists() and time.monotonic()<deadline:time.sleep(.01)
        env=dict(os.environ,RUST_LOG='debug',OMNILINK_NATIVE_UDP_REGISTRATION='1',OMNILINK_NETWORK_BINDING=str(root/'control.json'))
        with (root/'hbbs.log').open('wb') as log:
            server=subprocess.Popen([str(binary),'-p','31116','-k','_'],cwd=root,env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            assert broker.ready.wait(8) and not broker.errors,'local registration was not established'
            deadline=time.monotonic()+8
            while time.monotonic()<deadline:
                try:
                    with socket.create_connection(('127.0.0.1',31116),.2):break
                except OSError:time.sleep(.05)
            public=(root/'id_ed25519.pub').read_text().strip()
            peer_a=('100.64.1.2',40002);peer_b=('100.64.1.3',40003)
            broker.send(peer_a,field(20,b''))
            assert broker.receive(peer_a,21)[1]==peer_a[1],'NAT response lost virtual port'
            identity='fixture-host-0001'
            broker.send(peer_b,field(15,field(1,identity)+field(2,b'fixture-uuid-0001')+field(3,b'k'*32)))
            assert broker.receive(peer_b,16).get(1,0)==0,'host public-key registration failed'
            broker.send(peer_b,field(6,field(1,identity)))
            assert broker.receive(peer_b,7).get(2,0)==0,'host did not become registered'
            with socket.create_connection(('127.0.0.1',31116),3) as controller:
                controller.settimeout(5)
                request=field(8,field(1,identity)+field(2,1)+field(3,public)+field(6,'1.5.3')+field(7,peer_a[1]))
                header=preface((peer_a[0],45001))
                # Fragment the authenticated preface to exercise partial TCP delivery.
                controller.sendall(header[:3]);time.sleep(.03);controller.sendall(header[3:]+frame(request))
                time.sleep(.1)
                controller.settimeout(.1)
                try:
                    peek=controller.recv(1,socket.MSG_PEEK)
                    if not peek:raise AssertionError('authenticated controller connection was closed')
                    early=receive_frame(controller)
                    raise AssertionError('unexpected early TCP response kinds: '+str(list(early)))
                except socket.timeout:pass
                controller.settimeout(5)
                punch=broker.receive(peer_b,9)
                assert punch[4]==peer_a[1] and punch[3]==1,'UDP request did not preserve the controller port'
                assert 1 in punch and len(punch[1])>0
                reply=field(10,field(1,punch[1])+field(2,identity)+field(4,1)+field(5,'1.5.3'))
                broker.send((peer_b[0],50003),reply)
                response=receive_frame(controller)
                answer=fields(response[11])
                assert answer[9]==1 and answer[1],'UDP punch response did not return through the original TCP request'
            with socket.create_connection(('127.0.0.1',31116),3) as bad:
                bad.settimeout(3);header=bytearray(preface((peer_a[0],45002)));header[-1]^=1
                bad.sendall(header+frame(request))
                try:assert bad.recv(1)==b'','forged preface was accepted'
                except ConnectionResetError:pass
            # The upstream self-test uses native sockets and must still survive.
            time.sleep(1);assert server.poll() is None,'native self-test terminated the gateway'
            return {'passed':True,'real_hbbs':True,'authenticated_core_registration':True,'udp_nat_preserves_port':True,'registered_host':True,'tcp_preface_fragmentation':True,'udp_punch_forward_and_reply':True,'forged_source_rejected':True,'native_self_test_retained':True,'wireguard_or_video_tested':False}
        except Exception:
            # All data here belongs to the disposable fixture, never a live node.
            print((root/'hbbs.log').read_text(errors='replace')[-6000:].replace(CAP,'[fixture]'),flush=True)
            raise
        finally:
            server.terminate()
            try:server.wait(5)
            except subprocess.TimeoutExpired:server.kill();server.wait()
            stop.set();publisher.join(2);broker.close()

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--binary',type=pathlib.Path,required=True);args=parser.parse_args()
    print(json.dumps(run(args.binary.resolve())),flush=True)
