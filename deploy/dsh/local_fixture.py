"""Credential-free local model plus real HTTPS runtime for integration acceptance.

Run inside the task's network-none container. Gateway signing private key lives
outside that container. This fixture never connects to a business system.
"""
from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import ssl
import threading
import time

from cryptography.hazmat.primitives.serialization import load_pem_public_key
from aiops.contracts.dsh import canonical_json
from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.aiops_dsh_runtime.profile import prepare, verifier
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter
from apps.aiops_dsh_runtime.service import RuntimeService


def model_server(root):
    record = root / 'model-requests.json'
    requests = json.loads(record.read_text())['requests'] if record.exists() else []
    record.write_bytes(canonical_json({'count': len(requests), 'requests': requests}))
    control = root / 'control'
    control.mkdir(exist_ok=True)
    lock = threading.Lock()
    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def do_GET(self):
            self.send_error(404)
        def do_POST(self):
            if self.path != '/v1/messages':
                self.send_error(404)
                return
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            with lock:
                requests.append({'method': self.path, 'tool_names': [x['name'] for x in payload.get('tools', [])]})
                record.write_bytes(canonical_json({'count': len(requests), 'requests': requests}))
            # File-only fault controls in this acceptance fixture, never HTTP routes.
            deadline = time.monotonic() + 120
            while (control / 'hold-model').exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Connection', 'close')
            self.end_headers()
            def event(name, body):
                self.wfile.write((f'event: {name}\ndata: ' + json.dumps(body) + '\n\n').encode())
                self.wfile.flush()
            event('message_start', {'type': 'message_start', 'message': {'id': 'local-fixture', 'type': 'message',
                'role': 'assistant', 'content': [], 'model': payload['model'], 'stop_reason': None,
                'stop_sequence': None, 'usage': {'input_tokens': 10, 'output_tokens': 0}}})
            event('content_block_start', {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}})
            event('content_block_delta', {'type': 'content_block_delta', 'index': 0, 'delta': {
                'type': 'text_delta', 'text': 'LOCAL_DETERMINISTIC_FIXTURE：已分析 Gateway 提供的 Deployment 状态。这是本地模型替身；再次读取需要用户确认。'}})
            event('content_block_stop', {'type': 'content_block_stop', 'index': 0})
            event('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn', 'stop_sequence': None}, 'usage': {'output_tokens': 10}})
            event('message_stop', {'type': 'message_stop'})
            self.close_connection = True
    server = ThreadingHTTPServer(('127.0.0.1', 18080), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def isolation_evidence(root, adapter):
    pid = adapter._harness.client._proc.pid  # Adapter integration evidence only.
    environment = dict(item.split('=', 1) for item in Path(f'/proc/{pid}/environ').read_text().split('\0') if '=' in item)
    forbidden = ['AIOPS_GATEWAY_TOKEN', 'KUBECONFIG', 'CONNECTOR_TOKEN', 'HTTP_PROXY', 'AWS_SECRET_ACCESS_KEY']
    denied = []
    for host, port in [('10.96.0.1', 443), ('169.254.169.254', 80), ('192.168.5.2', 8080), ('1.1.1.1', 443)]:
        connection = socket.socket()
        connection.settimeout(0.5)
        try:
            connection.connect((host, port))
            denied.append({'host': host, 'port': port, 'denied': False})
        except OSError as exc:
            denied.append({'host': host, 'port': port, 'denied': True, 'errno': exc.errno})
        finally:
            connection.close()
    report = {'native_pid': pid, 'native_environment_names': sorted(environment),
              'forbidden_present': [name for name in forbidden if name in environment],
              'model_key_is_synthetic': environment.get('DEEPSEEK_API_KEY') == 'synthetic-local-fixture-only',
              'same_network_namespace': os.readlink(f'/proc/{pid}/ns/net') == os.readlink('/proc/self/ns/net'),
              'network_probes': denied}
    (root / 'isolation.json').write_bytes(canonical_json(report))
    if report['forbidden_present'] or not all(p['denied'] for p in denied):
        raise RuntimeError('Container isolation validation failed')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path('/data'))
    parser.add_argument('--prepare', action='store_true')
    args = parser.parse_args()
    root = args.root
    root.mkdir(exist_ok=True)
    (root / 'work').mkdir(exist_ok=True)
    evidence, manifest = root / 'profile-evidence.json', root / 'gateway-profile.json'
    if args.prepare:
        snapshot = {'plugins': [], 'snapshot_digest': hashlib.sha256(canonical_json({'plugins': []})).hexdigest()}
        prepare(root / 'dsh', snapshot, evidence, manifest)
    model = model_server(root)
    keys = {kid: load_pem_public_key(pem.encode()) for kid, pem in json.loads(Path('/public/verification-keys.json').read_text()).items()}
    class AcceptanceAdapter(DshSdkAdapter):
        def dispatch(self, *args, **kwargs):
            receipt = super().dispatch(*args, **kwargs)
            fault = root / 'control/lose-ack-once'
            if fault.exists():
                fault.unlink()
                raise TimeoutError('Task fixture: native inbox ack lost after real submission')
            return receipt
    adapter = AcceptanceAdapter(DshRuntimeConfig(dsh_home=root / 'dsh', workspace=root / 'work',
        runtime_dir=root / 'runtime', tmp_dir=Path('/tmp/dsh'), base_url='http://127.0.0.1:18080',
        api_key='synthetic-local-fixture-only', extra_patches=(Path('/app/apps/aiops_dsh_runtime/readonly.patch.yml'),)))
    service = RuntimeService(adapter, verify_profile=verifier(root / 'dsh', evidence, manifest))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain('/public/certificate.pem', '/public/server-key.pem')
    try:
        service.start()
        isolation_evidence(root, adapter)
        with RuntimeHTTPServer(('0.0.0.0', 8086), service, RequestVerifier(keys, permitted_roles={'gateway'}), tls_context=tls) as server:
            (root / 'ready.json').write_bytes(canonical_json(service.health()))
            server.serve_forever(poll_interval=0.2)
    finally:
        service.close()
        model.shutdown()
        model.server_close()


if __name__ == '__main__':
    main()
