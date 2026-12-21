"""Shared canonical and endpoint digests; no source proof authority."""
import hashlib
import json


def observation_digest(observed, proof=None):
    return digest(observed if proof is None else {"capabilities":observed,"observability_scope_proof":proof})


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def endpoint_digest(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode()).hexdigest()
