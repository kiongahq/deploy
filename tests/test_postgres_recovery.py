"""Rehearse tenant checks on an isolated PostgreSQL socket. No inherited PG settings."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = Path(os.environ.get("KIONGA_SRC") or ROOT.parent).resolve()
FIXTURES = ROOT / "kind/ci/rehearsal"


def test_postgres_recovery_includes_tenant_isolation():
    script = (ROOT / "scripts/rehearse-release.sh").read_text()
    assert script.index("seed-tenants.sql") < script.index("pg_dump")
    assert script.index("pg_restore") < script.index("check-tenants.sql")
    assert "-d rehearsal_restore" in script.split("pg_restore", 1)[1].split("check-tenants.sql")[0]


@pytest.mark.parametrize(("policy", "expected_error"), [
    ("FOR SELECT USING (true)", "unexpected tenant data"),
    ("FOR INSERT WITH CHECK (true)", "cross-tenant insert succeeded"),
])
def test_restore_preserves_data_and_rejects_extra_access(policy, expected_error):
    """Never accept a database URL or touch a running server."""
    bindir = None
    if shutil.which("pg_config"):
        bindir = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    if not bindir or not (bindir / "initdb").is_file():
        if os.environ.get("KIONGA_REQUIRE_POSTGRES_DRILL") == "1":
            pytest.fail("install PostgreSQL server tools including pg_config and initdb")
        pytest.skip("PostgreSQL server tools required")
    # Keep the Unix socket path short on macOS.
    with tempfile.TemporaryDirectory(dir="/tmp") as work:
        env = {"HOME": work, "PGHOST": work, "PGUSER": "kionga", "PGDATA": f"{work}/pg",
               "PATH": f"{bindir}:/usr/bin:/bin", "LC_ALL": "C"}

        def run(*args, check=True):
            result = subprocess.run(args, cwd=work, env=env, text=True, capture_output=True)
            if check:
                assert result.returncode == 0, result.stderr
            return result

        def sql(db, name, check=True):
            return run("psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", db, "-f", str(name), check=check)

        run("initdb", "-U", "kionga", "--auth-local=trust", "--auth-host=reject")
        run("pg_ctl", "-w", "-l", "server.log", "-o", f"-h '' -k {work}", "start")
        try:
            run("createdb", "kionga")
            sql("kionga", SRC / "platform/go/internal/store/migrations/001_initial.sql")
            sql("kionga", FIXTURES / "seed-tenants.sql")
            run("pg_dump", "-Fc", "-d", "kionga", "-f", "rehearsal.dump")
            run("createdb", "rehearsal_restore")
            run("pg_restore", "--exit-on-error", "--single-transaction", "-d", "rehearsal_restore",
                "rehearsal.dump")
            probe = FIXTURES / "check-tenants.sql"
            assert "PASS" in sql("rehearsal_restore", probe).stdout
            wrong_target = sql("kionga", probe, check=False)
            assert wrong_target.returncode and "wrong rehearsal database" in wrong_target.stderr
            # A second permissive policy must not produce a green rehearsal.
            run("psql", "-X", "-d", "rehearsal_restore", "-c",
                f"CREATE POLICY bad_access ON platform_resources {policy}")
            failure = sql("rehearsal_restore", probe, check=False)
            assert failure.returncode and expected_error in failure.stderr
        finally:
            run("pg_ctl", "-w", "-m", "fast", "stop")
