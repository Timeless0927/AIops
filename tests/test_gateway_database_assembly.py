"""Production Gateway database assembly, without starting the service."""

import subprocess
import sys
import textwrap
from pathlib import Path


def test_gateway_database_assembly_uses_explicit_same_path(tmp_path):
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-B", "-c", textwrap.dedent("""
            from contextlib import closing
            import os
            from pathlib import Path

            from apps.aiops_k8s_gateway import main

            database = main._DATABASE
            expected = Path(os.environ["AIOPS_DATA_DIR"]) / "gateway.db"
            assert database.db_path == expected
            with closing(database.connect()) as conn:
                conn.execute("CREATE TABLE assembly_probe (value TEXT NOT NULL)")
                conn.execute("INSERT INTO assembly_probe VALUES ('same-database')")
                conn.commit()
            with closing(database.connect_existing(remaining_seconds=1)) as conn:
                assert conn.execute("SELECT value FROM assembly_probe").fetchone()[0] == "same-database"
                assert Path(conn.execute("PRAGMA database_list").fetchone()[2]) == expected
        """)],
        cwd=tmp_path,
        env={"AIOPS_DATA_DIR": str(tmp_path / "data"), "PYTHONPATH": str(root)},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
