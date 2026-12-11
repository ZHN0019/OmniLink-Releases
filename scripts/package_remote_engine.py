"""Combine an ABI-checked patched RustDesk core with its pinned official runtime.

No installer is executed. The Windows portable payload uses the upstream documented
data.bin format; Linux runtime files are extracted with dpkg-deb. Both inputs are
checked against pinned SHA-256 values before extraction.
"""
import argparse, hashlib, json, os, shutil, subprocess, time, urllib.request, zipfile
from pathlib import Path, PurePosixPath

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--source',type=Path,required=True)
parser.add_argument('--platform',choices=['windows-x86_64','linux-x86_64','linux-aarch64'],required=True)
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--runtime-only',action='store_true',help='Verify extraction without loading or modifying the runtime')
args=parser.parse_args()
source=args.source.resolve();out=args.output.resolve();out.mkdir(parents=True,exist_ok=True)
work=out/'work';work.mkdir(exist_ok=True);runtime=work/'runtime';runtime.mkdir(exist_ok=True)
windows=args.platform.startswith('windows')
names={
 'windows-x86_64':('rustdesk-1.5.3-x86_64.exe','523ba0efbf62a21739961b62c7daaffb44d3da86139c546b364fd4e1333ed249'),
 'linux-x86_64':('rustdesk-1.5.3-x86_64.deb','81096d2f65fd43352540c351bca15bb0712a2a6f9efa4c95e9fff25cb97b3b81'),
 'linux-aarch64':('rustdesk-1.5.3-aarch64.deb','fa85e8d3ccd45e2e303c2d1359af5dc51aa93d880e39ba47c9b04bfabd82ae19'),
}
name,expected=names[args.platform]
installer=work/name
if not installer.is_file() or hashlib.sha256(installer.read_bytes()).hexdigest()!=expected:
    for attempt in range(4):
        try:
            request=urllib.request.Request('https://github.com/rustdesk/rustdesk/releases/download/1.5.3/'+name,headers={'User-Agent':'OmniLink-build'})
            with urllib.request.urlopen(request,timeout=180) as response:data=response.read(100*1024*1024)
            assert hashlib.sha256(data).hexdigest()==expected,'Pinned upstream package checksum mismatch'
            installer.write_bytes(data);break
        except Exception:
            if attempt==3:raise
            time.sleep(attempt+1)

def parse_payload(data,offset=0):
    import brotli
    assert data[offset:offset+8]==b'rustdesk'
    offset+=8;files={};total=0
    while data[offset:offset+8]!=b'rustdesk':
        length=int.from_bytes(data[offset:offset+4],'big');offset+=4
        assert 0<length<1024
        path=data[offset:offset+length].decode('utf-8').replace('\\','/');offset+=length
        parts=PurePosixPath(path).parts
        assert parts and not PurePosixPath(path).is_absolute() and all(p not in ('..','/') and ':' not in p for p in parts)
        length=int.from_bytes(data[offset:offset+4],'big');offset+=4
        assert 0<length<100*1024*1024
        compressed=data[offset:offset+length];offset+=length
        digest=data[offset:offset+32].decode('ascii');offset+=32
        value=brotli.decompress(compressed)
        assert hashlib.md5(value).hexdigest()==digest,'Upstream portable payload checksum mismatch'
        total+=len(value);assert total<512*1024*1024
        files[str(PurePosixPath(path))]=value
        assert len(files)<10000
    return files

if windows:
    import pefile
    data=installer.read_bytes();position=0;files=None
    while (position:=data.find(b'rustdesk',position))!=-1:
        try:
            candidate=parse_payload(data,position)
            if any(Path(n).name=='librustdesk.dll' for n in candidate):files=candidate;break
        except (AssertionError,ValueError,UnicodeError,OverflowError):pass
        except Exception:pass  # Most occurrences are strings, not the embedded payload.
        position+=8
    assert files and len(files)>5,'Official portable payload not found'
    pe=pefile.PE(str(installer))
    if hasattr(pe,'DIRECTORY_ENTRY_RESOURCE'):
        for kind in pe.DIRECTORY_ENTRY_RESOURCE.entries:
            if not hasattr(kind,'directory'):continue
            for entry in kind.directory.entries:
                if str(entry.name)!='RDPKG':continue
                for language in entry.directory.entries:
                    descriptor=language.data.struct
                    files.update(parse_payload(pe.get_data(descriptor.OffsetToData,descriptor.Size)))
    for name,data in files.items():
        path=runtime/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
    original=runtime/'librustdesk.dll';built=source/'target/release/librustdesk.dll'
    def exports(path):
        return {s.name.decode() for s in pefile.PE(str(path)).DIRECTORY_ENTRY_EXPORT.symbols if s.name}
else:
    extracted=work/'deb';extracted.mkdir(exist_ok=True)
    subprocess.run(['dpkg-deb','-x',str(installer),str(extracted)],check=True)
    shutil.copytree(extracted/'usr/share/rustdesk',runtime,dirs_exist_ok=True,symlinks=False)
    original=runtime/'lib/librustdesk.so';built=source/'target/release/liblibrustdesk.so'
    def exports(path):
        return {line.split()[-1] for line in subprocess.check_output(['nm','-D','--defined-only',str(path)],text=True).splitlines() if line.split()}

if args.runtime_only:
    assert (runtime/('rustdesk.exe' if windows else 'rustdesk')).is_file()
    print('Pinned upstream runtime extracted without execution:',len(list(runtime.rglob('*'))),'entries.')
    raise SystemExit(0)

old=exports(original);new=exports(built)
required={n for n in old if n.startswith(('wire_','rustdesk_','free_','store_','get_','set_'))}
assert required and required<=new, 'Patched core does not preserve the official runner ABI: '+str(sorted(required-new))
shutil.copy2(built,original)
executable=runtime/('rustdesk.exe' if windows else 'rustdesk')
assert executable.is_file() and (runtime/'data').is_dir()
if not windows:executable.chmod(0o755)
env=os.environ.copy()
if not windows:env['LD_LIBRARY_PATH']=str(runtime/'lib')
result=subprocess.run([str(executable),'--version'],capture_output=True,timeout=15,env=env)
assert result.returncode==0 and b'1.5.3' in result.stdout,'Patched runtime version smoke test failed'
result=subprocess.run([str(executable),'--tray'],capture_output=True,timeout=5,env=env)
assert result.returncode==0,'Patched tray entry must exit without a resident process'
metadata={'engine_version':'1.5.3-omnilink.6','platform':args.platform,'source_commit':'95cca3f661f635b3cc85c04935fe8d96d8f432ef','upstream_sha256':expected,'abi_exports_checked':len(required),'tray':'disabled','embedded_direct_access':'loopback-only','files':{str(p.relative_to(runtime)).replace('\\','/'):hashlib.sha256(p.read_bytes()).hexdigest() for p in runtime.rglob('*') if p.is_file()}}
(runtime/'omnilink-engine.json').write_text(json.dumps(metadata,indent=2),encoding='utf-8')
license_file=next(p for p in source.iterdir() if p.name in ('LICENSE','LICENCE'))
shutil.copy2(license_file,runtime/'LICENSE.RustDesk')
patch=subprocess.check_output(['git','diff','--','src/tray.rs','src/common.rs','src/platform/windows.rs','src/server/connection.rs','src/client.rs','src/rendezvous_mediator.rs','src/kcp_stream.rs','Cargo.toml'],cwd=source)
(runtime/'OMNILINK-SOURCE.patch').write_bytes(patch)
common=source/'libs/hbb_common'
common_patch=subprocess.check_output(['git','diff','--','src/config.rs','src/lib.rs','src/socket_client.rs','src/udp.rs'],cwd=common)
assert b'omnilink_network' in common_patch, 'Missing userspace transport source patch'
(runtime/'OMNILINK-HBB-COMMON.patch').write_bytes(common_patch)
shutil.copy2(common/'src/omnilink_network.rs',runtime/'OMNILINK-NETWORK-ADAPTER.rs')
shutil.copy2(common/'src/omnilink_udp.rs',runtime/'OMNILINK-DATAGRAM-ADAPTER.rs')
(runtime/'SOURCE.txt').write_text('RustDesk OSS 1.5.3; AGPL-3.0. Source: https://github.com/rustdesk/rustdesk/tree/'+metadata['source_commit']+'\nApply OMNILINK-SOURCE.patch. Build instructions and pinned dependencies are in OmniLink scripts and remote-engine-build.yml.\n',encoding='utf-8')
with (runtime/'SOURCE.txt').open('a',encoding='utf-8') as description:
    description.write('In libs/hbb_common apply OMNILINK-HBB-COMMON.patch, copy OMNILINK-NETWORK-ADAPTER.rs to src/omnilink_network.rs and OMNILINK-DATAGRAM-ADAPTER.rs to src/omnilink_udp.rs. The adapters read an expiring private local descriptor, scope routes to explicit overlay targets and never persist proxy settings.\n')
archive=out/f'omnilink-remote-engine-{args.platform}.zip'
with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED,compresslevel=6) as output:
    for path in sorted(runtime.rglob('*')):
        if path.is_file():output.write(path,path.relative_to(runtime))
print('Packaged',archive.name,'ABI exports checked:',len(required),'version and no-tray smoke tests passed.')
