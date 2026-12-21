from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from aiops.contracts.dsh import canonical_json
from apps.aiops_dsh_runtime.profile import prepare, record_installed, verifier, validate_installed_plugins


def test_prepared_native_profile_is_bound_to_actual_artifacts(tmp_path):
    pytest.importorskip('deepseek_harness')
    snapshot = {'plugins': [], 'snapshot_digest': hashlib.sha256(canonical_json({'plugins': []})).hexdigest()}
    home = tmp_path / 'dsh'
    evidence, manifest = tmp_path / 'evidence.json', tmp_path / 'gateway-profile.json'
    digest = prepare(home, snapshot, evidence, manifest)
    check = verifier(home, evidence, manifest)
    assert check() == digest
    gateway = json.loads(manifest.read_text())
    assert gateway == {'profile_digest': digest, 'admission_snapshot': snapshot}
    sealed = json.loads(evidence.read_text())
    records = sealed['artifacts']
    assert {'profile/package.json', 'platform/native_history_query.js', 'platform/readonly.patch.yml',
            'platform/tool_gate.py', 'platform/gateway_tool_callback.py', 'platform/tool_proxy.py', 'platform/tool_proxy.js',
            'runtime/carrier-0', 'dependencies/requirements-dsh.txt'} <= {r['path'] for r in records}
    bridge = next(record for record in records if record['path'] == 'platform/tool_proxy.js')
    assert bridge['sha256'] == hashlib.sha256(
        Path('apps/aiops_dsh_runtime/tool_proxy.js').read_bytes()).hexdigest()
    # A seal from before the registration rewrite cannot admit the new bridge.
    bridge['sha256'] = '0' * 64
    evidence.write_bytes(canonical_json(sealed))
    manifest.write_bytes(canonical_json({**gateway, 'profile_digest': hashlib.sha256(canonical_json(sealed)).hexdigest()}))
    with pytest.raises(ValueError, match='artifacts'):
        verifier(home, evidence, manifest)()
    assert record_installed(home, snapshot, evidence, manifest) == digest
    package = home / 'profiles/sdk-minimal/package.json'
    original = package.read_text()
    package.write_text(original + '\n')
    with pytest.raises(ValueError, match='artifacts'):
        check()
    package.write_text(original)
    manifest.write_bytes(canonical_json({**gateway, 'profile_digest': 'a' * 64}))
    with pytest.raises(ValueError, match='digest'):
        verifier(home, evidence, manifest)()


def native_install_fixture(root, source):
    """Native lock-format fixture; real CLI acceptance is recorded separately."""
    import yaml
    name, version = '@fixture/read-only', '1.2.0'
    profile = root / 'profile'
    installed = profile / 'node_modules' / name
    installed.mkdir(parents=True)
    (installed / 'package.json').write_text(json.dumps({'name': name, 'version': version}))
    if source['type'] == 'npm':
        spec, resolved = version, version
        key = name + '@' + version
        resolution = {'tarball': source['registry'] + '/' + name + '/-/read-only-' + version + '.tgz',
                      'integrity': 'sha512-fixture'}
    else:
        spec = 'git+' + source['url'] + '#' + source['commit'] + '&path:' + source['path']
        resolved = 'native-git-resolution'
        key = resolved
        resolution = {'type': 'git', 'repo': source['url'], 'commit': source['commit'], 'path': source['path']}
    package = {'dependencies': {name: spec}}
    lock = {'lockfileVersion': '9.0', 'importers': {'.': {'dependencies': {
        name: {'specifier': spec, 'version': resolved}}}}, 'packages': {key: {'resolution': resolution}}}
    (profile / 'pnpm-lock.yaml').write_text(yaml.safe_dump(lock))
    return profile, package, [{'name': name, 'version': version, 'source': source}]


@pytest.mark.parametrize('failure', [None, 'installer', 'source'])
def test_prepare_nonempty_snapshot_through_native_child(tmp_path, monkeypatch, failure):
    """Exercise the subprocess seam and real sealing, without installing a package."""
    import deepseek_harness_runtime
    import yaml

    source = {'type': 'npm', 'registry': 'https://approved.example.test/npm'}
    native, package, plugins = native_install_fixture(tmp_path, source)
    package['dsh'] = {'profile': {'bundles': ['@deepseek-ai/dsh-sdk-minimal', plugins[0]['name']]}}
    (native / 'package.json').write_text(json.dumps(package), encoding='utf-8')
    if failure == 'source':
        lock_path = native / 'pnpm-lock.yaml'
        lock = yaml.safe_load(lock_path.read_text())
        resolution = lock['packages']['@fixture/read-only@1.2.0']['resolution']
        resolution['tarball'] = 'https://unapproved.example.test/read-only-1.2.0.tgz'
        lock_path.write_text(yaml.safe_dump(lock), encoding='utf-8')
    snapshot = {'plugins': plugins, 'snapshot_digest': hashlib.sha256(canonical_json({'plugins': plugins})).hexdigest()}
    ca = tmp_path / 'registry-ca.pem'
    ca.write_text('controlled child checks forwarding; no TLS connection', encoding='utf-8')
    policy = {'registry': source['registry'], 'target': '@fixture/read-only@1.2.0',
              'ca': str(ca), 'failure': failure}
    (tmp_path / 'policy.json').write_text(json.dumps(policy), encoding='utf-8')
    child = tmp_path / 'tool/native_child.py'
    child.parent.mkdir()
    child.write_text(f'#!{sys.executable} -ISB\n' + textwrap.dedent('''\
        import json, os, pathlib, shutil, sys
        root = pathlib.Path(__file__).parent.parent
        policy = json.loads((root / 'policy.json').read_text(encoding='utf-8'))
        home = pathlib.Path(os.environ['DSH_HOME'])
        destination = home / 'profiles/sdk-minimal'
        if sys.argv[1:] == ['--profile', 'sdk-minimal', '--dump-default-config']:
            destination.mkdir(parents=True)
            (destination / 'package.json').write_text('{}', encoding='utf-8')
        else:
            observed = {'argv': sys.argv[1:], 'registry': os.environ.get('pnpm_config_registry'),
                        'exact': os.environ.get('pnpm_config_save_exact'),
                        'tarball': os.environ.get('pnpm_config_lockfile_include_tarball_url'),
                        'ca': os.environ.get('NODE_EXTRA_CA_CERTS'),
                        'tls_override': os.environ.get('NODE_TLS_REJECT_UNAUTHORIZED')}
            (root / 'child-observed.json').write_text(json.dumps(observed), encoding='utf-8')
            assert observed['argv'] == ['plugin', '--profile', 'sdk-minimal', 'add', policy['target']]
            assert observed['registry'] == policy['registry']
            assert observed['exact'] == observed['tarball'] == 'true'
            assert observed['ca'] == policy['ca'] and observed['tls_override'] is None
            if policy['failure'] == 'installer':
                sys.exit(17)
            shutil.copytree(root / 'profile', destination, dirs_exist_ok=True)
        '''), encoding='utf-8')
    child.chmod(0o700)
    monkeypatch.setattr(deepseek_harness_runtime, 'resolve_bundled_launch_args',
                        lambda: [str(child)])
    monkeypatch.setenv('pnpm_config_registry', 'https://ambient-unapproved.example.test')
    monkeypatch.setenv('NODE_TLS_REJECT_UNAUTHORIZED', '0')
    home, evidence, manifest = tmp_path / 'dsh', tmp_path / 'evidence.json', tmp_path / 'manifest.json'
    if failure:
        expected_error = subprocess.CalledProcessError if failure == 'installer' else ValueError
        with pytest.raises(expected_error) as rejected:
            prepare(home, snapshot, evidence, manifest, registry_ca=ca)
        if failure == 'installer':
            assert rejected.value.returncode == 17
        else:
            assert 'admitted registry source' in str(rejected.value)
        assert not evidence.exists() and not manifest.exists()
    else:
        digest = prepare(home, snapshot, evidence, manifest, registry_ca=ca)
        assert verifier(home, evidence, manifest)() == digest
        assert json.loads(manifest.read_text()) == {'profile_digest': digest, 'admission_snapshot': snapshot}
        assert json.loads(evidence.read_text())['admission_snapshot'] == snapshot
    observed = json.loads((tmp_path / 'child-observed.json').read_text())
    assert observed['registry'] == source['registry']
    assert observed['exact'] == observed['tarball'] == 'true'
    assert observed['ca'] == str(ca) and observed['tls_override'] is None


@pytest.mark.parametrize('change', [None, 'version', 'source', 'commit', 'path', 'conflict'])
def test_native_resolution_and_metadata_must_match_admitted_source(tmp_path, change):
    source = {'type': 'git', 'url': 'https://example.test/plugins.git', 'commit': 'a' * 40, 'path': 'packages/read-only'}
    if change in {None, 'version', 'source', 'conflict'}:
        source = {'type': 'npm', 'registry': 'https://registry.example.test'}
    profile, package, plugins = native_install_fixture(tmp_path, source)
    if change is None:
        validate_installed_plugins(profile, package, plugins)
        return
    if change == 'version':
        metadata = profile / 'node_modules/@fixture/read-only/package.json'
        metadata.write_text(json.dumps({'name': '@fixture/read-only', 'version': '1.3.0'}))
    elif change == 'source':
        plugins[0]['source'] = {'type': 'npm', 'registry': 'https://wrong.example.test'}
    elif change in {'commit', 'path'}:
        plugins[0]['source'] = {**source, change: 'b' * 40 if change == 'commit' else 'packages/other'}
    else:
        plugins.append({**plugins[0], 'version': '1.3.0'})
    with pytest.raises(ValueError):
        validate_installed_plugins(profile, package, plugins)


def test_exact_git_resolution_is_accepted_and_missing_proof_is_rejected(tmp_path):
    source = {'type': 'git', 'url': 'https://example.test/plugins.git', 'commit': 'a' * 40, 'path': 'packages/read-only'}
    profile, package, plugins = native_install_fixture(tmp_path, source)
    validate_installed_plugins(profile, package, plugins)
    (profile / 'pnpm-lock.yaml').write_text('lockfileVersion: 9\n')
    with pytest.raises(ValueError, match='resolution'):
        validate_installed_plugins(profile, package, plugins)


def test_skill_profile_change_rejects_old_seal_and_requires_new_manifest(tmp_path, monkeypatch):
    """Use native preparation and actual admission; no runtime/model activation."""
    import shutil
    import yaml
    from apps.aiops_dsh_runtime import profile
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
    from apps.aiops_k8s_gateway.dsh_plugin_registry import DSHPluginRegistry
    from apps.aiops_k8s_gateway.dsh_profile import DshProfileAdmission

    pytest.importorskip('deepseek_harness')
    registry = DSHPluginRegistry(GatewayDatabase(tmp_path / 'gateway.db'))
    snapshot = registry.resolve_admission([])
    staged = tmp_path / 'tree/apps/platform'
    staged.mkdir(parents=True)
    shutil.copy2('requirements-dsh.txt', staged.parents[1] / 'requirements-dsh.txt')
    for path in profile.MODULE_ROOT.iterdir():
        if path.is_file() and path.suffix in {'.py', '.js', '.yml'}:
            shutil.copy2(path, staged / path.name)
    current_patch = (staged / 'readonly.patch.yml').read_text()
    rows = yaml.safe_load(current_patch)
    inserted = [entry for row in rows for entry in row.get('insert', [])]
    assert {entry['name'] for entry in inserted} == {'@deepseek-ai/dsh-skill', '@deepseek-ai/dsh-tool-skill'}
    # Reconstruct the frozen profile without the two new official skill rows.
    old_patch = yaml.safe_dump([row for row in rows if 'insert' not in row])
    (staged / 'readonly.patch.yml').write_text(old_patch)
    monkeypatch.setattr(profile, 'MODULE_ROOT', staged)
    home, evidence, manifest = tmp_path / 'dsh', tmp_path / 'evidence.json', tmp_path / 'manifest.json'
    old_digest = prepare(home, snapshot, evidence, manifest)
    previous = manifest.read_bytes()
    old_check = verifier(home, evidence, manifest)
    admission = DshProfileAdmission(str(manifest), registry)
    assert old_check() == admission() == old_digest
    (staged / 'readonly.patch.yml').write_text(current_patch)
    with pytest.raises(ValueError, match='artifacts'):
        old_check()
    # Actual native installer inventory is sealed again; the new digest is
    # published only through the deployment-owned manifest, never a fallback.
    new_digest = record_installed(home, snapshot, evidence, manifest)
    assert new_digest != old_digest
    assert verifier(home, evidence, manifest)() == admission() == new_digest
    manifest.write_bytes(previous)
    with pytest.raises(ValueError, match='digest'):
        verifier(home, evidence, manifest)()
    assert record_installed(home, snapshot, evidence, manifest) == new_digest
