"""Read-only routes to existing Host owners; never create or retain execution."""
from __future__ import annotations

from copy import copy
from dataclasses import dataclass
import ipaddress
import json
import re
from urllib.parse import quote, unquote, urlsplit

from apps.dsh_web_transport import DshWebTransport


class WebRouteError(RuntimeError):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


@dataclass(frozen=True)
class HostWebEndpoint:
    origin: str
    pid: int
    lease_id: str | None

    def __post_init__(self):
        parsed = urlsplit(self.origin)
        if (parsed.scheme != 'http' or not parsed.hostname
                or not ipaddress.ip_address(parsed.hostname).is_loopback
                or parsed.port is None or not 0 < parsed.port < 65536
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
                or type(self.pid) is not int or self.pid <= 0):
            raise ValueError('Invalid bound Host endpoint')


@dataclass(frozen=True)
class HostWebRoute:
    runtime_epoch: str
    native_id: str | None
    child_generation: str
    owner_kind: str
    endpoint: HostWebEndpoint

    def descriptor(self):
        # Endpoints and PIDs remain inside the runtime; they are never routing input.
        return {key: getattr(self, key) for key in
                ('runtime_epoch', 'native_id', 'child_generation', 'owner_kind')}


class RuntimeWebRouter:
    """Signed HTTP Adapter over the public runtime route observation Interface.

    Assembly supplies the existing lifecycle owner and its epoch, optionally the
    existing Host admission headers. Production assembly deliberately omits it.
    """
    prefix = '/internal/v1/dsh-web'

    def __init__(self, runtime, *, runtime_epoch, request_headers=None):
        self.runtime, self.runtime_epoch = runtime, runtime_epoch
        self.request_headers = request_headers

    def handle(self, handler, body, *, trusted_headers, runtime_epoch):
        path = handler.path
        epoch = runtime_epoch
        if self.runtime_epoch() != epoch:
            raise WebRouteError(409, 'web_route_stale')
        if path == self.prefix + '/route':
            if handler.command != 'POST' or handler.headers.get_content_type() != 'application/json':
                raise ValueError('Invalid route resolution')
            value = json.loads(body, object_pairs_hook=_unique_object)
            if not isinstance(value, dict) or set(value) != {'native_id'}:
                raise ValueError('Invalid route scope')
            route = self.runtime.web_route(runtime_epoch=epoch, native_id=_sid(value['native_id']))
            handler._respond(200, route.descriptor())
            return
        match = re.fullmatch(re.escape(self.prefix) + r'/routes/(shell|session/([^/]+))/([^/]+)(/dsh/.*)', path)
        if match is None:
            raise WebRouteError(404, 'web_route_not_found')
        native_id = _sid(unquote(match[2], errors='strict')) if match[2] is not None else None
        generation = unquote(match[3], errors='strict')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', generation):
            raise ValueError('Invalid child generation')
        route = self.runtime.web_route(runtime_epoch=epoch, native_id=native_id, child_generation=generation)

        def current():
            if self.runtime_epoch() != epoch:
                return False
            try:
                return self.runtime.web_route(runtime_epoch=epoch, native_id=native_id,
                    child_generation=generation) == route
            except (WebRouteError, RuntimeError):
                return False

        # The final hop is same-origin with the bound Host, not the Runtime.
        # Principal proofs still bind the unchanged Host path/query and body.
        transport = DshWebTransport(route.endpoint.origin, request_headers=self.request_headers)
        if not current():
            raise WebRouteError(409, 'web_route_stale')
        transport.forward(_MountedRequest(handler, match[4], route.endpoint.origin), body,
            trusted_headers=trusted_headers, is_current=current)

    @classmethod
    def mount(cls, descriptor):
        native_id = descriptor['native_id']
        scope = 'shell' if native_id is None else 'session/' + quote(_sid(native_id), safe='')
        return f"{cls.prefix}/routes/{scope}/{quote(descriptor['child_generation'], safe='')}/dsh/"


def _sid(value):
    if value is not None and (not isinstance(value, str) or not value.strip()
            or len(value) > 200 or any(c in value for c in '/\\')
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError('Invalid native Session ID')
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate route field')
        result[key] = value
    return result


class _MountedRequest:
    def __init__(self, handler, path, origin):
        self._handler, self.path = handler, path
        self.headers = copy(handler.headers)
        # HTTPMessage deletion removes every case-insensitive occurrence.
        del self.headers['Origin']
        self.headers['Origin'] = origin

    def __getattr__(self, name):
        return getattr(self._handler, name)

    @property
    def close_connection(self):
        return self._handler.close_connection

    @close_connection.setter
    def close_connection(self, value):
        self._handler.close_connection = value
