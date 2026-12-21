"""Deployment-owned, opt-in assembly for existing Gateway Web modules."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .chat_sessions import ChatSessions
from .dsh_runtime_client import DshRuntimeClient, DshRuntimeError
from .dsh_web_access import DshWebAccess
from .dsh_web_commands import DshWebCommands
from .dsh_web_commands_http import DshWebCommandsHTTP
from .dsh_web_entry import DshWebEntry
from .dsh_web_runtime import DshWebRuntime, WebRuntimeUnavailable


class WebConfigurationError(ValueError):
    def __init__(self):
        super().__init__('DSH Web configuration is missing or invalid')


@dataclass(frozen=True, repr=False)
class DshWebConfig:
    enabled: bool = False
    public_origin: str = ''
    hmac_key_path: str = ''
    runtime_url: str = ''
    key_id: str = ''
    signing_key_path: str = ''
    ca_path: str | None = None

    @classmethod
    def from_environ(cls, environ):
        flag = environ.get('AIOPS_DSH_WEB_ENABLED', 'false')
        if flag not in {'true', 'false'}:
            raise WebConfigurationError()
        if flag == 'false':
            return cls()
        origin = environ.get('AIOPS_DSH_WEB_PUBLIC_ORIGIN', '')
        try:
            parsed = urlsplit(origin)
            if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                    or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
                    or '%' in parsed.netloc or '\\' in parsed.netloc
                    or origin != parsed.scheme + '://' + parsed.netloc
                    or any(c.isspace() or ord(c) < 32 for c in origin)):
                raise ValueError('origin')
            parsed.port
            value = cls(True, origin, environ.get('AIOPS_DSH_WEB_HMAC_KEY_PATH', ''),
                environ.get('AIOPS_DSH_RUNTIME_URL', ''), environ.get('AIOPS_DSH_KEY_ID', ''),
                environ.get('AIOPS_DSH_SIGNING_KEY_PATH', ''), environ.get('AIOPS_DSH_CA_PATH') or None)
            if not all((value.hmac_key_path, value.runtime_url, value.key_id, value.signing_key_path)):
                raise ValueError('required')
            return value
        except (ValueError, TypeError):
            raise WebConfigurationError() from None


def assemble_dsh_web(config, *, database, identity, sessions, chat_factory, request_id_for,
                     clock=time.time, nonce=lambda: secrets.token_urlsafe(24)):
    """Build once at startup; construction validates local config without network."""
    if not config.enabled:
        return DshWebEntry(identity=identity, sessions=sessions)
    try:
        if Path(config.hmac_key_path).resolve() == Path(config.signing_key_path).resolve():
            raise ValueError('Web HMAC key must be separate from service signing key')
        with Path(config.hmac_key_path).open('rb') as source:
            hmac_key = source.read(4097)
        if not 32 <= len(hmac_key) <= 4096:
            raise ValueError('key')
        key = serialization.load_pem_private_key(Path(config.signing_key_path).read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError('signing key')
        runtime = DshRuntimeClient(config.runtime_url, config.key_id, key, ca_file=config.ca_path,
            clock=clock, nonce=nonce)
        web_runtime = DshWebRuntime(config.runtime_url, config.key_id, key, ca_file=config.ca_path,
            runtime_epoch=lambda: _runtime_epoch(runtime), clock=clock, nonce=nonce)
    except (OSError, ValueError, TypeError):
        raise WebConfigurationError() from None
    chat = chat_factory()
    chats = ChatSessions(database, clock=clock)
    access = DshWebAccess(identity=identity, sessions=sessions, database=database,
        clock=clock, nonce=nonce, key=hmac_key, origin=config.public_origin,
        runtime_epoch=web_runtime.runtime_epoch,
        readable_native=lambda session, chat_id, *, runtime_epoch: chat.readable_native(
            session, chat_id, request_id='dsh-web-grant', runtime_epoch=runtime_epoch),
        chats_for=lambda session: [item for item in (
            chats.list(session.actor.actor_id) + chats.list(session.actor.actor_id, filter='archived'))
            if item['engine'] == 'dsh'], publish_grant=web_runtime.publish_grant)
    commands = DshWebCommandsHTTP(identity_adapter=identity,
        commands=DshWebCommands(chat=chat, database=database, runtime=runtime, clock=clock),
        origin=config.public_origin, request_id_for=request_id_for)
    return DshWebEntry(identity=identity, sessions=sessions, access=access, commands=commands,
        runtime=web_runtime, enabled=True)


def _runtime_epoch(runtime):
    try:
        return runtime.health(require_ready=False)['runtime_epoch']
    except DshRuntimeError:
        raise WebRuntimeUnavailable() from None
