"""Gateway-owned DSH browser admission; native reads are injected by their owner."""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import hmac
import json
import sqlite3
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from .gateway_db import token_hash
from .gateway_sessions import GatewaySessions
from .dsh_image_readability import matches_native_snapshot_in


class WebAccessDenied(ValueError):
    def __init__(self, status=403):
        self.status = status


class DshWebAccess:
    def __init__(self, *, identity, sessions, database, clock, nonce, key, origin,
                 readable_native, chats_for, runtime_epoch, publish_grant, principal_ttl=60, grant_ttl=15):
        if len(key) < 32 or not 0 < principal_ttl <= 60 or not 0 < grant_ttl <= 15:
            raise ValueError('Invalid DSH admission configuration')
        self.identity, self.sessions, self.database = identity, sessions, database
        self.clock, self.nonce, self.key, self.origin = clock, nonce, key, origin
        self.readable_native, self.chats_for, self.publish_grant = readable_native, chats_for, publish_grant
        self.runtime_epoch = runtime_epoch
        self.principal_ttl, self.grant_ttl = principal_ttl, grant_ttl
        self.revisions = {}

    def authorize(self, handler, body):
        session, source = self.identity.request_session(handler)
        if session is None or source != 'cookie':
            raise WebAccessDenied(401)
        upgrade = handler.headers.get('Upgrade', '').lower() == 'websocket'
        if handler.command != 'GET' or upgrade:
            if (handler.headers.get('Origin') != self.origin or
                    handler.headers.get('Sec-Fetch-Site', 'same-origin') != 'same-origin'):
                raise WebAccessDenied()
        parsed = urlsplit(handler.path)
        if not parsed.path.startswith('/dsh/') or '%' in parsed.path or '\\' in parsed.path:
            raise WebAccessDenied()
        # DSH plugin combos use a raw "??package,...&rev=" query. Preserve
        # every non-token byte so its parser and request-bound HMAC agree.
        query = '&'.join(part for part in parsed.query.split('&')
                         if unquote_plus(part.partition('=')[0]) != 'token')
        path = urlunsplit(('', '', parsed.path, query, ''))
        grant = self.refresh(session)
        if not grant['sessions']:
            raise WebAccessDenied()
        if handler.command == 'POST':
            endpoint = parsed.path.removeprefix('/dsh/api/')
            if endpoint not in {'session/list', 'session/page', 'session/projections', 'session/modelCatalog'}:
                raise WebAccessDenied()
            try:
                envelope = json.loads(body)
                if envelope['method'] != endpoint:
                    raise ValueError('endpoint')
                if endpoint in {'session/page', 'session/projections'}:
                    request = envelope['payload']['args']['request']
                    if endpoint == 'session/page':
                        address = request['address']
                        if address['kind'] != 'session':
                            raise ValueError('address')
                        native_id = address['sessionId']
                    else:
                        native_id = request['sessionId']
                    if native_id not in {x['nativeId'] for x in grant['sessions']}:
                        raise ValueError('scope')
            except (ValueError, TypeError, KeyError):
                raise WebAccessDenied() from None
        elif handler.command != 'GET':
            raise WebAccessDenied()
        elif parsed.path.startswith('/dsh/api/') and not (upgrade and parsed.path == '/dsh/api/remote.mux'):
            raise WebAccessDenied()
        return session, path, grant

    def refresh(self, session):
        actor = session.actor.actor_id
        with self.database.connect() as conn:
            current = GatewaySessions.is_current_in(conn, session, now=self.clock())
        epoch = self.runtime_epoch()
        values = []
        if current and self.sessions.lookup(session.token) is not None:
            for chat in self.chats_for(session):
                try:
                    access = self.readable_native(session, chat['id'], runtime_epoch=epoch)
                    values.append({'nativeId': access['native_id'], 'title': chat['title'],
                                   'withheld': access.get('withheld', [])})
                except ValueError:
                    continue  # Each Chat's domain owner refuses independently.
        values.sort(key=lambda x: x['nativeId'])
        old, rev = self.revisions.get(actor, (None, 0))
        if values != old:
            rev += 1
            self.revisions[actor] = (values, rev)
        valid_until = min(session.expires_at, self.clock()+self.grant_ttl) if values else self.clock()+self.grant_ttl
        grant = {'actor': actor, 'rev': rev, 'validUntil': valid_until,
                 'sessions': values}
        self.publish_grant(grant, runtime_epoch=epoch)
        return grant

    def content_guard(self, grant, *, native_id=None):
        # Freeze the request's scope; a later refresh cannot widen an old stream.
        snapshot = {item['nativeId']: tuple(item.get('withheld', []))
                    for item in grant['sessions']
                    if native_id is None or item['nativeId'] == native_id}

        def current():
            try:
                # Ordinary connect() may initialize/migrate. Content delivery
                # reads an existing DB only, in a fresh, read-only transaction.
                uri = self.database.db_path.absolute().as_uri() + '?mode=ro'
                with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
                    conn.execute('BEGIN')
                    return matches_native_snapshot_in(conn, snapshot)
            except (sqlite3.Error, OSError, ValueError):
                return False
        return current

    def headers(self, session, grant, method, host_path, body):
        principal = {'actor': session.actor.actor_id, 'gsid': token_hash(session.token),
            'grantsRev': grant['rev'], 'exp': min(session.expires_at, self.clock()+self.principal_ttl),
            'nonce': self.nonce()}
        encoded = base64.urlsafe_b64encode(json.dumps(principal, separators=(',', ':')).encode()).rstrip(b'=').decode()
        digest = hashlib.sha256(body).hexdigest()
        message = '\n'.join((method, host_path, encoded, digest)).encode()
        signature = base64.urlsafe_b64encode(hmac.digest(self.key, message, 'sha256')).rstrip(b'=').decode()
        return {'X-AIOps-Principal': encoded, 'X-AIOps-Principal-Sig': signature, 'X-AIOps-Body-Sha256': digest}
