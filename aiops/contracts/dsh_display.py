"""Display wire shapes; registration approval and rendering live in consumers."""

MAX_DISPLAY_BYTES = 8 * 1024
MAX_DISPLAY_SECTIONS = 8
MAX_DISPLAY_FIELDS = 20
MAX_DISPLAY_ROWS = 200
MAX_DISPLAY_PATH_DEPTH = 6


def _text(maximum=200, **extra):
    return {"type": "string", "minLength": 1, "maxLength": maximum, **extra}


def _object(properties, optional=()):
    return {"type": "object", "additionalProperties": False,
            "required": [key for key in properties if key not in optional], "properties": properties}


def _array(items, maximum):
    return {"type": "array", "items": items, "maxItems": maximum}


_FORMAT = {"enum": ["text", "mono", "badge", "number", "bytes", "duration", "timestamp", "boolean"]}
_SEGMENT = r"[A-Za-z_][A-Za-z0-9_]*(?:\[\])?"
_PATH = _text(256, pattern=rf"^{_SEGMENT}(?:\.{_SEGMENT}){{0,{MAX_DISPLAY_PATH_DEPTH - 1}}}$")
_FIELD = _object({"field": _PATH, "label": _text(), "format": _FORMAT})
_FACT_FIELD = _object({"path": _PATH, "label": _text(), "format": _FORMAT})
_SEVERITY = _array(_object({
    "when": _object({"path": _PATH, "op": {"enum": ["eq", "ne", "gt", "lt", "in"]}, "value": {}}),
    "level": {"enum": ["info", "warning", "critical"]},
}), MAX_DISPLAY_FIELDS)
_ROW_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_DISPLAY_ROWS}


def _section(kind, properties, optional=()):
    return _object({"type": {"const": kind}, "title": _text(2048), **properties, "severity": _SEVERITY},
                   ("title", "severity", *optional))


_SECTION = {"oneOf": [
    _section("kv", {"fields": _array(_FACT_FIELD, MAX_DISPLAY_FIELDS)}),
    _section("table", {"rows": _PATH, "columns": _array(_FACT_FIELD, MAX_DISPLAY_FIELDS),
                       "max_rows": _ROW_LIMIT}, ("max_rows",)),
    _section("series", {"rows": _PATH, "time": _PATH, "value": _PATH}),
    _section("list", {"rows": _PATH, "fields": _array(_FACT_FIELD, MAX_DISPLAY_FIELDS),
                      "max_rows": _ROW_LIMIT}, ("max_rows",)),
    _section("text", {"path": _PATH}),
]}

SCHEMAS = {
    "DshResourceDisplay": _object({
        "label": _text(),
        "icon": {"enum": ["server", "network", "database", "box", "cpu", "globe", "hard-drive"]},
        "category": _text(), "title": _text(2048), "subtitle": _text(2048),
        "list_fields": _array(_FIELD, MAX_DISPLAY_FIELDS), "detail_fields": _array(_FIELD, MAX_DISPLAY_FIELDS),
    }),
    "DshFactDisplay": _object({
        "title": _text(2048), "summary": _text(2048),
        "sections": _array(_SECTION, MAX_DISPLAY_SECTIONS), "severity": _SEVERITY,
    }, ("summary", "severity")),
    "DshActionDisplay": _object({
        "label": _text(), "description": _text(512), "argument_fields": _array(_FIELD, MAX_DISPLAY_FIELDS),
        "impact_template": _text(2048), "post_check": _text(2048),
    }, ("post_check",)),
}
