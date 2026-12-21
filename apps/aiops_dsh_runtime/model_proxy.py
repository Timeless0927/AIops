"""Deployment-owned HTTP CONNECT policy and bounded, credential-free handshake.

Part of ModelTransport: the trusted proxy owns target DNS and remote egress.
There is deliberately no environment lookup, proxy authentication or fallback.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import re
from urllib.parse import urlsplit

from aiops.contracts.dsh_model_provider import ModelProviderError
from .model_provider_targets import ApprovedModelTargets


@dataclass(frozen=True, init=False, repr=False)
class HTTPConnectProxy:
    """Strict deployment config; only one approved external HTTPS target routes.

    proxy_url is HTTP with an explicit numeric IP and port, without credentials.
    Target DNS is delegated to this explicitly trusted deployment boundary;
    local IP validation cannot attest the tunnel's actual remote peer.
    """

    address: ipaddress.IPv4Address | ipaddress.IPv6Address
    port: int
    _target: ApprovedModelTargets

    @classmethod
    def from_json(cls, text: str, approved_targets: ApprovedModelTargets):
        """Reject ambiguous duplicate configuration fields as well as bad JSON."""
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError
                result[key] = value
            return result

        try:
            return cls(json.loads(text, object_pairs_hook=unique), approved_targets)
        except (ValueError, TypeError, RecursionError):
            raise ValueError('Invalid HTTP CONNECT proxy configuration') from None

    def __init__(self, config: dict, approved_targets: ApprovedModelTargets) -> None:
        try:
            if (not isinstance(config, dict)
                    or set(config) != {'proxy_url', 'target_endpoint'}
                    or any(not isinstance(value, str) for value in config.values())):
                raise ValueError
            proxy = config['proxy_url']
            url = urlsplit(proxy)
            address = ipaddress.ip_address(url.hostname)
            if (url.scheme != 'http' or url.username is not None or url.password is not None
                    or re.fullmatch(r'(?:\[[0-9A-Fa-f:.]+\]|[0-9.]+):[0-9]{1,5}', url.netloc) is None
                    or url.path or '?' in proxy or '#' in proxy or '%' in proxy
                    or any(ord(c) <= 32 or ord(c) >= 127 for c in proxy)
                    or url.port is None or not 1 <= url.port <= 65535
                    or address.is_unspecified or address.is_multicast):
                raise ValueError
            endpoint = config['target_endpoint']
            approved_targets.require_allowed(endpoint, 'external')
            _require_external_host(urlsplit(endpoint).hostname)
            target = ApprovedModelTargets([{'endpoint': endpoint, 'endpoint_scope': 'external',
                                             'protocol': 'openai-completions'}])
        except (ValueError, TypeError, UnicodeError, ModelProviderError):
            raise ValueError('Invalid HTTP CONNECT proxy configuration') from None
        object.__setattr__(self, 'address', address)
        object.__setattr__(self, 'port', url.port)
        object.__setattr__(self, '_target', target)

    def applies_to(self, endpoint: str, scope: str) -> bool:
        try:
            self._target.require_allowed(endpoint, scope)
            return True
        except ModelProviderError:
            return False

    def tunnel(self, sock, host: str, port: int, remaining) -> None:
        """Use the parent's registered socket and cumulative deadline unchanged."""
        authority = f'[{host}]:{port}' if ':' in host else f'{host}:{port}'
        sock.settimeout(remaining())
        sock.sendall(f'CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n'.encode('ascii'))
        # Read exactly through the header terminator, never buffering TLS bytes.
        # Neither status reason nor proxy headers are exposed in exceptions.
        total = 0

        def line(limit):
            nonlocal total
            value = bytearray()
            while not value.endswith(b'\r\n'):
                sock.settimeout(remaining())
                part = sock.recv(1)
                total += len(part)
                if not part or total > 8192 or len(value) + len(part) > limit:
                    raise ValueError('Invalid HTTP CONNECT response')
                value.extend(part)
            return bytes(value[:-2])

        status = line(1024)
        if re.fullmatch(rb'HTTP/1\.[01] 200(?: [\x20-\x7e]*)?', status) is None:
            raise ValueError('HTTP CONNECT failed')
        names = []
        for _ in range(33):
            header = line(2048)
            if not header:
                remaining()
                return
            if len(names) == 32:
                break
            name, separator, value = header.partition(b':')
            if (not separator or re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) is None
                    or re.fullmatch(rb'[\t\x20-\x7e]*', value) is None):
                break
            name = name.lower()
            if name == b'transfer-encoding' or (name == b'content-length'
                    and (name in names or value.strip() != b'0')):
                break
            names.append(name)
        raise ValueError('Invalid HTTP CONNECT response')


def _require_external_host(host: str) -> None:
    """Reject evident internal destinations; proxy policy owns DNS answers."""
    host = host.encode('idna').decode('ascii').lower().rstrip('.')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split('.')
        if (len(labels) < 2 or labels[-1].isdigit()
                or host.endswith(('.svc', '.cluster.local', '.local', '.localhost', '.localdomain',
                                  '.internal', '.home.arpa'))
                or any(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part) is None
                       for part in labels)):
            raise ValueError('External proxy target required')
    else:
        if not address.is_global or address.is_multicast or '%' in host:
            raise ValueError('External proxy target required')
