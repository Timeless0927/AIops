"""Apply the pinned Connection patch to an explicit npm package copy, never site-packages."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile


def prepare(archive, destination, *, session_controller=False, gateway=False, sdk_server=False):
    here = Path(__file__).resolve().parent
    if sum((session_controller, gateway, sdk_server)) > 1:
        raise ValueError('Choose one fixed package patch')
    metadata = 'sdk-server-upstream.json' if sdk_server else 'gateway-upstream.json' if gateway else 'session-upstream.json' if session_controller else 'upstream.json'
    upstream = json.loads((here/metadata).read_text())
    if hashlib.sha256(archive.read_bytes()).hexdigest() != upstream['tarball_sha256']:
        raise ValueError('Connection tarball differs from fixed rc.2 artifact')
    destination.mkdir(mode=0o700)
    with tarfile.open(archive) as tar:
        if any(m.name.startswith('/') or '..' in Path(m.name).parts or m.issym() or m.islnk() for m in tar.getmembers()):
            raise ValueError('Invalid Connection package archive')
        tar.extractall(destination)
    package = destination/'package'
    manifest = json.loads((package/'package.json').read_text())
    module = package/'lib/index.js'
    if (manifest['name'] != upstream['package'] or manifest['version'] != upstream['version']
            or hashlib.sha256(module.read_bytes()).hexdigest() != upstream['lib_sha256']):
        raise ValueError('Connection input module differs from fixed rc.2')
    patch = 'sdk-server-rc2.patch' if sdk_server else 'gateway-rc2.patch' if gateway else 'session-controller-rc2.patch' if session_controller else 'connection-rc2.patch'
    subprocess.run(['patch', '-p1', '-i', str(here/patch)], cwd=package, check=True)
    if hashlib.sha256(module.read_bytes()).hexdigest() != upstream['patched_sha256']:
        raise ValueError('Connection patched module digest mismatch')
    subprocess.run(['node', '--check', str(module)], check=True)
    print(package)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--session-controller', action='store_true')
    parser.add_argument('--gateway', action='store_true')
    parser.add_argument('--sdk-server', action='store_true')
    args = parser.parse_args()
    prepare(args.archive.resolve(), args.destination.resolve(), session_controller=args.session_controller, gateway=args.gateway, sdk_server=args.sdk_server)
