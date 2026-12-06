"""Acceptance entry point for the native (Docker-free) end-to-end harness.

Run with::

    python -m pytest tests/test_e2e_native.py -q

The test is skipped unless IPC_E2E_PG_BIN points at a PostgreSQL bin
directory. It then invokes scripts/e2e_native.py as a subprocess so the
harness can own its database, platform fixture, uvicorn process and cleanup
exactly like the operator-facing command.

Useful environment overrides (all inherited by the harness):

* IPC_E2E_DATABASE_URL  - use an existing PostgreSQL server instead of a
  managed cluster; the harness resets the public schema before migrating.
* IPC_E2E_PGDATA / IPC_E2E_PG_PORT - managed cluster data dir and port.
* IPC_E2E_PLAYWRIGHT_MODE - auto (default), never or require.
* IPC_E2E_TEST_ARTIFACT_ROOT - keep harness artifacts in a known directory.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "scripts" / "e2e_native.py"

pytestmark = pytest.mark.e2e


def test_native_end_to_end_acceptance() -> None:
    pg_bin = os.environ.get("IPC_E2E_PG_BIN", "").strip()
    if not pg_bin:
        pytest.skip(
            "set IPC_E2E_PG_BIN to the PostgreSQL bin directory to run the native e2e"
        )
    if not HARNESS.is_file():
        pytest.fail(f"missing native e2e harness: {HARNESS}")

    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(ROOT))
    command = [sys.executable, str(HARNESS), "--pg-bin", pg_bin]
    artifact_root = os.environ.get("IPC_E2E_TEST_ARTIFACT_ROOT", "").strip()
    if artifact_root:
        command.extend(["--artifact-root", artifact_root])

    result = subprocess.run(
        command,
        check=False,
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        stdin=subprocess.DEVNULL,
    )
    print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)
    assert result.returncode == 0, (
        f"native e2e harness failed (rc={result.returncode})\n"
        f"--- harness stdout ---\n{result.stdout[-12000:]}\n"
        f"--- harness stderr ---\n{result.stderr[-12000:]}"
    )

