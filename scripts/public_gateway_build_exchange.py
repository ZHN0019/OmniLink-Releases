"""Store unsigned, commit-bound third-party gateway binaries in a draft release.

No Actions artifacts, signing credentials, application code, config or user data.
"""
import argparse,hashlib,json,os,pathlib,re,subprocess,zipfile
REPOSITORY='ZHN0019/OmniLink-Releases'
UPSTREAM='73523b31cfd25d77dee862e6fc9f5e1fb5e485ef'
PLATFORMS=('windows-x86_64','linux-x86_64','linux-aarch64')

def gh(*args,body=None):
    return subprocess.check_output(['gh',*args],input=body,text=True,encoding='utf-8')

def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--source',type=pathlib.Path,required=True);parser.add_argument('--platform',choices=PLATFORMS,required=True);a=parser.parse_args()
    commit=os.environ['GITHUB_SHA']
    assert os.environ['GITHUB_REPOSITORY']==REPOSITORY and re.fullmatch('[0-9a-f]{40}',commit)
    assert json.loads(gh('api','repos/'+REPOSITORY))['private'] is False
    source=a.source.resolve();assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=source,text=True).strip()==UPSTREAM
    name='hbbs.exe' if a.platform.startswith('windows') else 'hbbs'
    binary=source/'target/release'/name
    assert binary.is_file() and binary.stat().st_size<32*1024*1024
    smoke=subprocess.run([str(binary),'--version'],capture_output=True,timeout=15)
    assert smoke.returncode==0 and b'1.1.16' in smoke.stdout
    build=pathlib.Path('gateway-packages');build.mkdir(exist_ok=True)
    archive=build/('omnilink-rendezvous-'+a.platform+'.zip')
    changes=subprocess.check_output(['git','diff','--','Cargo.toml','src/lib.rs','src/rendezvous_server.rs'],cwd=source)
    common_diff=subprocess.check_output(['git','diff','--','protos/rendezvous.proto'],cwd=source/'libs/hbb_common')
    assert changes and common_diff
    with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as bundle:
        bundle.write(binary,name)
        bundle.writestr('gateway.json',json.dumps({'format':'omnilink-rendezvous-component-v1','version':'1.1.16-omnilink.1','platform':a.platform,'upstream':UPSTREAM,'build_commit':commit,'sha256':hashlib.sha256(binary.read_bytes()).hexdigest(),'native_udp_registration':True}))
        bundle.writestr('OMNILINK-SERVER.patch',changes);bundle.writestr('OMNILINK-HBB-COMMON.patch',common_diff)
        for file in ['omnilink_gateway_udp.rs','omnilink_registration_udp.rs','omnilink_registration_proxy.rs','omnilink_registration_wire.rs']:bundle.write(source/'src'/file,file)
        bundle.write(source/'Cargo.lock','Cargo.lock')
        license=next(p for p in [source/'LICENCE',source/'LICENSE'] if p.is_file());bundle.write(license,'LICENSE.RustDeskServer')
    tag='gateway-build-'+commit
    entries=json.loads(gh('api','repos/'+REPOSITORY+'/releases?per_page=100'))
    entry=next((e for e in entries if e['tag_name']==tag),None)
    if entry is None:
        try:entry=json.loads(gh('api','--method','POST','repos/'+REPOSITORY+'/releases','--input','-',body=json.dumps({'tag_name':tag,'target_commitish':commit,'name':'Unsigned registration gateway '+commit[:12],'draft':True,'prerelease':True,'make_latest':'false','body':'Third-party component build. Not an OmniLink application update.'})))
        except subprocess.CalledProcessError:
            # Independent platform jobs may create the same immutable draft.
            entries=json.loads(gh('api','repos/'+REPOSITORY+'/releases?per_page=100'));entry=next(e for e in entries if e['tag_name']==tag)
    assert entry['draft'] is True and entry['target_commitish']==commit
    existing=next((e for e in entry['assets'] if e['name']==archive.name),None)
    if existing:
        assert existing.get('digest')=='sha256:'+hashlib.sha256(archive.read_bytes()).hexdigest(),'Refusing to replace a different build'
    else:subprocess.run(['gh','release','upload',tag,str(archive),'--repo',REPOSITORY],check=True)
    print('UNSIGNED_GATEWAY_COMPONENT_STORED',a.platform,flush=True)

if __name__=='__main__':main()
