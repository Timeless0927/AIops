"""HTTP runtime wrapper for observability MCP facades."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import re
import sqlite3
from http import HTTPStatus
from typing import Awaitable, Callable

from aiops.contracts import ErrorCode, ToolEnvelope, ToolError
from aiops.contracts.mcp_capabilities import approved_capability
from apps.internal_auth import enforce_internal_auth
from apps.service_http import JsonHandler, record_sqlite_error, serve
from apps.observability_source import (InboundPeer, SourceRouteResolution, SourceExecution, json_bytes,
                                       failure_diagnostic)
from aiops.contracts.observability_source import MAX_BYTES, canonical_json, digest, parse, require
from aiops.contracts.observability_transport import (
    MEDIA_TYPE, MAX_WIRE, SOURCE_MARKERS, SourceTransportV2, decode_source_transport,
    encode_source_transport,
)


QueryHandler = Callable[[dict], Awaitable[ToolEnvelope]]
logger = logging.getLogger(__name__)


def _log_failure(request_id, primary, secondary, source):
    try:
        if type(request_id) is not str or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', request_id) is None:
            return
        primary = dict(primary)
        if primary['http_status'] is None and source is not None:
            status = source.backend_http_status
            if type(status) is int and 100 <= status <= 599:
                primary['http_status'] = status
        event = {'event': 'observability_read_failure', 'request_id': request_id, 'primary': primary}
        if secondary is not None:
            event['secondary'] = secondary
        raw = json.dumps(event, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
        if len(raw) <= 2048:
            logger.warning('%s', raw, exc_info=False)
    except Exception:
        # A broken diagnostic sink cannot change the response or recursively log itself.
        pass


def _failure_envelope(
    *,
    tool_name: str,
    request_id: str,
    correlation_id: str | None,
    message: str,
) -> ToolEnvelope:
    return ToolEnvelope(
        request_id=request_id or f"{tool_name}_http_error",
        correlation_id=correlation_id,
        tool_name=tool_name,
        status="failed",
        summary=f"{tool_name} 执行失败",
        data={},
        audit={
            "tool_name": tool_name,
            "status": "failed",
            "error_code": ErrorCode.EXECUTION_FAILED.value,
        },
        errors=(
            ToolError(
                code=ErrorCode.EXECUTION_FAILED,
                message=message,
                details={},
            ),
        ),
    )


async def _source_input(payload, *, tool_name, query_path, source_resolver, caller_identity,
                        inbound_peer, request_started, exchange, clock):
    require(callable(source_resolver) and callable(clock) and callable(exchange),
            'source_route_unavailable')
    require(type(caller_identity) is str and bool(caller_identity) and type(inbound_peer) is InboundPeer
            and inbound_peer.authenticated is True and all(type(v) is str and v for v in
                (inbound_peer.identity, inbound_peer.profile_id, inbound_peer.profile_revision)),
            'source_identity_unavailable')
    # Direct dispatch consumers receive the same strict validation as HTTP consumers.
    payload = decode_source_transport(encode_source_transport(record_key=payload.record_key,
        expected_request=payload.expected_request, context=payload.context,
        remaining_microseconds=payload.remaining_microseconds))
    expected, context = payload.expected_request, payload.context
    require(expected['mcp_method'] == 'POST' and expected['mcp_path'] == query_path
            and expected['capability'] == tool_name, 'request_mismatch')
    require(type(request_started) in (int, float) and math.isfinite(request_started), 'invalid_clock')
    deadline = request_started + payload.remaining_microseconds / 1000000
    started = clock()
    require(type(started) in (int, float) and math.isfinite(started)
            and request_started <= started < deadline, 'budget_exhausted')
    budget = math.floor((deadline - started) * 1000000)
    require(budget > 0, 'budget_exhausted')
    resolution = await source_resolver(record_key=payload.record_key,
        expected_request=expected, context=context, caller_identity=caller_identity,
        inbound_peer=inbound_peer, method='POST', path=query_path, remaining_microseconds=budget)
    require(type(resolution) is SourceRouteResolution, 'source_authority_missing')
    require(resolution.record_key_bytes == canonical_json(payload.record_key) and
            resolution.executed_request_digest == digest(expected) and
            resolution.context_bytes == canonical_json(context) and resolution.caller_identity == caller_identity,
            'source_authority_mismatch')
    lease = resolution.valid_for_microseconds
    require(type(lease) is int and 0 < lease <= budget, 'source_authority_expired')
    now = clock()
    deadline = min(deadline, started + lease / 1000000)
    require(type(now) in (int, float) and math.isfinite(now) and started <= now < deadline,
            'budget_exhausted')
    source = SourceExecution(route=resolution.route, expected=expected, exchange=exchange,
        record_key=payload.record_key, clock=clock, remaining_seconds=deadline-now, local_deadline=deadline,
        tool_name=tool_name, method='POST', path=query_path)
    identity = context['target']['identity']
    args = dict(source_request=expected, remaining_seconds=deadline-now,
        request_id=expected['request_id'], correlation_id=expected['request_id'],
        cluster_id=identity['cluster_id'], namespace=identity['namespace'],
        reason='authorized_observability_read', query=expected['query_text'],
        start=expected['start'], end=expected['end'], mode=expected['mode'])
    if tool_name == 'query_metrics':
        args.update(step=expected['step_seconds'], max_series=expected['projection']['max_series'])
    else:
        require(tool_name == 'query_logs' and type(expected['limit']) is int and 0 < expected['limit'] <= 100)
        args['max_lines'] = expected['limit']
    return source, args


async def dispatch(payload, *, tool_name, query_path, query_handler, source_resolver=None,
                   caller_identity=None, inbound_peer=None, request_started=None,
                   exchange=None, clock=None, service_name=None) -> bytes:
    """Production POST dispatch, including error conversion before final seal."""
    source = None
    request_id = ''
    primary = secondary = None
    authenticated_source = (type(payload) is SourceTransportV2 and type(caller_identity) is str
        and re.fullmatch(r'system:serviceaccount:[a-z0-9-]{1,63}:aiops-gateway', caller_identity) is not None
        and type(inbound_peer) is InboundPeer and inbound_peer.authenticated is True)

    def failure(message):
        return _failure_envelope(tool_name=tool_name, request_id=request_id,
                                 correlation_id=None, message=message)

    stage = 'source_input'
    try:
        try:
            if type(payload) is SourceTransportV2:
                request_id = payload.expected_request['request_id']
                source, payload = await _source_input(payload, tool_name=tool_name, query_path=query_path,
                    source_resolver=source_resolver, caller_identity=caller_identity, inbound_peer=inbound_peer,
                    request_started=request_started, exchange=exchange, clock=clock)
            else:
                require(type(payload) is dict and not (set(payload) & SOURCE_MARKERS), 'source_transport_required')
                request_id = str(payload.get('request_id') or '')
            stage = 'query'
            envelope = await query_handler(payload, **({'source': source} if source is not None else {}))
        except Exception as exc:
            primary = ((source.first_failure if source is not None else None) or
                       failure_diagnostic(exc, stage))
            if isinstance(exc, sqlite3.Error):
                record_sqlite_error(service_name or tool_name)
            envelope = failure('execution_failed')
        if source is not None:
            try:
                return source.seal(envelope, failure)
            except Exception as exc:
                primary = primary or source.first_failure
                detail = failure_diagnostic(exc, 'seal')
                if primary is None:
                    primary = detail
                else:
                    secondary = detail
                return json_bytes(failure('source_response_withheld'))
        try:
            return json_bytes(envelope)
        except (ValueError, TypeError, OverflowError) as exc:
            primary = primary or failure_diagnostic(exc, 'encode')
            return json_bytes(failure('invalid_final_envelope'))
    finally:
        primary = primary or (source.first_failure if source is not None else None)
        if authenticated_source and primary is not None:
            _log_failure(request_id, primary, secondary, source)
        if source is not None:
            source.first_failure = None


def make_handler(*, service_name: str, tool_name: str, query_path: str, query_handler: QueryHandler,
                 source_resolver=None, peer_observer=None, exchange=None, clock=None) -> type[JsonHandler]:
    """Build a small JSON HTTP handler for a single observability MCP tool."""
    capability = approved_capability(tool_name)

    class ObservabilityHandler(JsonHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.is_metrics_request():
                self.write_metrics(service_name)
                return
            if self.path == "/healthz":
                self.write_json(
                    HTTPStatus.OK,
                    {
                        "service": service_name,
                        "status": "ok",
                        "tool_name": tool_name,
                        "query_path": query_path,
                        "capabilities": [capability] if capability is not None else [],
                    },
                )
                return

            if self.path == "/readyz":
                self.write_json(
                    HTTPStatus.OK,
                    {
                        "service": service_name,
                        "status": "ok",
                        "tool_name": tool_name,
                    },
                )
                return

            self.write_not_found()

        def do_POST(self) -> None:  # noqa: N802
            request_started = clock() if callable(clock) else None
            if self.path != query_path:
                self.write_not_found()
                return
            caller_identity = enforce_internal_auth(
                self,
                service_name=service_name,
                allowed_service_account="aiops-gateway",
            )
            if caller_identity is None:
                return

            try:
                content_types = self.headers.get_all('Content-Type', [])
                if len(content_types) > 1:
                    raise ValueError('duplicate content type')
                media = (content_types[0] if content_types else 'application/json').lower().split(';')
                if (media[0].strip() not in ('application/json', MEDIA_TYPE) or
                        any(p.strip() != 'charset=utf-8' for p in media[1:])):
                    self.write_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {'status': 'invalid'})
                    return
                source_wire = media[0].strip() == MEDIA_TYPE
                lengths = self.headers.get_all('Content-Length', [])
                if (len(lengths) != 1 or self.headers.get_all('Transfer-Encoding', []) or
                        not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 6):
                    raise ValueError('invalid request length')
                length = int(lengths[0])
                if str(length) != lengths[0] or not 0 < length <= (MAX_WIRE if source_wire else MAX_BYTES):
                    raise ValueError('invalid request length')
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError('incomplete request body')
                payload = decode_source_transport(body) if source_wire else parse(body)
                if not source_wire and type(payload) is not dict:
                    raise ValueError('request body must be an object')
            except (ValueError, TypeError) as exc:
                self.write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"service": service_name, "status": "invalid", "error": str(exc)},
                )
                return

            try:
                inbound_peer = peer_observer(handler=self) if source_wire and callable(peer_observer) else None
            except Exception:
                inbound_peer = None
            body = asyncio.run(dispatch(payload, tool_name=tool_name, query_path=self.path,
                               query_handler=query_handler, source_resolver=source_resolver,
                               caller_identity=caller_identity, request_started=request_started,
                               inbound_peer=inbound_peer,
                               exchange=exchange, clock=clock, service_name=service_name))
            self.write_json_bytes(HTTPStatus.OK, body)

    ObservabilityHandler.service_name = service_name
    return ObservabilityHandler


def build_parser(*, description: str, env_host: str, env_port: str, default_port: int) -> argparse.ArgumentParser:
    """Build an argparse parser for a small observability MCP HTTP service."""
    import os

    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--host", default=os.getenv(env_host, "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv(env_port, str(default_port))))
    return parser


def run_service(
    *,
    service_name: str,
    tool_name: str,
    query_path: str,
    query_handler: QueryHandler,
    description: str,
    env_host: str,
    env_port: str,
    default_port: int,
    source_resolver=None,
    peer_observer=None,
    exchange=None,
    clock=None,
) -> None:
    """Run a single-tool observability MCP HTTP service."""
    args = build_parser(
        description=description,
        env_host=env_host,
        env_port=env_port,
        default_port=default_port,
    ).parse_args()
    handler = make_handler(
        service_name=service_name,
        tool_name=tool_name,
        query_path=query_path,
        query_handler=query_handler,
        source_resolver=source_resolver, peer_observer=peer_observer,
        exchange=exchange, clock=clock,
    )
    serve(handler, host=args.host, port=args.port)
