"""Display approval through public schema-aware interfaces."""
import copy

import pytest

from apps.aiops_k8s_gateway.tool_display_spec import (
    ToolDisplayError, validate_action_display, validate_fact_display,
)


def output_schema():
    return {"type": "object", "additionalProperties": False, "properties": {
        "status": {"type": "string"}, "items": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "properties": {
                "phase": {"type": "string"}, "value": {"type": "number"}, "time": {"type": "string"}}}}}}


def display():
    return {"title": "Status {data.status}", "summary": "Facts", "sections": [
        {"type": "kv", "fields": [{"path": "data.status", "label": "Status", "format": "badge"}]},
        {"type": "table", "rows": "data.items[]", "columns": [
            {"path": "phase", "label": "Phase", "format": "text"}], "max_rows": 200,
         "severity": [{"when": {"path": "phase", "op": "eq", "value": "down"}, "level": "critical"}]},
        {"type": "list", "rows": "data.items[]", "fields": [{"path": "phase", "label": "Phase", "format": "mono"}]},
        {"type": "series", "rows": "data.items[]", "time": "time", "value": "value"},
        {"type": "text", "path": "data.status"}],
        "severity": [{"when": {"path": "data.status", "op": "in", "value": ["down"]}, "level": "warning"}]}


def test_fact_display_checks_all_card_contexts_and_schema_paths():
    value = display()
    assert validate_fact_display(value, output_schema()) is value
    # Provider values are not passed to this approval interface or interpreted as markup.
    assert output_schema()["properties"]["status"] == {"type": "string"}


@pytest.mark.parametrize("change", [
    lambda v: v.update(title="<script>alert(1)</script>"),
    lambda v: v.update(summary="javascript:alert(1)"),
    lambda v: v.update(title="https://example.test"),
    lambda v: v.update(title="{data.missing}"),
    lambda v: v.update(title="{data.status.upper()}"),
    lambda v: v.update(title="{data.status!r}"),
    lambda v: v.update(title="{data.status:>20}"),
    lambda v: v.update(title="{{data.status}}"),
    lambda v: v["sections"][0].update(type="html"),
    lambda v: v["sections"][0]["fields"][0].update(format="markdown"),
    lambda v: v["sections"][0]["fields"][0].update(path="fact_id"),
    lambda v: v["sections"][0]["fields"][0].update(path="data.items[].phase"),
    lambda v: v["sections"][1].update(rows="data.items"),
    lambda v: v["sections"][1].update(rows="data.status[]"),
    lambda v: v["sections"][1]["columns"][0].update(path="data.status"),
    lambda v: v["sections"][1]["severity"][0]["when"].update(path="missing"),
    lambda v: v["severity"][0]["when"].update(path="phase"),
    lambda v: v["severity"][0]["when"].update(op="eval"),
    lambda v: v["severity"][0]["when"].update(value=1),
    lambda v: v["sections"][1].update(max_rows=201),
    lambda v: v["sections"][1].update(max_rows=True),
    lambda v: v.update(sections=v["sections"] * 2),
    lambda v: v["sections"][0].update(fields=v["sections"][0]["fields"] * 21),
    lambda v: v.update(title="中" * 2000, summary="中" * 2000),
    lambda v: v["sections"][0]["fields"][0].update(path="data.a.b.c.d.e.f"),
    lambda v: v["sections"][3].update(time="absent"),
])
def test_display_approval_rejects_invalid_paths_templates_limits_and_whitelists(change):
    value = display()
    change(value)
    with pytest.raises(ToolDisplayError) as exc:
        validate_fact_display(value, output_schema())
    assert exc.value.code == "invalid_display"


def test_action_display_checks_argument_and_template_paths():
    schema = {"type": "object", "additionalProperties": False, "properties": {"interface": {"type": "string"}}}
    value = {"label": "Bounce", "description": "Restart interface", "argument_fields": [
        {"field": "interface", "label": "Interface", "format": "mono"}],
        "impact_template": "Interrupt {interface}", "post_check": "Read {interface}"}
    assert validate_action_display(value, schema) is value
    for patch in ({"impact_template": "{missing}"}, {"label": "javascript:run"},
                  {"argument_fields": [{"field": "target_id", "label": "Target", "format": "text"}]}):
        with pytest.raises(ToolDisplayError):
            validate_action_display({**copy.deepcopy(value), **patch}, schema)


def test_display_path_depth_six_passes_and_nullable_rows_are_schema_checked():
    leaf = {"type": "string"}
    for key in reversed(["a", "b", "c", "d", "e"]):
        leaf = {"type": "object", "additionalProperties": False, "properties": {key: leaf}}
    value = {"title": "{data.a.b.c.d.e}", "sections": []}
    assert validate_fact_display(value, leaf) == value
    schema = output_schema()
    schema["properties"]["items"] = {"oneOf": [schema["properties"]["items"], {"type": "null"}]}
    assert validate_fact_display(display(), schema)
    schema["properties"]["items"]["oneOf"].append({"type": "string"})
    with pytest.raises(ToolDisplayError):
        validate_fact_display(display(), schema)
