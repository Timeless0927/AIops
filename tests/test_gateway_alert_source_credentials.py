"""Dedicated source credentials, explicit modes and pinned generations."""
import hashlib
import json

import pytest

from aiops.contracts.alert_sources import AlertSourceError
from apps.aiops_k8s_gateway.alert_source_credentials import AlertSourceCredentials
from test_gateway_alert_sources import source_scene, configure, body


def test_source_a_credential_cannot_authenticate_source_b(tmp_path):
    s = source_scene(tmp_path)
    configure(s)
    configure(s, "b")
    with pytest.raises(AlertSourceError):
        s.sources.authenticate("b", body(), {"Authorization": "Bearer " + s.secrets["a1"].decode()}, "cross-source")
    with pytest.raises(AlertSourceError):
        s.credentials.resolve("b", "a1", "bearer")
    # Bearer source does not fall back to a valid body HMAC.
    import hmac
    signature = hmac.new(s.secrets["a1"], body(), hashlib.sha256).hexdigest()
    with pytest.raises(AlertSourceError):
        s.sources.authenticate("a", body(), {"X-Signature": signature}, "no-fallback")


def test_duplicate_underlying_credential_and_generation_drift_fail_closed(tmp_path):
    s = source_scene(tmp_path)
    duplicate = {**s.entries[0], "ref": "other", "source_id": "b", "generation": "b2"}
    with pytest.raises(AlertSourceError, match="unique"):
        AlertSourceCredentials([s.entries[0], duplicate])
    configure(s)
    with open(s.entries[0]["secret_file"], "wb") as stream:
        stream.write(b"changed-actual-secret")
    with pytest.raises(AlertSourceError, match="drift"):
        s.credentials.resolve("a", "a1", "bearer")
    # A restarted adapter also rejects the same generation's changed bytes.
    with pytest.raises(AlertSourceError, match="drift"):
        AlertSourceCredentials.from_file(s.manifest).resolve("a", "a1", "bearer")


def test_missing_mapping_and_invalid_trusted_manifest_fail_closed(tmp_path):
    with pytest.raises(AlertSourceError):
        AlertSourceCredentials.from_file(None).resolve("a", "a1", "bearer")
    path = tmp_path / "refs.json"
    for value in ({"secret": "unstructured"}, [dict(ref="a1", source_id="a")]):
        path.write_text(json.dumps(value))
        with pytest.raises(AlertSourceError):
            AlertSourceCredentials.from_file(path)
