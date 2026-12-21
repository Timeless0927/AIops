"""Task acceptance: native installed Host load, without any model input."""
from pathlib import Path
import json

from apps.aiops_dsh_runtime.sdk_adapter import DshSdkAdapter, DshRuntimeConfig
from apps.aiops_dsh_runtime.profile import verifier


root = Path('/data')
verify = verifier(root / 'dsh', root / 'profile-evidence.json', root / 'gateway-profile.json')
digest = verify()
counter = root / 'model-requests.json'
before = counter.read_bytes()
runtime = DshSdkAdapter(DshRuntimeConfig(
    dsh_home=root / 'dsh', workspace=root / 'work', runtime_dir=root / 'load-probe',
    tmp_dir=Path('/tmp/load-probe'), base_url='http://127.0.0.1:18080', api_key='synthetic-only',
    extra_patches=(Path('/app/apps/aiops_dsh_runtime/readonly.patch.yml'),),
))
try:
    runtime.start()
    marker = 'AIOPS_ADMISSION_FIXTURE_LOADED name=dsh-aiops-admission-fixture version=0.0.1'
    # The pinned SDK exposes no public stderr diagnostic API. Confined to this
    # integration probe; never return raw diagnostics through runtime HTTP.
    assert any(marker in line for line in runtime._harness.client._stderr_lines)
    assert counter.read_bytes() == before
    (root / 'load-check.json').write_text(json.dumps({
        'profile_digest': digest, 'marker': marker, 'loaded': True,
        'model_count_before': json.loads(before)['count'],
        'model_count_after': json.loads(counter.read_bytes())['count'],
        'no_prompt': True, 'runtime': '0.2.1rc2', 'platform': 'linux-amd64',
    }, indent=2) + '\n')
finally:
    runtime.close()
