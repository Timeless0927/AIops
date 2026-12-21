"""Migration 60 for dsh plugin admission generations."""

from .gateway_db import register_migrations


register_migrations(((60, """
CREATE TABLE dsh_plugin_admission_generations (
    plugin_id TEXT NOT NULL,
    version TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation > 0),
    PRIMARY KEY (plugin_id, version),
    FOREIGN KEY (plugin_id, version)
        REFERENCES dsh_plugin_versions(plugin_id, version)
        ON DELETE CASCADE
);
INSERT INTO dsh_plugin_admission_generations (plugin_id, version, generation)
    SELECT plugin_id, version, 1 FROM dsh_plugin_versions;
"""),))


# Private PC1 candidate number; reconcile with concurrent owners before merge.
register_migrations(((101, """
ALTER TABLE dsh_plugin_sources ADD COLUMN metadata_json TEXT
    CHECK (metadata_json IS NULL OR json_valid(metadata_json));
ALTER TABLE dsh_plugins ADD COLUMN icon TEXT;
ALTER TABLE dsh_plugins ADD COLUMN index_metadata_json TEXT
    CHECK (index_metadata_json IS NULL OR json_valid(index_metadata_json));
"""),))
