"""Immutable shared Model Provider values; no owner state or credentials I/O."""
from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_CONTEXT_WINDOW_TOKENS = 65_536
DEFAULT_MAX_OUTPUT_TOKENS = 4_096
MIN_CONTEXT_WINDOW_TOKENS = 8_192
MAX_CONTEXT_WINDOW_TOKENS = 1_048_576


def validate_token_limits(context_window_tokens: object, max_output_tokens: object) -> None:
    if type(context_window_tokens) is not int or not MIN_CONTEXT_WINDOW_TOKENS <= context_window_tokens <= MAX_CONTEXT_WINDOW_TOKENS:
        raise ValueError("context_window_tokens must be an integer between 8192 and 1048576")
    if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= context_window_tokens:
        raise ValueError("max_output_tokens must be a positive integer within the context window")


class ModelProviderError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ProviderRevision:
    revision: str
    endpoint: str
    endpoint_scope: str
    model: str
    timeout_seconds: int
    api_key: str = field(repr=False)
    image_input_supported: bool = False
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    reason_code: str | None
    latency_ms: int
    provider_summary: str
    image_input_supported: bool = False

    @classmethod
    def succeeded(
        cls,
        *,
        latency_ms: int,
        provider_summary: str,
        image_input_supported: bool = False,
    ) -> VerificationResult:
        return cls(True, None, latency_ms, provider_summary, image_input_supported)

    @classmethod
    def failed(
        cls,
        reason_code: str,
        *,
        latency_ms: int = 0,
        provider_summary: str = "",
    ) -> VerificationResult:
        return cls(False, reason_code, latency_ms, provider_summary)


def bounded_reason_code(reason: str | None) -> str:
    allowed = {
        "authentication_failed",
        "rate_limited",
        "timeout",
        "provider_unavailable",
        "provider_rejected",
        "invalid_response",
    }
    return reason if reason in allowed else "invalid_response"



# Shared masked management DTOs; the HTTP/OpenAPI consumers use this source.
SCHEMAS = {'ModelProviderVerification': {'type': 'object',
                               'additionalProperties': False,
                               'required': ['operation_id', 'state', 'revision', 'checked_at', 'reason_code'],
                               'properties': {'operation_id': {'type': ['string', 'null']},
                                              'state': {'enum': ['not_applicable',
                                                                 'unverified',
                                                                 'verifying',
                                                                 'verified',
                                                                 'failed',
                                                                 'stale']},
                                              'revision': {'type': ['string', 'null']},
                                              'checked_at': {'type': ['number', 'null']},
                                              'reason_code': {'type': ['string', 'null']}}},
 'ModelProviderVerificationOperation': {'type': 'object',
                                        'additionalProperties': False,
                                        'required': ['operation_id', 'state', 'revision'],
                                        'properties': {'operation_id': {'type': 'string'},
                                                       'state': {'enum': ['verifying', 'verified', 'failed']},
                                                       'revision': {'type': 'string'}}},
 'ModelProviderAvailability': {'type': 'object',
                               'additionalProperties': False,
                               'required': ['state', 'observed_at', 'reason_code'],
                               'properties': {'state': {'enum': ['available', 'degraded', 'unavailable']},
                                              'observed_at': {'type': ['number', 'null']},
                                              'reason_code': {'type': ['string', 'null']}}},
 'ModelProviderStatus': {'type': 'object',
                         'additionalProperties': False,
                         'required': ['readiness',
                                      'configuration',
                                      'configuration_revision',
                                      'verification',
                                      'availability',
                                      'runtime'],
                         'properties': {'readiness': {'enum': ['ready', 'not_ready']},
                                        'configuration': {'enum': ['absent', 'present']},
                                        'configuration_revision': {'type': ['string', 'null']},
                                        'verification': {'$ref': '#/components/schemas/ModelProviderVerification'},
                                        'availability': {'$ref': '#/components/schemas/ModelProviderAvailability'},
                                        'image_input_supported': {'type': 'boolean'},
                                        'context_window_tokens': {'type': 'integer', 'minimum': 8192, 'maximum': 1048576},
                                        'runtime': {'type': 'object',
                                                    'additionalProperties': False,
                                                    'required': ['state',
                                                                 'active_model_revision',
                                                                 'runtime_epoch'],
                                                    'properties': {'state': {'enum': ['unconfigured',
                                                                                      'unverified',
                                                                                      'activating',
                                                                                      'ready',
                                                                                      'unavailable']},
                                                                   'active_model_revision': {'type': ['string',
                                                                                                      'null']},
                                                                   'runtime_epoch': {'type': 'string',
                                                                                     'minLength': 1}}}}},
 'ModelProviderMaskedConfiguration': {'type': 'object',
                                      'additionalProperties': False,
                                      'required': ['endpoint',
                                                   'endpoint_scope',
                                                   'model',
                                                   'timeout_seconds',
                                                   'credential_configured'],
                                      'properties': {'endpoint': {'type': 'string', 'format': 'uri'},
                                                     'endpoint_scope': {'enum': ['external',
                                                                                 'cluster_internal']},
                                                     'model': {'type': 'string'},
                                                     'timeout_seconds': {'type': 'integer',
                                                                         'minimum': 5,
                                                                         'maximum': 120},
                                                     'credential_configured': {'type': 'boolean'},
                                                     'image_input_supported': {'type': 'boolean'},
                                                     'context_window_tokens': {'type': 'integer', 'minimum': 8192, 'maximum': 1048576},
                                                     'max_output_tokens': {'type': 'integer', 'minimum': 1, 'maximum': 1048576}}},
 'ModelProviderDetail': {'type': 'object',
                         'additionalProperties': False,
                         'required': ['readiness',
                                      'configuration_revision',
                                      'configuration',
                                      'verification',
                                      'availability',
                                      'runtime'],
                         'properties': {'readiness': {'enum': ['ready', 'not_ready']},
                                        'configuration_revision': {'type': ['string', 'null']},
                                        'configuration': {'oneOf': [{'$ref': '#/components/schemas/ModelProviderMaskedConfiguration'},
                                                                    {'type': 'null'}]},
                                        'verification': {'$ref': '#/components/schemas/ModelProviderVerification'},
                                        'availability': {'$ref': '#/components/schemas/ModelProviderAvailability'},
                                        'runtime': {'type': 'object',
                                                    'additionalProperties': False,
                                                    'required': ['state',
                                                                 'active_model_revision',
                                                                 'runtime_epoch'],
                                                    'properties': {'state': {'enum': ['unconfigured',
                                                                                      'unverified',
                                                                                      'activating',
                                                                                      'ready',
                                                                                      'unavailable']},
                                                                   'active_model_revision': {'type': ['string',
                                                                                                      'null']},
                                                                   'runtime_epoch': {'type': 'string',
                                                                                     'minLength': 1}}}}},
 'ModelProviderSaveRequest': {'type': 'object',
                              'additionalProperties': False,
                              'required': ['endpoint',
                                           'endpoint_scope',
                                           'model',
                                           'timeout_seconds',
                                           'api_key',
                                           'expected_revision',
                                           'reason'],
                              'properties': {'endpoint': {'type': 'string',
                                                          'format': 'uri',
                                                          'maxLength': 2048},
                                             'endpoint_scope': {'enum': ['external', 'cluster_internal']},
                                             'model': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                                             'timeout_seconds': {'type': 'integer',
                                                                 'minimum': 5,
                                                                 'maximum': 120},
                                             'api_key': {'type': 'string', 'minLength': 1, 'maxLength': 4096},
                                             'image_input_supported': {'type': 'boolean'},
                                             'context_window_tokens': {'type': 'integer', 'minimum': 8192, 'maximum': 1048576,
                                                                       'description': '省略时使用 65,536 token。'},
                                             'max_output_tokens': {'type': 'integer', 'minimum': 1, 'maximum': 1048576,
                                                                   'description': '省略时使用 4,096 token；不得超过 context_window_tokens。'},
                                             'expected_revision': {'type': ['string', 'null']},
                                             'reason': {'type': 'string', 'minLength': 1}}},
 'ModelProviderTestRequest': {'type': 'object',
                              'additionalProperties': False,
                              'required': ['expected_revision', 'reason'],
                              'properties': {'expected_revision': {'type': 'string', 'minLength': 1},
                                             'reason': {'type': 'string', 'minLength': 1}}},
 'ModelProviderDeleteRequest': {'type': 'object',
                                'additionalProperties': False,
                                'required': ['expected_revision', 'reason'],
                                'properties': {'expected_revision': {'type': 'string', 'minLength': 1},
                                               'reason': {'type': 'string', 'minLength': 1}}},
 'ModelProviderStatusResponse': {'type': 'object',
                                 'additionalProperties': False,
                                 'required': ['request_id', 'model'],
                                 'properties': {'request_id': {'type': 'string'},
                                                'model': {'$ref': '#/components/schemas/ModelProviderStatus'}}},
 'ModelProviderDetailResponse': {'type': 'object',
                                 'additionalProperties': False,
                                 'required': ['request_id', 'model_provider'],
                                 'properties': {'request_id': {'type': 'string'},
                                                'model_provider': {'$ref': '#/components/schemas/ModelProviderDetail'}}},
 'ModelProviderVerificationResponse': {'type': 'object',
                                       'additionalProperties': False,
                                       'required': ['request_id', 'verification'],
                                       'properties': {'request_id': {'type': 'string'},
                                                      'verification': {'$ref': '#/components/schemas/ModelProviderVerificationOperation'}}}}
