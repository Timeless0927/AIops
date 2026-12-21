"""Trusted offline assembly of the fixed rc2 same-Host Web profile."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

from .web_access.prepare_connection import prepare as prepare_patch

ROOT = Path(__file__).resolve().parent
BUNDLES = ['@deepseek-ai/dsh-base', '@deepseek-ai/dsh-web-app']


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def packages():
    lock = json.loads((ROOT / 'web-packages.lock.json').read_text())
    artifacts_root = ROOT / 'web_access/session_factory'
    artifact_manifest = artifacts_root / 'compiled-manifest.json'
    if sha(artifact_manifest) != lock['client_artifacts_sha256']:
        raise ValueError('Web client artifact manifest differs from lock')
    artifacts = json.loads(artifact_manifest.read_text())
    if artifacts['release'] != lock['release'] or artifacts['upstream_commit'] != lock['source_commit']:
        raise ValueError('Web client artifact release differs from lock')
    result = []
    boot_root = ROOT / 'web_access/boot_artifacts'
    boot_manifest = boot_root / 'compiled-manifest.json'
    if sha(boot_manifest) != lock['boot_artifacts_sha256']:
        raise ValueError('Web boot artifact manifest differs from lock')
    boot = json.loads(boot_manifest.read_text())
    if boot['release'] != lock['release'] or boot['upstream_commit'] != lock['source_commit']:
        raise ValueError('Web boot artifact release differs from lock')
    for filename, field in [('build-inputs.json', 'build_inputs_sha256'),
                            ('frontend-package-lock.json', 'frontend_lock_sha256'),
                            ('frontend-inputs.json', 'frontend_inputs_sha256'),
                            ('official-archives.json', 'official_archives_sha256'),
                            ('profile.patch.yml', 'overlay_sha256')]:
        if sha(boot_root / filename) != boot[field]:
            raise ValueError('Web boot build metadata differs from lock')
    for entry in lock['packages']:
        item = dict(entry)
        if metadata := item.get('patch_metadata'):
            item.update(json.loads((ROOT / 'web_access' / metadata).read_text()))
        if artifact := item.get('client_artifact'):
            spec = artifacts['packages'][artifact]
            if spec['name'] != item['package'] or spec['tarball'] != item['archive']:
                raise ValueError('Web client artifact package differs from lock')
            for patch in spec['patches']:
                if sha(artifacts_root / patch['path']) != patch['sha256']:
                    raise ValueError('Web client patch differs from accepted artifact')
            item.setdefault('tarball_sha256', spec['tarball_sha256'])
            if item['tarball_sha256'] != spec['tarball_sha256']:
                raise ValueError('Web client archive differs from artifact manifest')
            item.setdefault('lib_sha256', spec['output_files']['lib/index.js'])
            item['client_output'] = spec
        if artifact := item.get('boot_artifact'):
            spec = boot['packages'][artifact]
            if spec['name'] != item['package'] or spec['version'] != item.get('version', lock['release']):
                raise ValueError('Web boot package differs from lock')
            if spec.get('tarball') != item.get('archive'):
                raise ValueError('Web boot archive differs from lock')
            for patch in spec.get('patches', []):
                if sha(boot_root / patch['path']) != patch['sha256']:
                    raise ValueError('Web boot patch differs from lock')
            if directory := spec.get('source'):
                for name, digest in spec['output_files'].items():
                    if sha(ROOT / 'web_access' / directory / name) != digest:
                        raise ValueError('Web builtin source differs from lock')
            item.update(tarball_sha256=spec.get('tarball_sha256'),
                        lib_sha256=spec['output_files'][spec['entrypoint']],
                        entrypoint=spec['entrypoint'], boot_output=spec)
        result.append(item)
    return result


def _overlay():
    return ((ROOT / 'aiops-web.patch.yml').read_bytes() + b'\n' +
            (ROOT / 'web_access/boot_artifacts/profile.patch.yml').read_bytes())


def _files(root):
    result = []
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise ValueError('Web packages must not contain symlinks')
        if path.is_file():
            result.append({'path': path.relative_to(root).as_posix(), 'sha256': sha(path)})
    return result


def validate(profile):
    """Validate exact builtins separately from Gateway-admitted user plugins."""
    receipt = json.loads((profile / 'web-artifacts.json').read_text())
    if receipt.get('release') != '0.2.1-rc.2' or receipt.get('source_commit') != '332895e':
        raise ValueError('Unexpected Web profile release')
    expected = []
    for item in packages():
        package = profile / 'node_modules' / item['package']
        manifest = json.loads((package / 'package.json').read_text())
        if manifest['name'] != item['package'] or manifest['version'] != item.get('version', '0.2.1-rc.2'):
            raise ValueError('Web package metadata differs from lock')
        if sha(package / item.get('entrypoint', 'lib/index.js')) != item.get('patched_sha256', item['lib_sha256']):
            raise ValueError('Web package module differs from lock')
        if spec := item.get('client_output'):
            if {row['path']: row['sha256'] for row in _files(package)} != spec['output_files']:
                raise ValueError('Web client package files differ from accepted artifact')
        if spec := item.get('boot_output'):
            if {row['path']: row['sha256'] for row in _files(package)} != spec['output_files']:
                raise ValueError('Web boot package files differ from locked artifact')
        expected.append({'package': item['package'], 'tarball_sha256': item['tarball_sha256'],
                         'files': _files(package)})
    if receipt['packages'] != expected:
        raise ValueError('Web package files differ from preparation receipt')
    if (profile / 'cordis.patch.yml').read_bytes() != _overlay():
        raise ValueError('Web profile overlay differs from fixed assembly')
    return {item['package'] for item in packages()}


def prepare(home, archives):
    """Read supplied release tarballs; no network, pnpm, build or VFS edits."""
    profile = home / 'profiles/aiops-web'
    if profile.exists():
        raise ValueError('Use a new inactive aiops-web profile destination')
    items = packages()
    for item in items:
        if 'archive' not in item:
            continue
        archive = archives / item['archive']
        if not archive.is_file() or sha(archive) != item['tarball_sha256']:
            raise ValueError('Web tarball differs from fixed lock: ' + item['package'])
    profile.mkdir(parents=True, mode=0o700)
    records = []
    for index, item in enumerate(items):
        staging = profile / ('prepare-' + str(index))
        if spec := item.get('boot_output'):
            if directory := spec.get('source'):
                (staging / 'package').mkdir(parents=True)
                for name in spec['output_files']:
                    target = staging / 'package' / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / 'web_access' / directory / name, target)
            else:
                staging.mkdir()
                with tarfile.open(archives / item['archive']) as tar:
                    if any(m.name.startswith('/') or '..' in Path(m.name).parts or
                           not (m.isfile() or m.isdir()) or Path(m.name).parts[0] != 'package'
                           for m in tar.getmembers()):
                        raise ValueError('Invalid Web package archive')
                    tar.extractall(staging)
                if {row['path']: row['sha256'] for row in _files(staging / 'package')} != spec['input_files']:
                    raise ValueError('Web boot input files differ from lock')
                for patch in spec['patches']:
                    raw = (ROOT / 'web_access/boot_artifacts' / patch['path']).read_bytes()
                    subprocess.run(['patch', '-E', '--batch', '--fuzz=0', '-p1'],
                                   input=gzip.decompress(raw), cwd=staging / 'package',
                                   check=True, timeout=30, stdout=subprocess.DEVNULL)
            if {row['path']: row['sha256'] for row in _files(staging / 'package')} != spec['output_files']:
                raise ValueError('Prepared Web boot files differ from lock')
        elif mode := item.get('patch_mode'):
            archive = archives / item['archive']
            prepare_patch(archive, staging, **({mode: True} if mode != 'connection' else {}))
        else:
            archive = archives / item['archive']
            staging.mkdir()
            with tarfile.open(archive) as tar:
                if any(m.name.startswith('/') or '..' in Path(m.name).parts or
                       not (m.isfile() or m.isdir()) or Path(m.name).parts[0] != 'package'
                       for m in tar.getmembers()):
                    raise ValueError('Invalid Web package archive')
                tar.extractall(staging)
        if spec := item.get('client_output'):
            # The existing Session mode already applies its accepted server patch.
            # Only append the accepted client delta; UiSession has no server patch.
            patch = ROOT / 'web_access/session_factory' / spec['patches'][-1]['path']
            subprocess.run(['patch', '--batch', '--fuzz=0', '-p1', '-i', str(patch)],
                           cwd=staging / 'package', check=True, timeout=15)
            if {row['path']: row['sha256'] for row in _files(staging / 'package')} != spec['output_files']:
                raise ValueError('Prepared Web client differs from accepted artifact')
        target = profile / 'node_modules' / item['package']
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging / 'package'), target)
        staging.rmdir()
        if 'archive' in item and not (target / 'LICENSE').is_file():
            raise ValueError('Upstream license is required')
        records.append({'package': item['package'], 'tarball_sha256': item['tarball_sha256'],
                        'files': _files(target)})
    (profile / 'package.json').write_text(json.dumps({
        'name': 'aiops-web-profile', 'private': True, 'type': 'module',
        'dsh': {'profile': {'bundles': BUNDLES}},
    }, indent=2))
    (profile / 'cordis.patch.yml').write_bytes(_overlay())
    (profile / 'web-artifacts.json').write_text(json.dumps({
        'release': '0.2.1-rc.2', 'source_commit': '332895e', 'packages': records,
    }, indent=2))
    # Let the fixed carrier materialize its canonical empty root before sealing;
    # otherwise first launch rewrites cordis.yml and invalidates its own seal.
    from deepseek_harness_runtime import resolve_bundled_launch_args
    cache = home.parent / 'prepare-cache'
    cache.mkdir(exist_ok=True)
    subprocess.run([*resolve_bundled_launch_args(), '--profile', 'aiops-web', '--dump-default-config'],
                   env={'PATH': os.defpath, 'DSH_HOME': str(home), 'HOME': str(cache),
                        'TMPDIR': str(cache), 'NO_COLOR': '1', 'CI': 'true'},
                   check=True, timeout=30, stdout=subprocess.DEVNULL)
    validate(profile)
    return profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--archives', type=Path, required=True)
    args = parser.parse_args()
    print(prepare(args.home.resolve(), args.archives.resolve()))


if __name__ == '__main__':
    main()
