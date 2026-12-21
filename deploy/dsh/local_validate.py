"""Signed HTTPS acceptance against a real isolated runtime, no Gateway wrapper.

Uses only the shared pure protocol; the signing key stays on the host. Evidence
contains counts/statuses, never private keys, signatures, raw inputs or headers.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import secrets
import ssl
import subprocess
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.serialization import load_pem_private_key
from aiops.contracts.dsh import canonical_json, signature_payload


def run(config_path, output, container):
    config = json.loads(config_path.read_text())
    parsed = urlsplit(config['runtime_url'])
    key = load_pem_private_key(Path(config['signing_key_file']).read_bytes(), password=None)
    tls = ssl.create_default_context(cafile=config['ca_file'])
    commands = '/tmp/aiops-dsh-local-validation-env/container'
    evidence = []
    def record(name, passed, **detail):
        evidence.append({'check': name, 'passed': passed, **detail})
        output.write_text(json.dumps({'checks': evidence}, indent=2) + '\n')
        assert passed, name
    def execute(*args):
        return subprocess.check_output([commands, 'exec', container, *args], timeout=20)
    def count():
        return json.loads(execute('cat', '/data/model-requests.json'))['count']
    def control(name, enabled):
        code = 'from pathlib import Path; p=Path(' + repr('/data/control/' + name) + '); '
        code += 'p.touch()' if enabled else 'p.unlink(missing_ok=True)'
        execute('python', '-c', code)
    def request(method, path, value=None, *, epoch='', headers=None, signed=True, age=0):
        body = canonical_json(value) if value is not None else b''
        if headers is None:
            headers = {}
            if signed:
                timestamp, nonce = str(int(time.time()) - age), secrets.token_urlsafe(24)
                signature = key.sign(signature_payload(method, path, timestamp, nonce, epoch, body))
                headers = {'X-AIOps-Key-Id': config['key_id'], 'X-AIOps-Timestamp': timestamp,
                    'X-AIOps-Nonce': nonce, 'X-AIOps-Runtime-Epoch': epoch,
                    'X-AIOps-Signature': base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}
        connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, context=tls, timeout=20)
        try:
            connection.request(method, path, body=body, headers={**headers, 'Content-Type': 'application/json'})
            response = connection.getresponse()
            return response.status, json.load(response), headers
        finally:
            connection.close()
    status, health, _ = request('GET', '/internal/v1/health', signed=False)
    manifest = json.loads(Path(config['profile_manifest']).read_text())
    record('trusted HTTPS health matches prepared nonempty manifest', status == 200 and health['ready']
           and health['profile_digest'] == manifest['profile_digest'] and bool(manifest['admission_snapshot']['plugins']))
    epoch = health['runtime_epoch']
    root = '/internal/v1/sessions/runtime-container-evidence-' + secrets.token_hex(6)
    before = count()
    record('unsigned session read rejected', request('GET', root, signed=False)[0] == 401)
    status, view, headers = request('GET', root, epoch=epoch)
    record('unsubmitted exact native session', status == 200 and view['execution'] == 'not_started')
    record('nonce replay rejected', request('GET', root, epoch=epoch, headers=headers)[0] == 409)
    record('old epoch rejected', request('GET', root, epoch='old-epoch')[0] == 409)
    record('expired signature rejected', request('GET', root, epoch=epoch, age=31)[0] == 401)
    record('raw query signature bound', request('GET', root + '/history?limit=2', epoch=epoch, headers=headers)[0] == 401)
    fact = {'fact_id': 'container-read-fact', 'query_type': 'k8s.deployment_status.v1',
        'deployment_target_id': 'LOCAL_CONTAINER_FIXTURE', 'observed_at': datetime.now(timezone.utc).isoformat(),
        'binding_fingerprint': 'b' * 64, 'command_ref': 'LOCAL_DETERMINISTIC_RESOURCE_FIXTURE',
        'data': {'uid': 'fixture-uid', 'resource_version': '1', 'generation': 1, 'observed_generation': 1,
            'replicas': 1, 'updated_replicas': 1, 'ready_replicas': 1, 'available_replicas': 1,
            'unavailable_replicas': 0, 'conditions': []}}
    value = {'operation_id': 'container-start-' + secrets.token_hex(8), 'action': 'start',
        'content': 'LOCAL_CONTAINER_FIXTURE analyze the supplied facts', 'facts': [fact],
        'expected_cursor': None, 'runtime_epoch': epoch, 'profile_digest': health['profile_digest']}
    status, receipt, _ = request('POST', root + '/inputs', value, epoch=epoch)
    record('real native inbox admitted', status == 202 and receipt['accepted'])
    status, duplicate, _ = request('POST', root + '/inputs', value, epoch=epoch)
    record('accepted operation has stable receipt without replay', status == 200 and duplicate == receipt)
    record('operation body conflict rejected', request('POST', root + '/inputs', {**value, 'content': 'different'}, epoch=epoch)[0] == 409)
    def terminal():
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            status, observed, _ = request('GET', root, epoch=epoch)
            if status == 200 and observed['execution'] in {'completed', 'failed', 'interrupted'}:
                return observed
            time.sleep(0.05)
        raise AssertionError('native turn did not terminate')
    view = terminal()
    record('completed result has trusted fact reference', view['execution'] == 'completed'
           and view['result']['fact_refs'] == ['container-read-fact'])
    status, history, _ = request('GET', root + '/history?limit=2', epoch=epoch)
    record('exact native history page bounded', status == 200 and len(history['events']) == 2 and history['has_more'])
    _, history, _ = request('GET', root + '/history?limit=100', epoch=epoch)
    seq = next(item['seq'] for item in history['events'] if item['type'] == 'answer')
    status, trace, _ = request('GET', root + '/trace?event_seq=' + str(seq), epoch=epoch)
    record('trace projects exact requested event', status == 200 and trace['nodes'][0]['seq'] == seq)
    record('history and retries add only one model request', count() == before + 1, before=before, after=count())
    # A real SDK admission is performed; only the acknowledgement is lost.
    control('hold-model', True)
    control('lose-ack-once', True)
    follow = {**value, 'action': 'continue', 'operation_id': 'container-uncertain-' + secrets.token_hex(8),
              'facts': [], 'expected_cursor': view['cursor']}
    try:
        status, uncertain, _ = request('POST', root + '/inputs', follow, epoch=epoch)
        record('actual native admission with lost acknowledgement is uncertain', status == 504
               and uncertain['error']['code'] == 'dispatch_uncertain')
        _, unknown, _ = request('GET', root, epoch=epoch)
        record('uncertain continuation hides previous answer', unknown['execution'] == 'unknown' and 'result' not in unknown)
        record('uncertain key never replays', request('POST', root + '/inputs', follow, epoch=epoch)[0] == 504)
        status, busy, _ = request('POST', root + '/inputs', {**follow, 'operation_id': 'blocked-new-operation'}, epoch=epoch)
        record('uncertain continuation keeps global slot', status == 429 and busy['error']['code'] == 'runtime_busy')
        record('lost-ack native input reached model only once', count() == before + 2, after=count())
    finally:
        control('hold-model', False)
        control('lose-ack-once', False)
    finished = terminal()
    record('only exact new terminal native input releases uncertainty', finished['execution'] == 'completed')
    record('uncertain receipt remains uncertain after observation', request('POST', root + '/inputs', follow, epoch=epoch)[0] == 504)
    record('all actual model requests have no tools', all(not item['tool_names']
           for item in json.loads(execute('cat', '/data/model-requests.json'))['requests']))
    return len(evidence)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--container', choices=['aiops-dsh-plugin'], default='aiops-dsh-plugin')
    args = parser.parse_args()
    print('passed checks:', run(args.config, args.output, args.container))
