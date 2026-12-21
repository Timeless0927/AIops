"""Atomic forward conversion of registry scopes to exact resource revisions."""
from .gateway_db import register_migrations

# Register the table owners before applying this migration, including when a
# registry is used outside the full Gateway assembly.
from . import mcp_registry_schema, skill_registry_schema, resource_catalog  # noqa: F401,E402

SCHEMA_VERSION = 71


def _convert(table: str, column: str) -> str:
    return f"""
INSERT INTO scope_migration_guard
SELECT CASE WHEN json_type({column})='array' AND json_array_length({column})>0
 AND NOT EXISTS (
    SELECT 1 FROM json_each({column}) AS entry
    WHERE entry.type!='object'
       OR (SELECT count(*) FROM json_each(entry.value))!=2
       OR (SELECT count(DISTINCT key) FROM json_each(entry.value))!=2
       OR EXISTS (SELECT 1 FROM json_each(entry.value) WHERE key NOT IN ('cluster_id','namespace'))
       OR json_type(entry.value,'$.cluster_id') IS NOT 'text'
       OR length(trim(json_extract(entry.value,'$.cluster_id')))=0
       OR length(json_extract(entry.value,'$.cluster_id'))>253
       OR instr(json_extract(entry.value,'$.cluster_id'),char(0))>0
       OR json_type(entry.value,'$.namespace') NOT IN ('text','null')
       OR json_type(entry.value,'$.namespace') IS NULL
       OR (json_type(entry.value,'$.namespace')='text' AND
           (length(trim(json_extract(entry.value,'$.namespace')))=0
            OR length(json_extract(entry.value,'$.namespace'))>253
            OR instr(json_extract(entry.value,'$.namespace'),char(0))>0))
 ) THEN 1 ELSE 0 END FROM {table};
UPDATE {table} SET {column}=(
    SELECT json_group_array(json_object(
        'match',json_object('cluster_id',json_extract(value,'$.cluster_id'),
                            'namespace',json_extract(value,'$.namespace'),
                            'workload_kind',NULL,'workload_name',NULL),
        'resource_type','k8s.deployment@1')) FROM json_each({column})
);
"""


_SCHEMA = (
    "CREATE TEMP TABLE scope_migration_guard (valid INTEGER NOT NULL CHECK (valid=1));\n"
    + _convert("skill_versions", "applicable_scope_json")
    + _convert("mcp_integrations", "allowed_scope_json")
    + "DROP TABLE scope_migration_guard;\n"
)
register_migrations(((SCHEMA_VERSION, _SCHEMA),))
