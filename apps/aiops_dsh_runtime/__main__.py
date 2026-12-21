"""Process configuration, dependency assembly and HTTPS startup only."""
from __future__ import annotations

import argparse
from functools import partial
import json
import os
import secrets
import time
import uuid
from pathlib import Path
import ssl

from cryptography.hazmat.primitives.serialization import load_pem_public_key, load_pem_private_key
from aiops.security.request_signature import RequestVerifier
from .http import RuntimeHTTPServer
from .lifecycle import RuntimeLifecycle
from .lifecycle_operations import LifecycleOperations
from .lifecycle_budget import LifecyclePolicy
from .profile import verifier, selected_profile
from .sdk_adapter import DshRuntimeConfig
from .model_runtime import NativeModelRuntime
from .native_lifetime import NativeRoot
from .model_provider import ModelProviderConfiguration
from .model_provider_repository import ModelProviderRepository
from .model_provider_crypto import CredentialCipher, read_encryption_key
from .model_provider_targets import ApprovedModelTargets
from .model_provider_http import ModelProviderHTTPAdapter
from .model_proxy import HTTPConnectProxy
from .model_transport import ModelTransport
from .service import RuntimeService
from .input_delivery import ImageDeliveryReceipts
from .gateway_tool_callback import GatewayToolCallback
from .tool_gate import ToolCallGate
from .tool_proxy import ToolProxy
from .web_assembly import RuntimeWebConfig, WebConfigurationError, assemble_runtime_web
from .web_routing import RuntimeWebRouter


def main():
    parser = argparse.ArgumentParser(description="AIOps resident native dsh boundary")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8086)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--runtime-dir", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--profile-manifest", required=True, type=Path)
    parser.add_argument("--verification-keys", required=True, type=Path, help="JSON key ID to {public_key,role}")
    parser.add_argument("--tls-cert", required=True)
    parser.add_argument("--tls-key", required=True)
    parser.add_argument("--model-provider-db", required=True, type=Path)
    parser.add_argument("--model-provider-key-file", required=True, type=Path)
    parser.add_argument("--approved-model-targets", required=True, type=Path)
    parser.add_argument("--model-http-connect-proxy", type=Path,
                        help="Deployment-owned HTTP CONNECT proxy JSON; no implicit proxy")
    parser.add_argument("--shutdown-drain-seconds", type=float, default=15)
    parser.add_argument("--gateway-tool-url")
    parser.add_argument("--gateway-tool-ca")
    parser.add_argument("--gateway-tool-key-id")
    parser.add_argument("--gateway-tool-signing-key", type=Path)
    args = parser.parse_args()
    verify = verifier(args.home, args.evidence, args.profile_manifest)
    verify()
    profile = selected_profile(args.evidence)
    try:
        web_config = RuntimeWebConfig.from_environ(os.environ, profile=profile,
            separate_key_paths=(args.model_provider_key_file, args.tls_key, args.gateway_tool_signing_key))
        web = assemble_runtime_web(web_config, runtime_dir=args.runtime_dir)
    except WebConfigurationError as error:
        raise SystemExit(str(error)) from None
    entries = json.loads(args.verification_keys.read_text())
    keys = {key_id: load_pem_public_key(entry["public_key"].encode()) for key_id, entry in entries.items()}
    roles = {key_id: entry["role"] for key_id, entry in entries.items()}
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(args.tls_cert, args.tls_key)
    targets = ApprovedModelTargets(json.loads(args.approved_model_targets.read_text()))
    proxy = (HTTPConnectProxy.from_json(args.model_http_connect_proxy.read_text(), targets)
             if args.model_http_connect_proxy else None)
    operations, policy = LifecycleOperations(), LifecyclePolicy()
    native_root = NativeRoot.acquire(args.home)
    try:
        return _run(args, verify, keys, roles, tls, targets, proxy, operations, policy, native_root, profile, web)
    finally:
        native_root.close()  # Incomplete roots retain their owner FD.


def _run(args, verify, keys, roles, tls, targets, proxy, operations, policy, native_root, profile, web):
    owner = ModelProviderConfiguration(ModelProviderRepository(args.model_provider_db, operations=operations),
        CredentialCipher(read_encryption_key(args.model_provider_key_file), nonce_source=secrets.token_bytes),
        clock=time.time, revision_id=lambda: uuid.uuid4().hex,
        verification_nonce=lambda: secrets.token_urlsafe(24), operations=operations)
    owner.interrupt_verifications()
    tool_proxy_factory = None
    if all((args.gateway_tool_url, args.gateway_tool_ca, args.gateway_tool_key_id, args.gateway_tool_signing_key)):
        callback = GatewayToolCallback(args.gateway_tool_url, args.gateway_tool_key_id,
            load_pem_private_key(args.gateway_tool_signing_key.read_bytes(), password=None),
            ca_file=args.gateway_tool_ca, clock=time.time, nonce=lambda: secrets.token_hex(16), operations=operations)
        def tool_proxy_factory(identity):
            return ToolProxy(ToolCallGate(request_id_factory=lambda: uuid.uuid4().hex), callback,
                response_dir=args.runtime_dir / "executions" / identity["child_generation"] / "tool-responses",
                runtime_epoch=lambda: identity["runtime_epoch"], max_workers=2, operations=operations)
    runtime = NativeModelRuntime(DshRuntimeConfig(
        dsh_home=args.home, workspace=args.workspace, runtime_dir=args.runtime_dir,
        profile=profile,
        extra_patches=(Path(__file__).with_name("readonly.patch.yml"),),
    ), targets, transport_factory=partial(ModelTransport, proxy=proxy, operations=operations), tool_proxy_factory=tool_proxy_factory, operations=operations, native_root=native_root, web_access=web.host_access)
    service = RuntimeService(runtime, verify_profile=verify, model_provider=owner,
                             image_receipts=ImageDeliveryReceipts(args.model_provider_db, operations=operations),
                             operations=operations, policy=policy)
    management = ModelProviderHTTPAdapter(owner, management_guard=service.management_guard,
        start_management_task=service.start_management_task, probe=runtime.probe,
        activate=service.activate, deactivate=service.deactivate,
        runtime_state=service.runtime_state, approved_targets=targets, operations=operations, policy=policy)
    server = RuntimeHTTPServer((args.host, args.port), service, RequestVerifier(keys, permitted_roles={'gateway'}, roles=roles),
        tls_context=tls, model_provider=management, operations=operations, web_grants=web.grants,
        web_router=RuntimeWebRouter(runtime, runtime_epoch=lambda: service.runtime_epoch) if web.grants else None)
    return RuntimeLifecycle(service, server, drain_seconds=args.shutdown_drain_seconds, operations=operations).run()


if __name__ == "__main__":
    raise SystemExit(main())
