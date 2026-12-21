"""验证 exact rc2 发布包并在全新任务目录组合 accepted server 与 M2a client patch。"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

OWNER = Path(__file__).resolve().parent


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session-tgz', required=True, type=Path)
    parser.add_argument('--ui-tgz', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    metadata = json.loads((OWNER / 'compiled-manifest.json').read_text())
    if args.output.exists():
        parser.error('output 必须不存在；不修改既有 prepared/profile')
    for name, archive in [('session', args.session_tgz), ('ui', args.ui_tgz)]:
        if sha(archive) != metadata['packages'][name]['tarball_sha256']:
            parser.error(f'{name}: exact tarball digest mismatch')
    results = {}
    for name, archive in [('session', args.session_tgz), ('ui', args.ui_tgz)]:
        destination = args.output / name
        destination.mkdir(parents=True)
        with tarfile.open(archive) as tar:
            for member in tar.getmembers():
                path = Path(member.name)
                if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()):
                    raise ValueError(f'unsafe archive entry {member.name}')
            tar.extractall(destination)
        package = destination / 'package'
        spec = metadata['packages'][name]
        for patch in spec['patches']:
            patch_path = OWNER / patch['path']
            if sha(patch_path) != patch['sha256']:
                raise ValueError(f'patch digest mismatch: {patch_path}')
            subprocess.run(['patch', '--batch', '--fuzz=0', '-p1', '-i', str(patch_path.resolve())],
                           cwd=package, check=True, timeout=15)
        actual = {str(p.relative_to(package)): sha(p) for p in sorted(package.rglob('*')) if p.is_file()}
        if actual != spec['output_files']:
            raise ValueError(f'{name}: final output file manifest mismatch')
        results[name] = {'files': len(actual), 'outputs_verified': True,
                         'client_export': json.loads((package / 'package.json').read_text())['exports']['./client']}
    (args.output / 'prepare-result.json').write_text(json.dumps(results, ensure_ascii=False, indent=2) + chr(10))
    print(json.dumps(results, ensure_ascii=False))


if __name__ == '__main__':
    main()
