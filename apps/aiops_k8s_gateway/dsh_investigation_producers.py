"""Strict Investigation producer decoding, schema validation and fact references."""

import hashlib
import json
import math
import re
from dataclasses import dataclass, replace

from aiops.contracts.dsh import SCHEMAS, canonical_json, validate
from aiops.contracts.dsh_investigation import OUTPUT_INSTRUCTION

D00_DIGEST = "d00ad9ca18c39bf79cd82ca36ea34b98a9f2262294462e319ac99942be92e73c"
_SCHEMA_DIGEST = "6c3bc8b714f297ea3cb6307007101b25f8f2b24fd396aa78cb2f157f2feb6cbb"


class ProducerVersionError(RuntimeError):
    """A producer configuration failure, never malformed model output."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _schema_closure():
    pending, schemas = ["DshInvestigationResult"], {}
    while pending:
        name = pending.pop()
        if name in schemas:
            continue
        schemas[name] = SCHEMAS[name]
        def references(value):
            if isinstance(value, dict):
                if "$ref" in value:
                    pending.append(value["$ref"].rsplit("/", 1)[-1])
                for item in value.values():
                    references(item)
            elif isinstance(value, list):
                for item in value:
                    references(item)
        references(schemas[name])
    return schemas


def _self_check():
    try:
        valid = (hashlib.sha256(OUTPUT_INSTRUCTION.encode("utf-8")).hexdigest() == D00_DIGEST
                 and hashlib.sha256(canonical_json(_schema_closure())).hexdigest() == _SCHEMA_DIGEST)
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ProducerVersionError("producer_descriptor_mismatch") from None
    if not valid:
        raise ProducerVersionError("producer_descriptor_mismatch")


_self_check()
_D00_DESCRIPTOR_JSON = canonical_json({
    "digest_algorithm": "sha256_prompt_utf8_legacy",
    "prompt": OUTPUT_INSTRUCTION,
    "expected_result_schema": "investigation.v2",
    "evidence_generation": "gateway_attempt_v1",
    "transport": "final_text",
    "result_schema": "DshInvestigationResult",
    "schemas": _schema_closure(),
    "parser": {
        "implementation": "strict_final_text_v1",
        "json_decode": "python_json_loads_unique_object",
        "duplicate_keys": "reject_at_every_object",
        "schema_validation": "dsh_validate_v1_strict_json_no_nan",
        "format_normalization": "none",
        "references": "nonempty_unique_per_group_ordered_union",
        "max_fact_refs": 100,
        "max_text_bytes": None,
        "max_depth": None,
        "recursion_error": "ValueError:Structured model output exceeds nesting limits",
    },
    "repair": {"max_attempts": 0},
}).decode()
if hashlib.sha256(_D00_DESCRIPTOR_JSON.encode()).hexdigest() != "bcd9044f95137a9f771a45bb8f148d4a1250cd56e308e365a9390b5c3fd36e3a":
    raise ProducerVersionError("producer_descriptor_mismatch")


def known_descriptor(digest):
    """Return a fresh complete descriptor for one code-owned interpreter."""
    _self_check()
    if digest == D00_DIGEST:
        return json.loads(_D00_DESCRIPTOR_JSON)
    if digest == TEXT_DIGEST:
        _text_self_check()
        return json.loads(_TEXT_DESCRIPTOR_JSON)
    raise ProducerVersionError("producer_version_unknown")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate model output field")
        result[key] = value
    return result


def model_fact_refs(native_result, *, producer):
    """Strict model candidates, never an authorization or a native reference feed."""
    if producer.get("parser", {}).get("implementation") == "bounded_final_text_v3":
        outcome = decode_final_text(producer, native_result.get("text") if isinstance(native_result, dict) else None)
        if outcome.error_category:
            raise FinalTextError(outcome)
        return outcome.value, list(outcome.references)
    if canonical_json(producer).decode() != _D00_DESCRIPTOR_JSON:
        raise ProducerVersionError("producer_descriptor_mismatch")
    _self_check()
    if not isinstance(native_result, dict) or not isinstance(native_result.get("text"), str):
        raise ValueError("Missing structured model result")
    try:
        value = json.loads(native_result["text"], object_pairs_hook=_unique_object)
        validate("DshInvestigationResult", value)
    except RecursionError as exc:
        raise ValueError("Structured model output exceeds nesting limits") from exc
    groups = [value["fact_refs"], *(item["fact_refs"] for item in value["findings"]),
              *(item["fact_refs"] for item in value["recommendations"])]
    if any(not refs or len(set(refs)) != len(refs) for refs in groups):
        raise ValueError("Expected unique nonempty fact references")
    refs = list(dict.fromkeys(ref for group in groups for ref in group))
    if len(refs) > 100:
        raise ValueError("Too many referenced facts")
    return value, refs


_TEXT_PROMPT = (
    'Return a single raw JSON object with no Markdown, code fences, preamble, or trailing prose.\n'
    'Do not emit fields not declared in the result schema.\n'
) + OUTPUT_INSTRUCTION
_FORMAT_ERRORS = ('not_json', 'duplicate_key', 'additional_property', 'missing_required', 'type_mismatch')
_TEXT_DESCRIPTOR_JSON = canonical_json({
    'digest_algorithm': 'sha256_canonical_descriptor_json',
    'prompt': _TEXT_PROMPT,
    'expected_result_schema': 'investigation.v2',
    'evidence_generation': 'gateway_attempt_v1',
    'transport': 'final_text',
    'result_schema': 'DshInvestigationResult',
    'schemas': _schema_closure(),
    'parser': {
        'implementation': 'bounded_final_text_v3',
        'json_decode': 'python_json_loads_pairs_explicit_numeric_hooks_v2',
        'numbers': 'decimal_digits_max256_before_conversion_int_or_finite_binary64_constants_reject',
        'unicode': 'strict_utf8_raw_keys_and_values_no_normalization',
        'format_normalization': 'python_str_strip_then_fullmatch_single_fence_v1',
        'fence': 'three_backticks_optional_lowercase_json_LF_body_LF_three_backticks_no_internal_triple',
        'duplicate_keys': 'inspect_every_occurrence_no_value_selection_no_duplicate_publication',
        'schema_validation': 'frozen_closure_pairs_all_failures_reject_priority_v2',
        'diagnostics': 'reject_first_then_rfc6901_pointer_then_fixed_category_order_no_values_typed_oneof_branch',
        'gateway_diagnostics': 'all_readable_reference_groups_and_unique_schema_valid_recommendation_fields_even_with_format_errors_no_publication',
        'format_categories': list(_FORMAT_ERRORS),
        'reject_categories': ['transport_unavailable', 'text_limit', 'invalid_unicode', 'depth_limit',
                              'invalid_number', 'canonical_limit', 'enum', 'length_limit',
                              'schema_constraint', 'action_reference', 'invalid_reference', 'invalid_output'],
        'stage_order': ['transport', 'raw_size', 'unicode', 'lexical_depth', 'fence', 'json',
                        'canonical_size', 'schema_and_reference_shape', 'gateway_semantics'],
        'references': 'reject_empty_original_group_or_duplicate_readable_strings_even_in_mixed_list_ordered_readable_union_for_diagnostics_only',
        'max_fact_refs': 100, 'max_text_codepoints': 16000, 'max_text_bytes': 64000,
        'max_canonical_bytes': 64000, 'max_depth': 32, 'max_number_digits': 256,
    },
    'repair': {'mode': 'none', 'max_new_inputs': 0},
}).decode()
TEXT_DIGEST = 'f16ada7abfee4c4138726b756129328dfc750ec08fd8deb91d0e87ef90a5daf0'


def _text_self_check():
    _self_check()
    if (hashlib.sha256(_TEXT_DESCRIPTOR_JSON.encode()).hexdigest() != TEXT_DIGEST
            or json.loads(_TEXT_DESCRIPTOR_JSON)['prompt'] != _TEXT_PROMPT):
        raise ProducerVersionError('producer_descriptor_mismatch')


@dataclass(frozen=True)
class FinalTextOutcome:
    """One deterministic check; no raw text or repair authority leaves the codec."""

    value: dict | None = None
    references: tuple = ()
    output_unwrapped: bool | None = None
    output_sha256: str | None = None
    error_category: str | None = None
    error_pointer: str | None = None
    parsed: bool = False
    errors: tuple = ()
    reference_checks: tuple = ()
    recommendation_checks: tuple = ()

    @property
    def candidate_references(self):
        return tuple(dict.fromkeys(ref for _, refs in self.reference_checks for ref in refs))

    def rejected(self, category, pointer=''):
        return self.with_errors(((category, pointer),))

    def with_errors(self, errors):
        errors = tuple(dict.fromkeys((*self.errors, *errors)))
        if not errors:
            return self
        category, pointer = _select_error(errors)
        return replace(self, value=None, references=(), errors=errors, error_category=category, error_pointer=pointer)


class FinalTextError(ValueError):
    def __init__(self, outcome):
        super().__init__(outcome.error_category)
        self.outcome = outcome


class _Pairs(list):
    pass


_INVALID_NUMBER = object()


def _number(token, *, integer=False):
    if sum(char.isdigit() for char in token) > 256:
        return _INVALID_NUMBER
    return int(token) if integer else float(token)


def _pointer(path):
    pointer = ''.join('/'+str(part).replace('~', '~0').replace('/', '~1') for part in path)
    try:
        pointer.encode('utf-8')
    except UnicodeEncodeError:
        return ''
    return pointer


def _depth_exceeded(text, maximum):
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '[{':
            depth += 1
            if depth > maximum:
                return True
        elif char in ']}':
            depth -= 1
    return False


def _pair_errors(value, path=()):
    if isinstance(value, _Pairs):
        seen = set()
        for key, item in value:
            if key in seen:
                category = 'action_reference' if 'action_reference' in path or key == 'action_reference' else 'duplicate_key'
                yield category, _pointer((*path, key))
            seen.add(key)
            yield from _pair_errors(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _pair_errors(item, (*path, index))


_AMBIGUOUS = object()


def _plain_unique(value):
    """Only unique subtrees have values; never pick a duplicate occurrence."""
    if value is _INVALID_NUMBER or type(value) is float and not math.isfinite(value):
        return _AMBIGUOUS
    if isinstance(value, str):
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            return _AMBIGUOUS
    if isinstance(value, _Pairs):
        keys = [key for key, _ in value]
        if len(set(keys)) != len(keys):
            return _AMBIGUOUS
        items = [(key, _plain_unique(item)) for key, item in value]
        return _AMBIGUOUS if any(item is _AMBIGUOUS for _, item in items) else dict(items)
    if isinstance(value, list):
        items = [_plain_unique(item) for item in value]
        return _AMBIGUOUS if any(item is _AMBIGUOUS for item in items) else items
    return value


def _json_scalar_errors(value, path=()):
    if value is _INVALID_NUMBER:
        yield 'invalid_number', _pointer(path)
    elif isinstance(value, _Pairs):
        for key, item in value:
            yield from _json_scalar_errors(key, (*path, key))
            yield from _json_scalar_errors(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _json_scalar_errors(item, (*path, index))
    elif isinstance(value, str):
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            yield 'invalid_unicode', _pointer(path)
    elif type(value) is float and not math.isfinite(value):
        yield 'invalid_number', _pointer(path)


def _schema_errors(schema, value, schemas, path=()):
    """Classify frozen schema failures without parsing exception messages."""
    def issue(category, child=path):
        if 'action_reference' in child:
            category = 'action_reference'
        return category, _pointer(child)
    if '$ref' in schema:
        yield from _schema_errors(schemas[schema['$ref'].rsplit('/', 1)[-1]], value, schemas, path)
        return
    if 'oneOf' in schema:
        choices = [list(_schema_errors(choice, value, schemas, path)) for choice in schema['oneOf']]
        valid = sum(not errors for errors in choices)
        if valid == 0:
            for choice, errors in zip(schema['oneOf'], choices, strict=True):
                resolved = schemas[choice['$ref'].rsplit('/', 1)[-1]] if '$ref' in choice else choice
                if (resolved.get('type') == 'object' and isinstance(value, dict)
                        or resolved.get('type') == 'object' and isinstance(value, _Pairs)
                        or resolved.get('type') == 'null' and value is None):
                    yield from errors
                    return
            yield issue('type_mismatch')
        elif valid != 1:
            yield issue('schema_constraint')
        return
    kind = {_Pairs: 'object', list: 'array', str: 'string', int: 'integer', float: 'number',
            bool: 'boolean', type(None): 'null'}.get(type(value))
    expected = schema.get('type')
    if expected is not None and kind not in (expected if isinstance(expected, list) else [expected]):
        yield issue('type_mismatch')
        return
    if ('const' in schema and (type(value) is not type(schema['const']) or value != schema['const'])
            or 'enum' in schema and not any(type(value) is type(item) and value == item for item in schema['enum'])):
        yield issue('enum')
    if isinstance(value, _Pairs):
        fields = schema.get('properties', {})
        for key in schema.get('required', []):
            if not any(name == key for name, _ in value):
                yield issue('missing_required', (*path, key))
        for key, item in value:
            if key in fields:
                yield from _schema_errors(fields[key], item, schemas, (*path, key))
            elif schema.get('additionalProperties') is False:
                yield issue('additional_property', (*path, key))
    elif isinstance(value, list):
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', len(value)):
            yield issue('length_limit')
        for index, item in enumerate(value):
            yield from _schema_errors(schema.get('items', {}), item, schemas, (*path, index))
    elif isinstance(value, str):
        if not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', len(value)):
            yield issue('length_limit')
        if 'pattern' in schema and re.search(schema['pattern'], value) is None:
            yield issue('schema_constraint')


def _diagnostic_members(value, schemas, path=()):
    """Inspect declared reference paths, including every duplicate occurrence."""
    if not isinstance(value, _Pairs):
        return
    for name, item in value:
        if name == 'fact_refs':
            yield 'refs', (*path, name), item
        elif not path and name in ('findings', 'recommendations') and type(item) is list:
            for index, child in enumerate(item):
                if name == 'recommendations' and isinstance(child, _Pairs):
                    # For diagnostics only: ambiguous fields have no selected
                    # value. This mapping is never a publishable model result.
                    fields = {}
                    declared = schemas['DshInvestigationResult']['properties']['recommendations']['items']['properties']
                    for key, field in child:
                        if (key in declared and sum(k == key for k, _ in child) == 1
                                and not list(_schema_errors(declared[key], field, schemas))):
                            plain = _plain_unique(field)
                            if plain is not _AMBIGUOUS:
                                fields[key] = plain
                    yield 'action', (name, index), fields
                yield from _diagnostic_members(child, schemas, (name, index))


def _select_error(errors):
    order = ('transport_unavailable', 'text_limit', 'invalid_unicode', 'depth_limit', 'invalid_number',
             'canonical_limit', 'enum', 'length_limit', 'schema_constraint', 'action_reference',
             'invalid_reference', 'invalid_output', *_FORMAT_ERRORS)
    return min(errors, key=lambda error: (error[0] in _FORMAT_ERRORS, error[1], order.index(error[0])))


def decode_final_text(producer, text):
    """Decode only the independently versioned text format, with bounded diagnostics."""
    if canonical_json(producer).decode() != canonical_json(known_descriptor(TEXT_DIGEST)).decode():
        raise ProducerVersionError('producer_descriptor_mismatch')
    outcome = FinalTextOutcome()
    if not isinstance(text, str) or text == 'Content omitted: internal attachment path or image encoding.':
        return outcome.rejected('transport_unavailable')
    try:
        raw = text.encode('utf-8')
    except UnicodeEncodeError:
        return outcome.rejected('invalid_unicode')
    outcome = replace(outcome, output_sha256=hashlib.sha256(raw).hexdigest())
    if len(text) > 16000 or len(raw) > 64000:
        return outcome.rejected('text_limit')
    if _depth_exceeded(text, 32):
        return outcome.rejected('depth_limit')
    body = text.strip()
    match = re.fullmatch(r'```(?:json)?\n(.*)\n```', body, re.DOTALL)
    # CRLF is not a fence delimiter; do not remove its CR as part of the body.
    unwrapped = bool(match and '```' not in match[1] and not match[1].endswith('\r'))
    outcome = replace(outcome, output_unwrapped=unwrapped)
    if unwrapped:
        body = match[1]
    try:
        tree = json.loads(body, object_pairs_hook=_Pairs,
                          parse_int=lambda token: _number(token, integer=True), parse_float=_number,
                          parse_constant=lambda _: _INVALID_NUMBER)
    except (ValueError, RecursionError):
        return outcome.rejected('not_json')
    errors = [*_pair_errors(tree), *_json_scalar_errors(tree),
              *_schema_errors(producer['schemas']['DshInvestigationResult'], tree, producer['schemas'])]
    value = _plain_unique(tree)
    if value is not _AMBIGUOUS and not list(_json_scalar_errors(tree)):
        try:
            if len(canonical_json(value)) > 64000:
                errors.append(('canonical_limit', ''))
        except (ValueError, OverflowError, RecursionError):
            errors.append(('invalid_number', ''))
    groups, recommendations = [], []
    for kind, path, item in _diagnostic_members(tree, producer['schemas']):
        if kind == 'action':
            recommendations.append((_pointer(path), item))
        elif type(item) is list:
            readable = tuple(ref for ref in item
                             if isinstance(ref, str) and _plain_unique(ref) is not _AMBIGUOUS)
            if not item or len(set(readable)) != len(readable):
                errors.append(('invalid_reference', _pointer(path)))
            groups.append((_pointer(path), readable))
    refs = list(dict.fromkeys(ref for _, group in groups for ref in group))
    if len(refs) > 100:
        errors.append(('invalid_reference', '/fact_refs'))
    outcome = replace(outcome, parsed=True, reference_checks=tuple(groups), recommendation_checks=tuple(recommendations))
    if errors:
        return outcome.with_errors(errors)
    return replace(outcome, value=value, references=tuple(refs))
