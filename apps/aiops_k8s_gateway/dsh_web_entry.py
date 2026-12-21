"""Optional platform-authenticated original DSH Web entry, closed by default."""
from __future__ import annotations

import json
from pathlib import Path
import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from .dsh_web_access import WebAccessDenied
from .dsh_web_commands_http import unique
from .dsh_web_runtime import WebRuntimeUnavailable, native_scope


class DshWebEntry:
    def __init__(self, *, identity, sessions, access=None, commands=None, runtime=None,
                 enabled=False):
        self.identity, self.sessions, self.enabled = identity, sessions, enabled
        self.access, self.commands, self.runtime = access, commands, runtime

    def dispatch(self, handler, route_path):
        # Use the raw handler target: main dispatchers may pass path without query.
        parsed = urlsplit(handler.path)
        path = parsed.path
        if path in {'/login', '/login/app.js', '/login/style.css', '/login/image-delivery.js'}:
            if handler.command == 'GET' and not parsed.query:
                self._login_asset(handler, path)
            else:
                self._error(handler, 405, 'method_not_allowed')
            return True
        status_path = path.startswith('/api/v1/dsh-web/')
        if path != '/dsh' and not path.startswith('/dsh/') and not status_path:
            return False
        session, source = self.identity.request_session(handler)
        if session is None or source != 'cookie':
            if handler.command == 'GET' and not status_path and path != '/dsh/image-delivery/access':
                self._redirect(handler, '/login#image-delivery' if path == '/dsh/image-delivery' else '/login')
            else:
                self._error(handler, 401, 'unauthorized')
            return True
        if not self._allowed(session):
            self._error(handler, 403, 'remote-access/denied')
            return True
        if path in {'/dsh/image-delivery', '/dsh/image-delivery/access'}:
            # Platform status must remain reachable with no readable native SID.
            if handler.command != 'GET':
                self._error(handler, 405, 'method_not_allowed')
            elif (parsed.query or parsed.fragment or '?' in handler.path or '#' in handler.path
                    or handler.headers.get('Transfer-Encoding')
                    or handler.headers.get_all('Content-Length', []) not in ([], ['0'])):
                self._error(handler, 400, 'invalid_request')
            elif path.endswith('/access'):
                handler.write_json(200, {'actor_id': session.actor.actor_id},
                    headers={'Cache-Control': 'no-store'})
            else:
                self._login_asset(handler, path)
            return True
        if self.access is None or self.runtime is None or self.commands is None:
            self._error(handler, 503, 'web_route_unavailable')
            return True
        try:
            if status_path:
                if not self.commands.dispatch(handler, handler.path):
                    self._error(handler, 404, 'not_found')
                return True
            if path == '/dsh':
                if handler.command != 'GET' or parsed.query:
                    raise WebAccessDenied()
                self._redirect(handler, '/dsh/')
                return True
            if self.commands.dispatch(handler, handler.path):
                return True  # No native write is ever forwarded.
            native_id, mount_path = self._scope(handler.path)
            body = self._body(handler)
            mounted = _MountedRequest(handler, mount_path)
            session, clean_path, grant = self.access.authorize(mounted, body)
            if native_id is not None:
                if native_id not in {item['nativeId'] for item in grant['sessions']}:
                    raise WebAccessDenied()
                if handler.command == 'POST':
                    request = json.loads(body, object_pairs_hook=unique)['payload']['args']['request']
                    endpoint = urlsplit(clean_path).path.removeprefix('/dsh/api/')
                    target = request['address']['sessionId'] if endpoint == 'session/page' else request['sessionId']
                    if endpoint not in {'session/page', 'session/projections'} or target != native_id:
                        raise WebAccessDenied()
            elif handler.command == 'POST' and urlsplit(clean_path).path in {
                    '/dsh/api/session/page', '/dsh/api/session/projections'}:
                raise WebAccessDenied()  # Session reads require a Session-scoped route.
            descriptor = self.runtime.resolve(native_id)
            host_path = '/' + clean_path[len('/dsh/'):]
            principal = self.access.headers(session, grant, handler.command, host_path, body)
            content_current = (self.access.content_guard(grant, native_id=native_id)
                if urlsplit(clean_path).path.startswith('/dsh/api/') else None)
            self.runtime.forward(handler, body, descriptor=descriptor, path=clean_path,
                principal_headers=principal, is_current=self._stream_guard(session, grant),
                content_current=content_current)
        except WebAccessDenied as exc:
            self._error(handler, exc.status, 'remote-access/denied')
        except WebRuntimeUnavailable as exc:
            self._error(handler, 409 if exc.code == 'web_route_stale' else 503, exc.code)
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            self._error(handler, 400, 'invalid_request')
        except (OSError, ConnectionError):
            # Transport owns socket cleanup, with no retry or synthetic success.
            handler.close_connection = True
        return True

    def _allowed(self, session):
        enabled = self.enabled() if callable(self.enabled) else self.enabled
        return bool(enabled) and self.sessions.actor_view(session.actor)['is_platform_administrator']

    def _stream_guard(self, session, grant):
        # Route resolution may have consumed most of this request's grant TTL.
        # Keep the first refresh due from that grant, not from guard creation.
        refreshed_at = min(self.access.clock(), grant['validUntil'] - self.access.grant_ttl)
        latest = grant

        def current():
            nonlocal refreshed_at, latest
            now = self.access.clock()
            try:
                active = self.sessions.lookup(session.token)
                if active is None or not self._allowed(active):
                    # Session expiry/logout/admin removal closes immediately. A
                    # stale Host grant cannot survive its own 15-second TTL.
                    return False
                if now >= latest['validUntil']:
                    return False
                if now - refreshed_at >= 5:
                    latest = self.access.refresh(active)
                    refreshed_at = now
                    if latest['sessions'] != grant['sessions']:
                        return False
                return now < latest['validUntil']
            except (ValueError, OSError):
                return False
        return current

    @staticmethod
    def _scope(raw_path):
        # urlsplit strips some control characters: reject them before parsing.
        if any(ord(c) < 32 or ord(c) == 127 for c in raw_path):
            raise WebAccessDenied()
        parsed = urlsplit(raw_path)
        if '\\' in parsed.path or any(
                part in {'.', '..'} for part in parsed.path.split('/')):
            raise WebAccessDenied()
        native_id, path = None, parsed.path
        if path.startswith('/dsh/session/'):
            match = re.fullmatch(r'/dsh/session/([^/]+)(/.*)', path)
            if match is None or parsed.query or parsed.fragment or '?' in raw_path or '#' in raw_path:
                raise WebAccessDenied()
            try:
                # Match encodeURIComponent exactly; decode only this segment.
                native_id = native_scope(unquote(match[1], encoding='utf-8', errors='strict'))
                if (native_id in {'.', '..'} or '%' in native_id
                        or quote(native_id, safe="~()*!.'-_") != match[1]):
                    raise ValueError('Noncanonical Session scope')
            except (ValueError, UnicodeError):
                raise WebAccessDenied() from None
            path = '/dsh' + match[2]
            if path not in {'/dsh/api/remote.mux', '/dsh/api/session/page', '/dsh/api/session/projections'}:
                raise WebAccessDenied()
        elif '%' in parsed.path:
            raise WebAccessDenied()
        return native_id, urlunsplit(('', '', path, parsed.query, ''))

    @staticmethod
    def _body(handler):
        if handler.headers.get('Transfer-Encoding'):
            raise WebAccessDenied()
        lengths = handler.headers.get_all('Content-Length', [])
        if len(lengths) > 1 or (lengths and not lengths[0].isdigit()):
            raise WebAccessDenied()
        size = int(lengths[0]) if lengths else 0
        if handler.command == 'GET':
            if size:
                raise WebAccessDenied()
            return b''
        if (handler.command != 'POST' or not 0 < size <= 64 * 1024
                or handler.headers.get_content_type() != 'application/json'):
            raise WebAccessDenied()
        body = handler.rfile.read(size)
        if len(body) != size:
            raise WebAccessDenied()
        # Reject duplicate keys even though access only decodes allowed reads.
        json.loads(body, object_pairs_hook=unique)
        return body

    @staticmethod
    def _login_asset(handler, path):
        filename, content_type = {
            '/login': ('index.html', 'text/html; charset=utf-8'),
            '/login/app.js': ('app.js', 'text/javascript; charset=utf-8'),
            '/login/image-delivery.js': ('image-delivery.js', 'text/javascript; charset=utf-8'),
            '/dsh/image-delivery': ('image-delivery.html', 'text/html; charset=utf-8'),
            '/login/style.css': ('style.css', 'text/css; charset=utf-8')}[path]
        body = (Path(__file__).with_name('dsh_web_login') / filename).read_bytes()
        handler.send_response(200)
        for key, value in {'Content-Type': content_type, 'Content-Length': str(len(body)),
                'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                'Referrer-Policy': 'no-referrer',
                'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"}.items():
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(body)

    @staticmethod
    def _redirect(handler, location):
        handler.send_response(302)
        for key, value in {'Location': location, 'Content-Length': '0',
                'Cache-Control': 'no-store'}.items():
            handler.send_header(key, value)
        handler.end_headers()

    @staticmethod
    def _error(handler, status, code):
        handler.write_json(status, {'error': {'code': code}}, headers={'Cache-Control': 'no-store'})


class _MountedRequest:
    def __init__(self, handler, path):
        self.handler, self.path = handler, path

    def __getattr__(self, key):
        return getattr(self.handler, key)
