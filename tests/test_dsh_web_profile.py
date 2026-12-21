"""Fixed release artifacts -> sealed profile, without network or SDK startup."""
import json
import os
from pathlib import Path
import shutil

import pytest

from aiops.contracts.dsh import canonical_json
from apps.aiops_dsh_runtime.profile import record_installed, selected_profile, verifier
from apps.aiops_dsh_runtime.web_profile import prepare, packages, validate, ROOT
import hashlib


@pytest.fixture
def prepared(tmp_path):
    archives = os.environ.get('AIOPS_TEST_DSH_WEB_ARCHIVES')
    if not archives:
        pytest.skip('Supply exact offline rc2 release tarballs with AIOPS_TEST_DSH_WEB_ARCHIVES')
    home = tmp_path / 'dsh'
    prepare(home, Path(archives))
    snapshot = {'plugins': [], 'snapshot_digest': hashlib.sha256(canonical_json({'plugins': []})).hexdigest()}
    evidence, manifest = tmp_path / 'evidence.json', tmp_path / 'manifest.json'
    record_installed(home, snapshot, evidence, manifest, profile='aiops-web')
    return home, evidence, manifest, snapshot


def test_exact_release_profile_is_relocatable_and_bound_to_all_files(prepared, tmp_path):
    home, evidence, manifest, _ = prepared
    check = verifier(home, evidence, manifest)
    digest = check()
    assert selected_profile(evidence) == 'aiops-web'
    relocated = tmp_path / 'relocated'
    shutil.copytree(home, relocated)
    assert verifier(relocated, evidence, manifest)() == digest
    artifacts = {r['path'] for r in json.loads(evidence.read_text())['artifacts']}
    assert {'platform/web_access/admission.mjs', 'platform/web_access/gateway-rc2.patch',
            'platform/web_access/input_status_client/client.js', 'platform/web-packages.lock.json',
            'platform/web_access/session_factory/compiled-manifest.json',
            'platform/web_access/session_factory/session-client-rc2.patch',
            'platform/web_access/session_factory/ui-client-rc2.patch',
            'profile/node_modules/@deepseek-ai/dsh-client-ui-session/lib/client.js',
            'profile/node_modules/@deepseek-ai/dsh-client-ui-session/lib/types/client/index.d.ts'} <= artifacts
    # A non-entry file matters too; changing it must invalidate the actual seal.
    client = home / 'profiles/aiops-web/node_modules/@deepseek-ai/dsh-api-workspace-controller/lib/client.js'
    client.write_bytes(client.read_bytes() + b' ')
    with pytest.raises(ValueError, match='files differ'):
        check()


def test_original_unpatched_gateway_cannot_be_resealed(prepared):
    home, evidence, manifest, snapshot = prepared
    module = home / 'profiles/aiops-web/node_modules/@deepseek-ai/dsh-api-gateway/lib/index.js'
    module.write_bytes(b'not the accepted R1/status gateway')
    with pytest.raises(ValueError, match='module differs'):
        record_installed(home, snapshot, evidence, manifest, profile='aiops-web')


def test_corrupt_archive_rejected_before_destination_is_created(tmp_path):
    archives = tmp_path / 'archives'
    archives.mkdir()
    (archives / packages()[0]['archive']).write_bytes(b'corrupt')
    home = tmp_path / 'dsh'
    with pytest.raises(ValueError, match='tarball differs'):
        prepare(home, archives)
    assert not home.exists()


def test_accepted_clients_compose_with_server_patch_and_keep_exports(prepared):
    home, _, _, _ = prepared
    profile = home / 'profiles/aiops-web'
    accepted = json.loads((ROOT / 'web_access/session_factory/compiled-manifest.json').read_text())
    assert '@aiops/dsh-trajectory-view' in validate(profile)
    for spec in accepted['packages'].values():
        package = profile / 'node_modules' / spec['name']
        actual = {p.relative_to(package).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in package.rglob('*') if p.is_file()}
        assert actual == spec['output_files']
        assert json.loads((package / 'package.json').read_text())['exports']['./client'] == {
            'types': './lib/types/client/index.d.ts', 'default': './lib/client.js'}
        assert 'window.__ModuleLoader__.load({' in (package / 'lib/client.js').read_text()
    server = profile / 'node_modules/@deepseek-ai/dsh-api-session-controller/lib/index.js'
    assert hashlib.sha256(server.read_bytes()).hexdigest() == json.loads(
        (ROOT / 'web_access/session-upstream.json').read_text())['patched_sha256']


@pytest.mark.parametrize('change', ['missing', 'corrupt'])
def test_ui_archive_is_required_before_any_profile_write(tmp_path, change):
    archives = tmp_path / 'archives'
    archives.mkdir()
    # Earlier inputs must be valid so this reaches the newly required UiSession input.
    source = os.environ.get('AIOPS_TEST_DSH_WEB_ARCHIVES')
    if not source:
        pytest.skip('Supply exact offline rc2 release tarballs')
    for item in packages():
        if 'archive' not in item:
            continue
        if item.get('client_artifact') != 'ui':
            shutil.copyfile(Path(source) / item['archive'], archives / item['archive'])
        elif change == 'corrupt':
            (archives / item['archive']).write_bytes(b'corrupt ui release')
    home = tmp_path / 'dsh'
    with pytest.raises(ValueError, match='tarball differs.*ui-session'):
        prepare(home, archives)
    assert not home.exists()


@pytest.mark.parametrize('target', ['compiled-manifest.json', 'session-client-rc2.patch', 'ui-client-rc2.patch'])
def test_client_metadata_and_patch_tampering_rejected_before_prepare(tmp_path, monkeypatch, target):
    from apps.aiops_dsh_runtime import web_profile
    root = tmp_path / 'owner'
    shutil.copytree(ROOT / 'web_access', root / 'web_access', ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copyfile(ROOT / 'web-packages.lock.json', root / 'web-packages.lock.json')
    file = root / 'web_access/session_factory' / target
    file.write_bytes(file.read_bytes() + b' ')
    monkeypatch.setattr(web_profile, 'ROOT', root)
    home = tmp_path / 'dsh'
    with pytest.raises(ValueError, match='differs'):
        prepare(home, tmp_path / 'unused-archives')
    assert not home.exists()


def test_client_declaration_cannot_be_resealed_even_with_rewritten_receipt(prepared):
    home, evidence, manifest, snapshot = prepared
    profile = home / 'profiles/aiops-web'
    declaration = profile / 'node_modules/@deepseek-ai/dsh-client-ui-session/lib/types/client/index.d.ts'
    declaration.write_bytes(declaration.read_bytes() + b' ')
    receipt = profile / 'web-artifacts.json'
    value = json.loads(receipt.read_text())
    for package in value['packages']:
        if package['package'] == '@deepseek-ai/dsh-client-ui-session':
            for row in package['files']:
                if row['path'] == 'lib/types/client/index.d.ts':
                    row['sha256'] = hashlib.sha256(declaration.read_bytes()).hexdigest()
    receipt.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='client package files differ'):
        record_installed(home, snapshot, evidence, manifest, profile='aiops-web')


def test_unknown_sealed_profile_is_rejected(tmp_path):
    evidence = tmp_path / 'evidence.json'
    evidence.write_text(json.dumps({'profile': '../other'}))
    with pytest.raises(ValueError, match='Unsupported'):
        selected_profile(evidence)


def test_readiness_probe_does_not_require_or_copy_web_profile(tmp_path):
    from dataclasses import replace
    from test_dsh_probe_diagnostics import probe_runtime
    runtime, revision, _ = probe_runtime(tmp_path, 'success')
    runtime.config = replace(runtime.config, profile='aiops-web')
    original, selected = runtime._sdk_factory, []
    def sdk(config):
        selected.append(config.profile)
        return original(config)
    runtime._sdk_factory = sdk
    try:
        assert runtime.probe(revision, 'local-probe').ok
        assert selected == ['sdk-minimal']
        assert not (tmp_path / 'home/profiles/aiops-web').exists()
    finally:
        runtime.close()
