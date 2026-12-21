"""Gateway client for the signed runtime Web route/bytes contract.

Only runtime descriptors choose an owner. No runtime implementation imports or
browser-supplied endpoint, epoch, generation, PID or port enter this client.
"""
from __future__ import annotations

import base64
import json
import re
import secrets
import ssl
import time
from urllib import error, request
from urllib.parse import quote, urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import canonical_json, signature_payload
from apps.dsh_web_transport import DshWebTransport


class WebRuntimeUnavailable(ValueError):
    def __init__(self, code='web_route_unavailable'):
        self.code = code
        super().__init__(code)


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DshWebRuntime:
    prefix = '/internal/v1/dsh-web'

    def __init__(self, base_url, key_id, signing_key, *, runtime_epoch, ca_file=None,
                 clock=time.time, nonce=lambda: secrets.token_urlsafe(24), timeout=10, opener=None):
        parsed = urlsplit(base_url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in {'', '/'} or parsed.query or parsed.fragment
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', key_id)
                or not isinstance(signing_key, Ed25519PrivateKey)):
            raise ValueError('Invalid Web runtime transport configuration')
        self.base_url, self.key_id, self.key = base_url.rstrip('/'), key_id, signing_key
        self.runtime_epoch, self.clock, self.nonce = runtime_epoch, clock, nonce
        self.timeout = timeout
        self.tls_context = ssl.create_default_context(cafile=ca_file)
        self.opener = opener or request.build_opener(request.ProxyHandler({}), _NoRedirect(),
            request.HTTPSHandler(context=self.tls_context))

    def resolve(self, native_id):
        native_id = native_scope(native_id)
        epoch = self.runtime_epoch()
        value = self._post(self.prefix + '/route', {'native_id': native_id},
            epoch=epoch)
        if (not isinstance(value, dict)
                or set(value) != {'runtime_epoch', 'native_id', 'child_generation', 'owner_kind'}
                or value['runtime_epoch'] != epoch or value['native_id'] != native_id
                or value['owner_kind'] not in {'history', 'input'}
                or (native_id is None and value['owner_kind'] != 'history')
                or not isinstance(value['child_generation'], str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', value['child_generation'])):
            raise WebRuntimeUnavailable('invalid_web_route')
        return value

    def publish_grant(self, grant, *, runtime_epoch):
        # Requires RuntimeHTTPServer(web_grants=...). The owning runtime must
        # publish atomically to all Hosts' shared file. Accepted is publication,
        # not proof that a Host consumed it; this does not imply assembly.
        answer = self._post(self.prefix + '/grants', grant, epoch=runtime_epoch)
        if answer != {'accepted': True}:
            raise WebRuntimeUnavailable('invalid_web_grant_response')

    def signature_headers(self, method, path, body, epoch):
        timestamp, nonce = str(int(self.clock())), self.nonce()
        signature = self.key.sign(signature_payload(method, path, timestamp, nonce, epoch, body))
        return {'X-AIOps-Key-Id': self.key_id, 'X-AIOps-Timestamp': timestamp,
            'X-AIOps-Nonce': nonce, 'X-AIOps-Runtime-Epoch': epoch,
            'X-AIOps-Signature': base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}

    def _post(self, path, value, *, epoch):
        body = canonical_json(value)
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json',
            **self.signature_headers('POST', path, body, epoch)}
        outbound = request.Request(self.base_url + path, data=body, headers=headers, method='POST')
        try:
            with self.opener.open(outbound, timeout=self.timeout) as response:
                raw = response.read(65537)
                if response.status != 200 or len(raw) > 65536:
                    raise WebRuntimeUnavailable()
                return json.loads(raw, object_pairs_hook=_unique)
        except error.HTTPError as exc:
            exc.close()
            raise WebRuntimeUnavailable('web_route_stale' if exc.code == 409 else 'web_route_unavailable') from None
        except (OSError, ValueError, TypeError) as exc:
            if isinstance(exc, WebRuntimeUnavailable):
                raise
            raise WebRuntimeUnavailable() from None

    @classmethod
    def mount(cls, descriptor):
        native_id = native_scope(descriptor['native_id'])
        scope = 'shell' if native_id is None else 'session/' + quote(native_id, safe='')
        return cls.prefix + '/routes/' + scope + '/' + descriptor['child_generation'] + '/dsh/'

    def forward(self, handler, body, *, descriptor, path, principal_headers, is_current,
                content_current=None):
        mount = self.mount(descriptor)
        internal_path = mount + path[len('/dsh/'):]
        carrier = DshWebTransport(self.base_url, tls_context=self.tls_context,
            timeout=self.timeout, request_headers=lambda method, raw_path, raw_body:
                {'Origin': self.base_url, **self.signature_headers(
                    method, raw_path, raw_body, descriptor['runtime_epoch'])})
        # The carrier's documented /dsh/ -> / mapping carries the signed internal
        # mount. It never receives a browser-selected upstream or decodes RPC.
        carrier.forward(_RoutedRequest(handler, '/dsh' + internal_path, mount), body,
            trusted_headers=principal_headers, is_current=is_current, content_current=content_current)


class _RoutedRequest:
    def __init__(self, handler, path, mount):
        self.handler, self.path, self.mount = handler, path, mount

    def __getattr__(self, key):
        return getattr(self.handler, key)

    def send_header(self, key, value):
        if key.lower() == 'location':
            # Undo only our carrier's internal mount prefix, never publish it.
            prefix = '/dsh' + self.mount
            if value.startswith(prefix):
                value = '/dsh/' + value[len(prefix):]
            elif value.startswith('/dsh/dsh/'):
                value = value[len('/dsh'):]
            else:
                value = '/dsh/'
        self.handler.send_header(key, value)

    @property
    def close_connection(self):
        return self.handler.close_connection

    @close_connection.setter
    def close_connection(self, value):
        self.handler.close_connection = value


def native_scope(value):
    if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 200
            or any(c in value for c in '/\\') or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError('Invalid native Session scope')
    return value


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate response field')
        value[key] = item
    return value
