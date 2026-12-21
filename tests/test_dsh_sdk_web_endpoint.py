"""SDK endpoint public Interface never starts or retains a Host."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.sdk_adapter import DshSdkAdapter, DshRuntimeError
from apps.aiops_dsh_runtime.web_routing import WebRouteError
from test_dsh_sdk_adapter_lifecycle import Rig


@pytest.mark.parametrize('failure', [None, 'owner', 'origin'])
def test_endpoint_captured_only_from_ready_exact_host_and_invalid_after_close(tmp_path, failure):
    rig = Rig(tmp_path)
    rig.config = replace(rig.config, profile='aiops-web')
    process = SimpleNamespace(pid=4242, poll=lambda: None)
    observed = {'native_id': 'aiops-host-endpoint', 'pid': 4243 if failure == 'owner' else 4242,
                'origin': 'http://0.0.0.0:4321' if failure == 'origin' else 'http://127.0.0.1:4321'}
    queries = []
    class History:
        def prepare(self):
            path = rig.config.resolved_runtime_dir / 'endpoint.yml'
            path.write_text('[]')
            return path
        def query(self, client, sid, **options):
            queries.append((sid, options['kind']))
            return observed
        def close(self): pass
    def factory(**options):
        harness = rig.factory(**options)
        harness.client._proc = process
        return harness
    adapter = DshSdkAdapter(rig.config, harness_factory=factory, history_bridge=History(),
                            version_provider=lambda _: '0.2.1rc2')
    rig.adapters.append(adapter)
    try:
        with pytest.raises(WebRouteError):
            adapter.web_endpoint()
        assert rig.factory_calls == 0
        if failure:
            with pytest.raises((DshRuntimeError, ValueError)):
                adapter.start()
            with pytest.raises(WebRouteError):
                adapter.web_endpoint()
        else:
            adapter.start()
            endpoint = adapter.web_endpoint()
            assert (endpoint.origin, endpoint.pid, endpoint.lease_id) == ('http://127.0.0.1:4321', 4242, None)
            assert queries == [('aiops-host-endpoint', 'host_endpoint')]
            assert adapter.web_endpoint() == endpoint and rig.factory_calls == 1
            adapter.close()
            with pytest.raises(WebRouteError):
                adapter.web_endpoint()
            assert rig.factory_calls == 1 and not any('session' in event for event in rig.events)
    finally:
        rig.finish()


def test_parent_endpoint_waits_for_public_loader_settlement(tmp_path):
    script = tmp_path / 'endpoint-loader.mjs'
    script.write_text(r'''
import assert from 'node:assert/strict'
import { promises as fs } from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
const plugin = await import(pathToFileURL(process.argv[2]).href)
const deferred = () => {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return {promise, resolve, reject}
}
const original = {write: process.stdout.write, interval: globalThis.setInterval,
  clear: globalThis.clearInterval}
const results = []
for (const rejected of [false, true]) {
  const requestDir = path.join(process.argv[3], rejected ? 'rejected' : 'ready')
  await fs.mkdir(requestDir)
  const gate = deferred(), entered = deferred(), response = deferred()
  let poll, cleanup, reads = 0, settled = false, emitted = false
  globalThis.setInterval = callback => { poll = callback; return 1 }
  globalThis.clearInterval = () => {}
  process.stdout.write = raw => { emitted = true; response.resolve(JSON.parse(raw).params); return true }
  try {
    plugin.apply({
      get(name) {
        if (name === 'loader') return {await() { entered.resolve('loader'); return gate.promise }}
        if (name === 'webServer') return {getOrigin() {
          reads++; assert.equal(settled, true); return 'http://127.0.0.1:4321'
        }}
        throw Error('Unexpected service ' + name)
      },
      effect(callback) { cleanup = callback() },
    }, {requestDir})
    const requestId = '0123456789abcdef0123456789abcdef'
    await fs.writeFile(path.join(requestDir, 'request-' + requestId + '.json'),
      JSON.stringify({requestId, sessionId: 'aiops-host-endpoint', kind: 'host_endpoint'}))
    poll()
    assert.equal(await Promise.race([entered.promise, response.promise]), 'loader')
    assert.equal(emitted, false); assert.equal(reads, 0)
    if (rejected) gate.reject(Object.assign(Error('not ready'), {code: 'history_unavailable'}))
    else { settled = true; gate.resolve() }
    const result = await response.promise
    assert.equal(result.ok, !rejected)
    if (rejected) { assert.equal(result.code, 'history_unavailable'); assert.equal(reads, 0) }
    else { assert.equal(result.result.origin, 'http://127.0.0.1:4321');
      assert.equal(result.result.pid, process.pid); assert.equal(reads, 1) }
    results.push({rejected, reads, ok: result.ok})
  } finally {
    cleanup?.(); process.stdout.write = original.write
    globalThis.setInterval = original.interval; globalThis.clearInterval = original.clear
  }
}
process.stdout.write(JSON.stringify(results) + '\n')
''')
    completed = subprocess.run(['node', str(script), str(Path(
        'apps/aiops_dsh_runtime/native_history_query.js').resolve()), str(tmp_path)],
        capture_output=True, text=True, timeout=10)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == [
        {'rejected': False, 'reads': 1, 'ok': True},
        {'rejected': True, 'reads': 0, 'ok': False},
    ]
