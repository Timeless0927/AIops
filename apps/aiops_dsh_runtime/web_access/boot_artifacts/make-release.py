"""Create exact published deltas after the two real narrow builds; no compilation here."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile

OWNER = Path(__file__).resolve().parent


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def files(root):
    return {p.relative_to(root).as_posix(): sha(p) for p in sorted(root.rglob('*')) if p.is_file()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--archives', type=Path, required=True)
    parser.add_argument('--work', type=Path, required=True)
    args = parser.parse_args()
    for spec in json.loads((OWNER / 'official-archives.json').read_text()):
        if sha(args.archives / spec['filename']) != spec['sha256']:
            raise ValueError('Unexpected exact official archive: ' + spec['filename'])
    args.work.mkdir()
    expected = json.loads((OWNER / 'build-inputs.json').read_text())
    for name, value in expected['source_files'].items():
        if sha(args.source / name) != value:
            raise ValueError('Unexpected build input: ' + name)
    specs = {}
    for key, name, entry in [('web', 'dsh-client-web', 'lib/index.js'),
                             ('frontend', 'dsh-web-frontend', 'dist/index.html'),
                             ('webapp', 'dsh-web-app', 'lib/index.js')]:
        archive = args.archives / (f'deepseek-ai-{name}-0.2.1-rc.2.tgz')
        before = args.work / key / 'before'
        before.mkdir(parents=True)
        with tarfile.open(archive) as tar:
            for member in tar.getmembers():
                if (not (member.isfile() or member.isdir()) or
                        member.name.startswith('/') or '..' in Path(member.name).parts):
                    raise ValueError('Invalid official release archive')
            tar.extractall(before)
        before = before / 'package'
        after = args.work / key / 'after'
        shutil.copytree(before, after)
        if key == 'web':
            for rel in files(before):
                if rel.startswith('lib/'):
                    shutil.copyfile(args.source / 'packages/client/web' / rel, after / rel)
        if key == 'frontend':
            shutil.rmtree(after / 'dist')
            shutil.copytree(args.source / 'apps/web/dist', after / 'dist',
                            ignore=shutil.ignore_patterns('*.map', 'preview', 'preview.html'))
        old, new = files(before), files(after)
        changed = sorted(rel for rel in old.keys() | new.keys() if old.get(rel) != new.get(rel))
        patches = []
        if changed:
            delta = []
            for rel in changed:
                result = subprocess.run(['diff', '-u', '-L', 'a/' + rel if rel in old else '/dev/null',
                                         '-L', 'b/' + rel if rel in new else '/dev/null',
                                         str(before / rel) if rel in old else '/dev/null',
                                         str(after / rel) if rel in new else '/dev/null'],
                                        stdout=subprocess.PIPE, check=False)
                if result.returncode != 1:
                    raise ValueError('Expected a real release difference: ' + rel)
                delta.append(result.stdout)
            patch = OWNER / (key + '-rc2.patch.gz')
            patch.write_bytes(gzip.compress(b''.join(delta), mtime=0))
            patches = [{'path': patch.name, 'sha256': sha(patch), 'encoding': 'gzip'}]
        manifest = json.loads((after / 'package.json').read_text())
        specs[key] = {'name': manifest['name'], 'version': manifest['version'],
                      'tarball': archive.name, 'tarball_sha256': sha(archive),
                      'entrypoint': entry, 'input_files': old, 'output_files': new,
                      'rebuilt_paths': changed, 'patches': patches}
    for key, directory, entry in [
        ('scoped', OWNER.parent / 'scoped_connection_client', 'index.mjs'),
        ('boot', OWNER / 'profile-entry', 'index.mjs'),
        ('trajectory', OWNER.parent / 'trajectory_client', 'index.mjs'),
        ('input-status', OWNER.parent / 'input_status_client', 'index.mjs'),
        ('attachments', OWNER.parent / 'attachment_client', 'index.mjs'),
    ]:
        names = ['package.json', 'index.mjs'] + ([] if key == 'boot' else ['client.js'])
        manifest = json.loads((directory / 'package.json').read_text())
        specs[key] = {'name': manifest['name'], 'version': manifest['version'],
                      'source': directory.relative_to(OWNER.parent).as_posix(),
                      'entrypoint': entry, 'output_files': {name: sha(directory / name) for name in names}}
    result = {'release': '0.2.1-rc.2', 'upstream_commit': '332895e',
              'accepted_source': '95eb8319', 'semantic_typecheck': False,
              'build_inputs_sha256': sha(OWNER / 'build-inputs.json'),
              'frontend_lock_sha256': sha(OWNER / 'frontend-package-lock.json'),
              'frontend_inputs_sha256': sha(OWNER / 'frontend-inputs.json'),
              'official_archives_sha256': sha(OWNER / 'official-archives.json'),
              'overlay_sha256': sha(OWNER / 'profile.patch.yml'), 'packages': specs}
    (OWNER / 'compiled-manifest.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({k: {'files': len(v['output_files']), 'changed': len(v.get('rebuilt_paths', []))}
                      for k, v in specs.items()}))


if __name__ == '__main__':
    main()
