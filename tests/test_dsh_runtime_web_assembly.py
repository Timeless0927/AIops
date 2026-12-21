"""Opt-in runtime configuration and the real CLI assembly consumer."""
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import sys
import threading
import time
from types import SimpleNamespace

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID
import pytest

from apps.aiops_dsh_runtime import web_assembly as assembly
from apps.aiops_dsh_runtime import __main__ as entry
from test_dsh_runtime_http import signed


ERROR = 'DSH Web configuration is missing or invalid'


@pytest.fixture
def settings(tmp_path):
    key = tmp_path/'private-web-hmac'
    key.write_bytes(b'synthetic-web-hmac-32-bytes-long!!'); key.chmod(0o600)
    other = tmp_path/'model.key'
    other.write_bytes(b'm'*32); other.chmod(0o600)
    return {'AIOPS_DSH_WEB_ENABLED': 'true', 'AIOPS_DSH_WEB_HMAC_KEY_PATH': str(key)}, other


def test_closed_configuration_never_reads_hmac_or_constructs_publisher(tmp_path, monkeypatch):
    def forbidden(*_, **__): pytest.fail('Closed Web must have no key or publication I/O')
    monkeypatch.setattr(assembly.os, 'open', forbidden)
    monkeypatch.setattr(assembly, 'AtomicGrantPublisher', forbidden)
    config = assembly.RuntimeWebConfig.from_environ(
        {'AIOPS_DSH_WEB_HMAC_KEY_PATH': '/sensitive/not-readable'}, profile='sdk-minimal')
    web = assembly.assemble_runtime_web(config, runtime_dir=tmp_path)
    assert web.host_access is None and web.grants is None
    assert not (tmp_path/'native-history').exists()


@pytest.mark.parametrize('fault', ['flag', 'missing', 'relative', 'short', 'oversize',
                                  'permissions', 'symlink', 'directory', 'profile', 'shared'])
def test_bad_config_is_redacted_before_publication(settings, tmp_path, fault):
    environ, other = settings
    key = Path(environ['AIOPS_DSH_WEB_HMAC_KEY_PATH'])
    profile = 'aiops-web'
    if fault == 'flag': environ['AIOPS_DSH_WEB_ENABLED'] = '1'
    elif fault == 'missing': key.unlink()
    elif fault == 'relative': environ['AIOPS_DSH_WEB_HMAC_KEY_PATH'] = 'sensitive-relative'
    elif fault == 'short': key.write_bytes(b'sensitive')
    elif fault == 'oversize': key.write_bytes(b'x'*4097)
    elif fault == 'permissions': key.chmod(0o640)
    elif fault == 'symlink':
        link = tmp_path/'sensitive-symlink'; link.symlink_to(key)
        environ['AIOPS_DSH_WEB_HMAC_KEY_PATH'] = str(link)
    elif fault == 'directory': environ['AIOPS_DSH_WEB_HMAC_KEY_PATH'] = str(tmp_path)
    elif fault == 'profile': profile = 'sdk-minimal'
    elif fault == 'shared': key.unlink(); os.link(other, key)
    with pytest.raises(assembly.WebConfigurationError) as error:
        assembly.RuntimeWebConfig.from_environ(environ, profile=profile, separate_key_paths=(other,))
    assert str(error.value) == ERROR and str(tmp_path) not in repr(error.value)
    assert not (tmp_path/'native-history').exists()


def test_enabled_builds_one_empty_publisher_for_same_key_and_snapshot(settings, tmp_path, monkeypatch):
    environ, other = settings
    config = assembly.RuntimeWebConfig.from_environ(environ, profile='aiops-web', separate_key_paths=(other,))
    target = tmp_path/'native-history/web-access/grants.json'
    target.parent.mkdir(parents=True); target.write_text('{"old":{"rev":1}}')
    original, publishers = assembly.AtomicGrantPublisher, []
    def publisher(directory):
        value = original(directory); publishers.append(value); return value
    monkeypatch.setattr(assembly, 'AtomicGrantPublisher', publisher)
    web = assembly.assemble_runtime_web(config, runtime_dir=tmp_path, clock=lambda: 100)
    assert len(publishers) == 1 and web.grants.publish is publishers[0]
    assert web.host_access.key_file == Path(environ['AIOPS_DSH_WEB_HMAC_KEY_PATH'])
    assert web.host_access.grants_file == publishers[0].grants_file == target
    assert json.loads(target.read_text()) == {}
    web.grants.update({'actor': 'alice', 'rev': 1, 'validUntil': 110, 'sessions': []})
    assert set(json.loads(target.read_text())) == {'alice'}


def test_publication_initialization_failure_is_redacted(settings, tmp_path, monkeypatch):
    environ, other = settings
    config = assembly.RuntimeWebConfig.from_environ(environ, profile='aiops-web', separate_key_paths=(other,))
    def fail(*_): raise OSError('sensitive-private-path')
    monkeypatch.setattr(assembly, 'AtomicGrantPublisher', fail)
    with pytest.raises(assembly.WebConfigurationError) as error:
        assembly.assemble_runtime_web(config, runtime_dir=tmp_path)
    assert str(error.value) == ERROR


def cli_files(tmp_path):
    """Only deployment files; no model configuration, installation or service."""
    signing = Ed25519PrivateKey.generate()
    tls_key = Ed25519PrivateKey.generate()
    pem = lambda key: key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'runtime.test')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
        .not_valid_after(now+timedelta(hours=1)).add_extension(x509.SubjectAlternativeName([
            x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False).sign(tls_key, None))
    files = {'tls.pem': cert.public_bytes(serialization.Encoding.PEM), 'tls.key': pem(tls_key),
        'model.key': b'm'*32, 'targets.json': b'[]',
        'verification.json': json.dumps({'gateway': {'role': 'gateway', 'public_key':
            signing.public_key().public_bytes(serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo).decode()}}).encode()}
    for filename, data in files.items():
        (tmp_path/filename).write_bytes(data); (tmp_path/filename).chmod(0o600)
    arguments = ['runtime', '--host', '127.0.0.1', '--port', '0',
        '--home', str(tmp_path/'home'), '--workspace', str(tmp_path/'work'),
        '--runtime-dir', str(tmp_path/'runtime'), '--evidence', str(tmp_path/'evidence.json'),
        '--profile-manifest', str(tmp_path/'manifest.json'),
        '--verification-keys', str(tmp_path/'verification.json'),
        '--tls-cert', str(tmp_path/'tls.pem'), '--tls-key', str(tmp_path/'tls.key'),
        '--model-provider-db', str(tmp_path/'model.db'), '--model-provider-key-file', str(tmp_path/'model.key'),
        '--approved-model-targets', str(tmp_path/'targets.json'), '--shutdown-drain-seconds', '1']
    return arguments, signing


def test_main_bad_web_config_does_not_acquire_owner_or_start(tmp_path, monkeypatch):
    arguments, _ = cli_files(tmp_path)
    (tmp_path/'evidence.json').write_text('{"profile":"aiops-web"}')
    monkeypatch.setattr(sys, 'argv', arguments)
    monkeypatch.setattr(entry, 'verifier', lambda *_: lambda: 'a'*64)
    monkeypatch.setenv('AIOPS_DSH_WEB_ENABLED', 'true')
    monkeypatch.setenv('AIOPS_DSH_WEB_HMAC_KEY_PATH', str(tmp_path/'sensitive-missing'))
    monkeypatch.setattr(entry, 'NativeRoot', SimpleNamespace(acquire=lambda *_: pytest.fail('Owner acquired')))
    monkeypatch.setattr(entry, '_run', lambda *_: pytest.fail('Runtime started'))
    with pytest.raises(SystemExit) as error: entry.main()
    assert str(error.value) == ERROR
    assert not (tmp_path/'runtime').exists() and not (tmp_path/'model.db').exists()


def test_closed_main_passes_no_web_objects_without_reading_hmac(tmp_path, monkeypatch):
    arguments, _ = cli_files(tmp_path)
    (tmp_path/'evidence.json').write_text('{"profile":"sdk-minimal"}')
    monkeypatch.setattr(sys, 'argv', arguments)
    monkeypatch.setattr(entry, 'verifier', lambda *_: lambda: 'a'*64)
    monkeypatch.delenv('AIOPS_DSH_WEB_ENABLED', raising=False)
    monkeypatch.setenv('AIOPS_DSH_WEB_HMAC_KEY_PATH', str(tmp_path/'sensitive-missing'))
    monkeypatch.setattr(assembly, 'AtomicGrantPublisher', lambda *_: pytest.fail('Publisher created'))
    closed = []
    monkeypatch.setattr(entry, 'NativeRoot', SimpleNamespace(acquire=lambda *_:
        SimpleNamespace(close=lambda: closed.append(True))))
    def run(*args):
        assert args[-2] == 'sdk-minimal'
        assert args[-1].host_access is None and args[-1].grants is None
        return 0
    monkeypatch.setattr(entry, '_run', run)
    assert entry.main() == 0 and closed == [True]
    assert not (tmp_path/'runtime').exists()


def test_actual_main_starts_sealed_host_with_signed_https_web_routes(tmp_path, monkeypatch):
    from aiops.contracts.dsh import canonical_json
    from apps.aiops_dsh_runtime.profile import record_installed
    source = os.environ.get('AIOPS_TEST_DSH_WEB_HOME')
    if not source: pytest.skip('Supply the accepted offline seven-package Web profile')
    home = tmp_path/'home'
    shutil.copytree(Path(source)/'profiles/aiops-web', home/'profiles/aiops-web')
    arguments, key = cli_files(tmp_path)
    snapshot = {'plugins': [], 'snapshot_digest': hashlib.sha256(canonical_json({'plugins': []})).hexdigest()}
    record_installed(home, snapshot, tmp_path/'evidence.json', tmp_path/'manifest.json', profile='aiops-web')
    hmac = tmp_path/'web-hmac.key'; hmac.write_bytes(b'w'*32); hmac.chmod(0o600)
    monkeypatch.setenv('AIOPS_DSH_WEB_ENABLED', 'true')
    monkeypatch.setenv('AIOPS_DSH_WEB_HMAC_KEY_PATH', str(hmac))
    monkeypatch.setattr(sys, 'argv', arguments)
    lifecycle = entry.RuntimeLifecycle
    observations, failures, endpoints = [], [], []
    class ControlledLifecycle(lifecycle):
        def _serve(self):
            worker = super()._serve()
            def consume():
                try:
                    server = self.server
                    assert server.web_router.runtime is self.service.adapter
                    publisher = server.web_grants.publish
                    assert publisher.grants_file == tmp_path/'runtime/native-history/web-access/grants.json'
                    assert json.loads(publisher.grants_file.read_text()) == {}
                    patch = (tmp_path/'runtime/native-history/history.patch.yml').read_text()
                    assert str(hmac) in patch and str(publisher.grants_file) in patch
                    context = ssl.create_default_context(cafile=str(tmp_path/'tls.pem'))
                    epoch = self.service.runtime_epoch
                    endpoint = server.web_router.runtime.web_route(runtime_epoch=epoch).endpoint
                    endpoints.append(endpoint)
                    def request(path, body=b'', *, headers=None, method='POST'):
                        connection = http.client.HTTPSConnection('127.0.0.1', server.server_port,
                            context=context, timeout=5)
                        try:
                            connection.request(method, path, body=body, headers=headers if headers is not None else
                                {**signed(key, method, path, body, epoch=epoch), 'Content-Type': 'application/json'})
                            assert connection.sock.version() in {'TLSv1.2', 'TLSv1.3'}
                            response = connection.getresponse()
                            return response.status, json.loads(response.read())
                        finally: connection.close()
                    grant = json.dumps({'actor': 'alice', 'rev': 1, 'validUntil': time.time()+15,
                                        'sessions': []}).encode()
                    prefix = '/internal/v1/dsh-web'
                    assert request(prefix+'/grants', grant, headers={'Content-Type': 'application/json'})[0] == 401
                    assert request(prefix+'/grants', grant) == (200, {'accepted': True})
                    assert json.loads(publisher.grants_file.read_text())['alice']['rev'] == 1
                    body = b'{"native_id":null}'
                    status, descriptor = request(prefix+'/route', body)
                    assert status == 200 and descriptor['runtime_epoch'] == epoch
                    mount = server.web_router.mount(descriptor)
                    assert request(mount, method='GET')[0] == 401
                    headers = signed(key, 'POST', prefix+'/route', body, epoch='old')
                    headers['Content-Type'] = 'application/json'
                    assert request(prefix+'/route', body, headers=headers)[0] == 409
                    observations.append({'tls': 'verified local CA', 'grants': 200, 'route': 200,
                        'unsigned': 401, 'mount_missing_principal': 401, 'old_epoch': 409,
                        'host_pid': endpoint.pid, 'host_origin': endpoint.origin,
                        'runtime_port': server.server_port, 'model_calls': 0, 'prompts': 0})
                except BaseException as error: failures.append(error)
                finally: self.request_stop()
            self.consumer = threading.Thread(target=consume)
            self.consumer.start()
            return worker
        def run(self):
            try: return super().run()
            finally:
                if hasattr(self, 'consumer'):
                    self.consumer.join(10); assert not self.consumer.is_alive()
    monkeypatch.setattr(entry, 'RuntimeLifecycle', ControlledLifecycle)
    assert entry.main() == 0
    assert not failures, failures
    assert len(observations) == 1
    for endpoint in endpoints:
        with pytest.raises(ProcessLookupError): os.kill(endpoint.pid, 0)
        address = endpoint.origin.removeprefix('http://').split(':')
        with socket.socket() as connection:
            connection.settimeout(1); assert connection.connect_ex((address[0], int(address[1]))) != 0
    (tmp_path/'assembly-evidence.json').write_text(json.dumps(observations, indent=2))
