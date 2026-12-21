"""M2d2 artifact/profile boundary; real offline preparation and existing seal consumer."""
import hashlib
import json
import os
from pathlib import Path
import shutil

import pytest

from aiops.contracts.dsh import canonical_json
from apps.aiops_dsh_runtime import web_profile
from apps.aiops_dsh_runtime.profile import record_installed, verifier


@pytest.fixture
def archives():
    value = os.environ.get('AIOPS_TEST_DSH_WEB_ARCHIVES')
    if not value:
        pytest.skip('Supply the ten exact official release archives')
    return Path(value)


@pytest.fixture
def sealed(tmp_path, archives):
    home = tmp_path / 'home'
    web_profile.prepare(home, archives)
    snapshot = {'plugins': [], 'snapshot_digest': hashlib.sha256(canonical_json({'plugins': []})).hexdigest()}
    evidence, manifest = tmp_path / 'evidence.json', tmp_path / 'gateway.json'
    digest = record_installed(home, snapshot, evidence, manifest, profile='aiops-web')
    return home, snapshot, evidence, manifest, digest


def test_boot_artifacts_relocate_and_seal_current_runtime(sealed, tmp_path):
    home, _, evidence, manifest, digest = sealed
    profile = home / 'profiles/aiops-web'
    builtins = web_profile.validate(profile)
    assert len(builtins) == 15
    assert '@aiops/dsh-trajectory-view' in builtins
    assert '@aiops/dsh-input-status' in builtins
    assert '@aiops/dsh-attachments' in builtins
    assert '@aiops/dsh-txt-attachments' not in builtins
    overlay = (profile / 'cordis.patch.yml').read_text()
    assert "name: './node_modules/@deepseek-ai/dsh-web-app/lib/index.js'" in overlay
    assert "name: './node_modules/@aiops/dsh-scoped-connection/index.mjs'" in overlay
    assert "name: './node_modules/@aiops/dsh-trajectory-view/index.mjs'" in overlay
    assert "name: './node_modules/@aiops/dsh-input-status/index.mjs'" in overlay
    assert "name: './node_modules/@aiops/dsh-attachments/index.mjs'" in overlay
    assert 'openBrowser: false, printUrl: false, surfaceContext: false' in overlay
    assert json.loads((profile / 'package.json').read_text())['dsh']['profile']['bundles'] == web_profile.BUNDLES
    rows = {r['path']: r['sha256'] for r in json.loads(evidence.read_text())['artifacts']}
    from aiops.contracts import dsh
    assert rows['protocol/dsh.py'] == hashlib.sha256(Path(dsh.__file__).read_bytes()).hexdigest()
    assert not any('txt_attachment_client/' in path or '/@aiops/dsh-txt-attachments/' in path for path in rows)
    for rel in ['web_profile.py', 'web_assembly.py', 'web-packages.lock.json',
                'web_access/boot_artifacts/compiled-manifest.json']:
        assert rows['platform/' + rel] == hashlib.sha256((web_profile.ROOT / rel).read_bytes()).hexdigest()
    assert 'profile/node_modules/@aiops/dsh-trajectory-view/client.js' in rows
    for package, source in [('dsh-scoped-connection', 'scoped_connection_client'),
                            ('dsh-input-status', 'input_status_client'),
                            ('dsh-attachments', 'attachment_client')]:
        for filename in ('package.json', 'index.mjs', 'client.js'):
            assert rows[f'profile/node_modules/@aiops/{package}/{filename}'] == rows[f'platform/web_access/{source}/{filename}']
    assert 'profile/node_modules/@deepseek-ai/dsh-web-frontend/dist/index.html' in rows
    relocated = tmp_path / 'relocated'
    shutil.copytree(home, relocated)
    assert verifier(relocated, evidence, manifest)() == digest


@pytest.mark.parametrize('key', ['web', 'frontend', 'webapp'])
@pytest.mark.parametrize('change', ['missing', 'corrupt'])
def test_new_official_archives_fail_before_any_profile_write(tmp_path, archives, key, change):
    inputs = tmp_path / 'archives'
    inputs.mkdir()
    for item in web_profile.packages():
        if 'archive' not in item:
            continue
        if item.get('boot_artifact') == key:
            if change == 'corrupt':
                (inputs / item['archive']).write_bytes(b'wrong release')
        else:
            shutil.copyfile(archives / item['archive'], inputs / item['archive'])
    home = tmp_path / 'home'
    with pytest.raises(ValueError, match='tarball differs'):
        web_profile.prepare(home, inputs)
    assert not home.exists()


@pytest.mark.parametrize('relative', [
    'boot_artifacts/compiled-manifest.json', 'boot_artifacts/frontend-rc2.patch.gz',
    'boot_artifacts/profile-entry/index.mjs', 'scoped_connection_client/client.js',
    'attachment_client/client.js',
])
def test_build_metadata_and_builtin_inputs_fail_before_write(tmp_path, monkeypatch, relative):
    root = tmp_path / 'owner'
    shutil.copytree(web_profile.ROOT / 'web_access', root / 'web_access',
                    ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copyfile(web_profile.ROOT / 'web-packages.lock.json', root / 'web-packages.lock.json')
    target = root / 'web_access' / relative
    target.write_bytes(target.read_bytes() + b' ')
    monkeypatch.setattr(web_profile, 'ROOT', root)
    home = tmp_path / 'home'
    with pytest.raises(ValueError, match='differs'):
        web_profile.prepare(home, tmp_path / 'unused')
    assert not home.exists()


@pytest.mark.parametrize('package,relative', [
    ('@deepseek-ai/dsh-client-web', 'lib/types/boot-client.d.ts'),
    ('@deepseek-ai/dsh-web-frontend', 'dist/index.html'),
    ('@aiops/dsh-scoped-connection', 'client.js'),
    ('@aiops/dsh-web-boot', 'index.mjs'),
    ('@aiops/dsh-attachments', 'client.js'),
])
def test_rewritten_receipt_cannot_reseal_changed_boot_output(sealed, package, relative):
    home, snapshot, evidence, manifest, _ = sealed
    profile = home / 'profiles/aiops-web'
    target = profile / 'node_modules' / package / relative
    target.write_bytes(target.read_bytes() + b' ')
    receipt = profile / 'web-artifacts.json'
    value = json.loads(receipt.read_text())
    for item in value['packages']:
        if item['package'] == package:
            for row in item['files']:
                if row['path'] == relative:
                    row['sha256'] = hashlib.sha256(target.read_bytes()).hexdigest()
    receipt.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='differ'):
        record_installed(home, snapshot, evidence, manifest, profile='aiops-web')
