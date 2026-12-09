"""Commit-bound draft assets for the public AGPL remote-engine build only.

This deliberately does not share the private application build exchange. It
accepts only generated RustDesk bridges and the three third-party runtime ZIPs.
No signing secret or application source is needed on the public runner.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile

REPOSITORY = 'ZHN0019/OmniLink-Releases'
PLATFORMS = ('windows-x86_64', 'linux-x86_64', 'linux-aarch64')


def gh(*args, data=None):
    return subprocess.check_output(['gh', *args], input=data, text=True, encoding='utf-8')


def identity(commit):
    if not re.fullmatch(r'[0-9a-f]{40}', commit) or os.environ.get('GITHUB_REPOSITORY') != REPOSITORY:
        raise ValueError('Public component build identity mismatch')
    if json.loads(gh('api', 'repos/' + REPOSITORY)).get('private') is not False:
        raise ValueError('This exchange is exclusively for public third-party source')
    return 'engine-build-' + commit


def release(tag, commit, create=False):
    entries = json.loads(gh('api', 'repos/' + REPOSITORY + '/releases?per_page=100'))
    entry = next((v for v in entries if v['tag_name'] == tag), None)
    if entry is None and create:
        entry = json.loads(gh('api', '--method', 'POST', 'repos/' + REPOSITORY + '/releases', '--input', '-', data=json.dumps({
            'tag_name': tag, 'target_commitish': commit, 'draft': True, 'prerelease': True,
            'make_latest': 'false', 'name': 'Unsigned remote-engine build ' + commit[:12],
            'body': 'Third-party component build intermediates. Not an OmniLink application update.'})))
    if entry is None or entry.get('draft') is not True or entry['target_commitish'] != commit:
        raise ValueError('Missing draft or immutable build identity mismatch')
    return entry


def bridge_members(archive):
    members = archive.infolist()
    if not 1 <= len(members) <= 4 or sum(v.file_size for v in members) > 32 * 1024 * 1024:
        raise ValueError('Invalid bridge size')
    names = [v.filename for v in members]
    if len(set(names)) != len(names):
        raise ValueError('Duplicate bridge member')
    for member in members:
        if not re.fullmatch(r'bridge_generated(?:\.[a-z]+)?\.rs', member.filename) or (member.external_attr >> 16) & 0o170000 == 0o120000:
            raise ValueError('Invalid bridge member')
    return members


def upload(tag, entry, file):
    existing = next((v for v in entry['assets'] if v['name'] == file.name), None)
    if existing:
        if existing.get('digest') != 'sha256:' + hashlib.sha256(file.read_bytes()).hexdigest():
            raise ValueError('Refusing to replace a different build asset')
        return
    subprocess.run(['gh', 'release', 'upload', tag, str(file), '--repo', REPOSITORY], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['upload-bridge', 'download-bridge', 'upload-package'])
    parser.add_argument('--commit', default=os.environ.get('GITHUB_SHA', ''))
    parser.add_argument('--source', type=Path, default=Path('engine/src'))
    parser.add_argument('--directory', type=Path, default=Path('remote-packages'))
    parser.add_argument('--sha256')
    args = parser.parse_args()
    tag = identity(args.commit)
    entry = release(tag, args.commit, create=args.operation == 'upload-bridge')
    args.directory.mkdir(parents=True, exist_ok=True)
    if args.operation == 'upload-bridge':
        sources = sorted(args.source.glob('bridge_generated*.rs'))
        if not sources:
            raise ValueError('Missing generated bridge')
        staged = args.directory / 'bridge.pending.zip'
        with zipfile.ZipFile(staged, 'w', zipfile.ZIP_DEFLATED) as archive:
            for source in sources:
                member = zipfile.ZipInfo(source.name, (1980, 1, 1, 0, 0, 0))
                member.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(member, source.read_bytes())
        with zipfile.ZipFile(staged) as archive:
            bridge_members(archive)
        digest = hashlib.sha256(staged.read_bytes()).hexdigest()
        final = args.directory / ('bridge-' + digest + '.zip')
        staged.replace(final)
        upload(tag, entry, final)
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            output.write('sha256=' + digest + '\n')
    elif args.operation == 'download-bridge':
        if not args.sha256 or not re.fullmatch(r'[0-9a-f]{64}', args.sha256):
            raise ValueError('Missing bridge digest')
        name = 'bridge-' + args.sha256 + '.zip'
        subprocess.run(['gh', 'release', 'download', tag, '--repo', REPOSITORY, '--pattern', name, '--dir', str(args.directory), '--clobber'], check=True)
        file = args.directory / name
        if hashlib.sha256(file.read_bytes()).hexdigest() != args.sha256:
            raise ValueError('Bridge digest mismatch')
        args.source.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(file) as archive:
            for member in bridge_members(archive):
                (args.source / member.filename).write_bytes(archive.read(member))
    else:
        packages = sorted(args.directory.glob('omnilink-remote-engine-*.zip'))
        if len(packages) != 1 or packages[0].name not in ['omnilink-remote-engine-' + v + '.zip' for v in PLATFORMS] or packages[0].stat().st_size > 256 * 1024 * 1024:
            raise ValueError('Expected one third-party runtime')
        with zipfile.ZipFile(packages[0]) as archive:
            metadata = json.loads(archive.read('omnilink-engine.json'))
            if packages[0].name != 'omnilink-remote-engine-' + metadata['platform'] + '.zip' or metadata['source_commit'] != '95cca3f661f635b3cc85c04935fe8d96d8f432ef':
                raise ValueError('Runtime identity mismatch')
        upload(tag, entry, packages[0])
    print('Public third-party draft exchange complete; no application update published.')


if __name__ == '__main__':
    main()
