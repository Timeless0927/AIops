"""Pure approval of fact/action presentation against registered schemas."""
from __future__ import annotations

import re
from string import Formatter

from aiops.contracts.dsh import DshContractError, validate


class ToolDisplayError(ValueError):
    code = "invalid_display"


def _safe_text(value):
    if isinstance(value, str) and re.search(r"[<>]|(?:javascript|vbscript|data|file):|[a-z][a-z0-9+.-]*://|www\.|//[a-z0-9]", value, re.I):
        raise ToolDisplayError("Display text must not contain markup or URLs")
    if isinstance(value, dict):
        for item in value.values():
            _safe_text(item)
    elif isinstance(value, list):
        for item in value:
            _safe_text(item)


def _variants(schema):
    if "oneOf" not in schema:
        return [schema]
    return [node for branch in schema["oneOf"] for node in _variants(branch)]


def _resolve(schema, path, *, rows=False):
    if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\[\])?(?:\.[A-Za-z_][A-Za-z0-9_]*(?:\[\])?){0,5}", path):
        raise ToolDisplayError("Invalid display path")
    if "[]" in path and (not rows or path.count("[]") != 1 or not path.endswith("[]")):
        raise ToolDisplayError("Array selection is only supported by rows")
    nodes = [schema]
    for segment in path.split("."):
        array = segment.endswith("[]")
        key = segment[:-2] if array else segment
        found = []
        for node in nodes:
            for choice in _variants(node):
                if choice.get("type") == "null":
                    continue
                child = choice.get("properties", {}).get(key)
                if child is None:
                    raise ToolDisplayError("Display path is absent from schema")
                for variant in _variants(child):
                    if array and variant.get("type") == "null":
                        continue
                    if array:
                        if variant.get("type") != "array" or "items" not in variant:
                            raise ToolDisplayError("Row paths require a declared array and items")
                        variant = variant["items"]
                    found.append(variant)
        if not found:
            raise ToolDisplayError("Display path has no schema")
        nodes = found
    return nodes[0] if len(nodes) == 1 else {"oneOf": nodes}


def _fact_path(schema, path, *, rows=False):
    if not path.startswith("data."):
        raise ToolDisplayError("Fact display paths must start with data")
    return _resolve({"type": "object", "properties": {"data": schema}}, path, rows=rows)


def _template(template, resolve):
    try:
        for literal, path, spec, conversion in Formatter().parse(template):
            if "$" + "{" in template or "{{" in template or "}}" in template:
                raise ToolDisplayError("Templates only support property interpolation")
            if path is not None:
                if spec or conversion:
                    raise ToolDisplayError("Template expressions are not supported")
                resolve(path)
    except (ValueError, TypeError) as exc:
        raise ToolDisplayError("Invalid display template") from exc


def _rules(rules, resolve):
    for rule in rules:
        resolve(rule["when"]["path"])
        if rule["when"]["op"] == "in" and not isinstance(rule["when"]["value"], list):
            raise ToolDisplayError("The in operator requires a list")


def validate_fact_display(display: object, output_schema: dict) -> object:
    """Approve limits, every template/path and fact/row context."""
    try:
        validate("DshFactDisplay", display)
        _safe_text(display)
        resolve = lambda path: _fact_path(output_schema, path)
        for key in ("title", "summary"):
            if key in display:
                _template(display[key], resolve)
        _rules(display.get("severity", []), resolve)
        for section in display["sections"]:
            current = resolve
            if "rows" in section:
                if not section["rows"].endswith("[]"):
                    raise ToolDisplayError("Rows must select array items")
                row = _fact_path(output_schema, section["rows"], rows=True)
                current = lambda path, row=row: _resolve(row, path)
            if "title" in section:
                _template(section["title"], resolve)
            for field in section.get("fields", section.get("columns", [])):
                current(field["path"])
            for key in ("path", "time", "value"):
                if key in section:
                    current(section[key])
            _rules(section.get("severity", []), current)
        return display
    except (DshContractError, TypeError, KeyError, ValueError, RecursionError) as exc:
        raise ToolDisplayError("Invalid fact display") from exc


def validate_action_display(display: object, input_schema: dict) -> object:
    """Approve parameter paths and impact interpolation without executable text."""
    try:
        validate("DshActionDisplay", display)
        _safe_text(display)
        resolve = lambda path: _resolve(input_schema, path)
        for field in display["argument_fields"]:
            resolve(field["field"])
        for key in ("impact_template", "post_check"):
            if key in display:
                _template(display[key], resolve)
        return display
    except (DshContractError, TypeError, KeyError, ValueError, RecursionError) as exc:
        raise ToolDisplayError("Invalid action display") from exc
