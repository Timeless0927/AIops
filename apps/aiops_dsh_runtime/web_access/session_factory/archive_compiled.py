"""从 exact 发布包与窄 build 生成两项 client patch/逐文件输出元数据。"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile

OWNER = Path(__file__).resolve().parent
TARGETS = {
    'session': ('packages/api/session-controller', [
        'client/contract/sessions', 'client/index', 'client/sessions/service', 'client/sessions/manager']),
    'ui': ('packages/client/ui-session', ['client/index']),
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('source', 'session-tgz', 'ui-tgz', 'work'):
        parser.add_argument('--' + key, required=True, type=Path)
    args = parser.parse_args()
    args.work.mkdir(parents=True, exist_ok=False)
    metadata = {'status': 'candidate-awaiting-independent-review', 'upstream_commit': '332895e',
                'release': '0.2.1-rc.2', 'build': 'build_clients.py / upstream clientBundle / tsdown',
                'semantic_typecheck': False, 'source_maps': 'build emits maps; exact release files list excludes maps',
                'packages': {}}
    for name, (package, targets) in TARGETS.items():
        tarball = getattr(args, name + '_tgz')
        original = args.work / (name + '-original')
        with tarfile.open(tarball) as tar:
            for member in tar.getmembers():
                path = Path(member.name)
                if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()):
                    raise ValueError('unsafe tar entry')
            tar.extractall(original)
        original /= 'package'
        candidate = args.work / (name + '-candidate')
        shutil.copytree(original, candidate)
        patches = []
        if name == 'session':
            accepted = OWNER.parent / 'session-controller-rc2.patch'
            subprocess.run(['patch', '--batch', '--fuzz=0', '-p1', '-i', str(accepted)],
                           cwd=candidate, check=True, timeout=15)
            patches.append({'path': '../session-controller-rc2.patch', 'sha256': sha(accepted)})
        files = ['lib/client.js'] + [f'lib/types/{p}.{ext}' for p in targets
                 for ext in (['js', 'd.ts'] if name == 'session' else ['d.ts'])]
        parts = []
        for file in files:
            shutil.copyfile(args.source / package / file, candidate / file)
            diff = subprocess.run(['diff', '-u', '--label', 'a/' + file, '--label', 'b/' + file,
                                   str(original / file), str(candidate / file)], capture_output=True, timeout=15)
            if diff.returncode not in (0, 1):
                raise RuntimeError(diff.stderr.decode())
            parts.append(diff.stdout)
        patch = OWNER / (name + '-client-rc2.patch')
        patch.write_bytes(b''.join(parts))
        patches.append({'path': patch.name, 'sha256': sha(patch)})
        metadata['packages'][name] = {
            'name': json.loads((candidate / 'package.json').read_text())['name'],
            'tarball': tarball.name, 'tarball_sha256': sha(tarball), 'patches': patches, 'rebuilt_paths': files,
            'package_json_sha256': sha(candidate / 'package.json'),
            'output_files': {str(p.relative_to(candidate)): sha(p) for p in sorted(candidate.rglob('*')) if p.is_file()},
        }
    (OWNER / 'compiled-manifest.json').write_text(json.dumps(metadata, indent=2) + chr(10))
    print(json.dumps({name: len(spec['output_files']) for name, spec in metadata['packages'].items()}))


if __name__ == '__main__':
    main()
