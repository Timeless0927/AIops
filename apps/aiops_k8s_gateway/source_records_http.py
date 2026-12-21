"""Unmounted, independently authenticated phase-record control HTTP Adapter."""
from __future__ import annotations

import math
import threading

from aiops.contracts.observability_records import (
    PATH, MEDIA_TYPE, MAX_LOOKUP, MAX_RECORD, RecordPeer, LookupProfile,
    framing, lookup_value, record_bytes,
)
from apps.internal_auth import INTERNAL_AUDIENCE, enforce_internal_auth
from .mcp_capabilities import MCPRegistryError


class SourceRecordsHTTP:
    """Call handle(handler) at an explicitly assembled route; never starts a server."""
    def __init__(self, registry=None, *, authorize_record_in=None, prepare_phase=None, profile=None, namespace=None,
                 allowed_service_account=None, review_token=None, peer_observer=None,
                 monotonic=None, capacity=0):
        self.registry, self.authorize = registry, authorize_record_in
        self.prepare_phase = prepare_phase
        self.profile, self.namespace, self.account = profile, namespace, allowed_service_account
        self.review, self.peer, self.clock = review_token, peer_observer, monotonic
        self.gate = threading.BoundedSemaphore(capacity) if type(capacity) is int and 1 <= capacity <= 64 else None

    def handle(self, handler, *, started=None, deadline=None):
        transport_deadline = deadline
        def fail(status, reason):
            handler.write_json(status, dict(status='unavailable', reason=reason))
        if (self.registry is None or type(self.profile) is not LookupProfile or
                self.profile.audience != INTERNAL_AUDIENCE or not self.namespace or
                not self.account or not all(callable(x) for x in
                    (self.authorize, self.prepare_phase, self.review, self.peer, self.clock)) or self.gate is None):
            fail(503, 'record_lookup_unavailable'); return
        now = self.clock()
        start = now if started is None else started
        if (type(start) not in (int,float) or not math.isfinite(start)
                or type(now) not in (int,float) or not math.isfinite(now) or start > now
                or (deadline is not None and (type(deadline) not in (int,float)
                    or not math.isfinite(deadline) or not start <= now < deadline <= start+12))):
            fail(503, 'clock_unavailable'); return
        if not self.gate.acquire(blocking=False):
            fail(503, 'control_capacity_full'); return
        parsed = False
        try:
            if handler.command != 'POST' or handler.path != PATH:
                fail(400, 'lookup_input_invalid'); return
            if len(handler.headers.get_all('Authorization', [])) != 1:
                fail(401, 'record_authentication_required'); return
            identity = enforce_internal_auth(handler, service_name='source-records',
                allowed_service_account=self.account, namespace=self.namespace, review_token=self.review)
            if identity is None: return
            peer = self.peer(handler=handler)
            if type(peer) is not RecordPeer or identity != self.profile.mcp_identity:
                fail(403, 'record_requester_forbidden'); return
            headers = tuple(handler.headers.items())
            lengths = handler.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
                fail(400, 'lookup_input_invalid'); return
            length = int(lengths[0]); framing(headers,length,maximum=MAX_LOOKUP)
            raw = handler.rfile.read(length+1 if hasattr(handler.rfile,'getvalue') else length)
            if len(raw) != length:
                fail(400, 'lookup_input_invalid'); return
            lookup = lookup_value(raw)
            parsed = True
            deadline = min(start + lookup['remaining_microseconds']/1e6,
                           deadline if deadline is not None else start+12)
            phase = self.prepare_phase('lookup', lookup['expected_digest'], deadline)
            def authorize(conn, **kw):
                return self.authorize(conn, phase_check=phase, **kw)
            result = self.registry.resolve_read_record(lookup_request=lookup,
                authenticated_mcp=identity, observed_peer=peer, lookup_profile=self.profile,
                authorize_record_in=authorize, deadline=deadline, started=start)
            returned = self.clock()
            body = record_bytes(result)
            now = self.clock()
            if not start <= returned <= now < deadline:
                fail(503, 'lookup_expired'); return
            result['valid_for_microseconds'] -= math.ceil((now-returned)*1e6)
            if transport_deadline is not None:
                result['valid_for_microseconds'] = min(result['valid_for_microseconds'],
                                                       math.floor((deadline-now)*1e6))
            if result['valid_for_microseconds'] < 1:
                fail(503, 'lookup_expired'); return
            body = record_bytes(result)
            final = self.clock()
            if not now <= final < min(deadline, returned+result['valid_for_microseconds']/1e6):
                fail(503, 'lookup_expired'); return
            if len(body) > MAX_RECORD:
                fail(503, 'record_too_large'); return
            handler.send_response(200)
            handler.send_header('Content-Type', MEDIA_TYPE)
            handler.send_header('Content-Length', str(len(body)))
            handler.end_headers(); handler.wfile.write(body)
        except MCPRegistryError as exc:
            fail(409 if exc.code in ('record_already_resolved','record_claim_conflict') else 503,
                 'lookup_conflict' if exc.code in ('record_already_resolved','record_claim_conflict') else 'record_unavailable')
        except (ValueError,TypeError,KeyError,OverflowError):
            fail(503 if parsed else 400, 'record_unavailable' if parsed else 'lookup_input_invalid')
        except Exception:
            fail(503, 'record_lookup_unavailable')
        finally:
            self.gate.release()
