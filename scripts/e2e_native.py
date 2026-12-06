#!/usr/bin/env python3
"""Native, Docker-free end-to-end acceptance harness.

This script reproduces the docker-compose.e2e.yml stack with local processes
so the acceptance flow can run on a workstation without a Docker engine:

* a PostgreSQL cluster (managed locally, or an existing server supplied through
  IPC_E2E_DATABASE_URL),
* docker/e2e/fake_platform.py on 127.0.0.1:18081 (in-process thread),
* docker/e2e/app.py served by uvicorn on 127.0.0.1:18000 using
  docker/e2e/config (without modifying backend/),
* the deterministic probe flow (workflow create + confirm, preflight, start,
  seat assignment, candidate flag, verdict, durable evidence), and
* an optional Playwright UI pass when a Playwright-capable interpreter and a
  browser channel (bundled Chromium or Microsoft Edge) are available.

Usage:

    python scripts/e2e_native.py
    python scripts/e2e_native.py --pg-bin C:/temp/ipc-pg/pgsql/bin
    set IPC_E2E_DATABASE_URL=postgresql://postgres@127.0.0.1:15432/ipc_e2e
    python scripts/e2e_native.py --playwright never

Exit status: 0 on PASS, 1 on FAIL, 2 on invalid environment/arguments.

Artifact paths (uvicorn log, evidence dumps, report.json, optional Playwright
output) are printed at the end and written below --artifact-root
(default: <temp>/ipc-e2e/<instance-id>).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[1]
CANDIDATE_FLAG = "flag{e2e-deterministic}"
REQUIRED_RUN_EVENTS = frozenset(
    {"assignment.started", "submission.verdict", "wp.completed", "run.finished"}
)
DEFAULT_PG_BIN = Path(r"C:\temp\ipc-pg\pgsql\bin")
DEFAULT_PGDATA = Path(r"C:\temp\ipc-pg\data-e2e")
# Session-scoped advisory lock over IPC_E2E_DATABASE_URL. The external-database
# mode resets the public schema, so concurrent acceptance runs must serialize.
E2E_DATABASE_LOCK_KEY = 7342025

APP_BOOTSTRAP = (
    "import os, pathlib, uvicorn\n"
    "import backend.core.config as _ipc_config\n"
    "_ipc_config.CONFIG_DIR = pathlib.Path(os.environ['IPC_E2E_CONFIG_DIR']).resolve()\n"
    "uvicorn.run(\n"
    "    'app:app',\n"
    "    app_dir=os.environ['IPC_E2E_APP_DIR'],\n"
    "    host=os.environ.get('IPC_E2E_APP_HOST', '127.0.0.1'),\n"
    "    port=int(os.environ['IPC_E2E_APP_PORT']),\n"
    "    log_level=os.environ.get('IPC_E2E_LOG_LEVEL', 'info'),\n"
    ")\n"
)


class HarnessFailure(RuntimeError):
    """Raised for an expected acceptance failure."""


class ProbeAbort(HarnessFailure):
    """Raised by a wait probe to stop polling immediately (real failure)."""


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _decode(raw: bytes) -> Any:
    text = raw.decode("utf-8", "replace")
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def http_request(
    method: str, url: str, payload: Any = None, timeout: float = 20.0
) -> tuple[int, Any]:
    """Perform one HTTP request, returning status and decoded body."""

    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return int(response.status), _decode(response.read())
    except HTTPError as exc:  # HTTP errors still carry a useful body
        return int(exc.code), _decode(exc.read())
    except URLError as exc:
        raise HarnessFailure(f"{method} {url} failed: {exc.reason}") from exc
    except TimeoutError as exc:
        raise HarnessFailure(f"{method} {url} timed out after {timeout:g}s") from exc


def wait_for(
    label: str,
    probe: Callable[[], Any],
    timeout: float,
    *,
    interval: float = 0.25,
    process: subprocess.Popen[Any] | None = None,
    process_label: str = "child process",
) -> Any:
    """Poll probe until it returns a truthy value, bounded by timeout."""

    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise HarnessFailure(
                f"{process_label} exited with {process.returncode} while waiting for {label}"
            )
        try:
            value = probe()
            if value:
                return value
            last = value
        except ProbeAbort:
            raise
        except Exception as exc:  # noqa: BLE001 - retried while the stack starts
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(interval)
    raise HarnessFailure(
        f"timed out after {timeout:g}s waiting for {label}; last observation: {last!r}"
    )


def file_tail(path: Path | str | None, lines: int = 80) -> str:
    if not path:
        return "(no log path)"
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"(cannot read {path}: {exc})"
    if not text:
        return f"({path} is empty)"
    return "\n".join(text[-lines:])


def port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
            return False
        except OSError:
            return True


def free_port(host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def require_port_free(host: str, port: int, label: str) -> None:
    if port_in_use(host, port):
        raise HarnessFailure(
            f"{label} port {host}:{port} is already in use; stop the previous stack "
            f"or pass a different port"
        )


def _python_has_module(command: list[str], module: str, cwd: Path, timeout: float = 25.0) -> bool:
    try:
        result = subprocess.run(
            [*command, "-c", f"import {module}; print('ok')"],
            check=False,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


# --------------------------------------------------------------------------- #
# PostgreSQL
# --------------------------------------------------------------------------- #
class PostgresCluster:
    """A locally managed PostgreSQL cluster started with pg_ctl."""

    def __init__(self, bin_dir: Path, data_dir: Path, requested_port: int) -> None:
        self.bin_dir = bin_dir
        self.data_dir = data_dir
        self.requested_port = requested_port
        self.port = requested_port
        self.log_path = data_dir.parent / f"{data_dir.name}.log"
        self.started_here = False

    def _tool(self, name: str) -> str:
        candidates = [self.bin_dir / f"{name}.exe", self.bin_dir / name]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
        raise HarnessFailure(
            f"PostgreSQL tool {name!r} was not found under {self.bin_dir}; "
            f"pass --pg-bin or IPC_E2E_PG_BIN pointing at the PostgreSQL bin directory"
        )

    def _run(
        self,
        command: list[str],
        timeout: float,
        *,
        output_path: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run one pg tool with an optional file redirect.

        pg_ctl start/stop spawn or signal the postmaster; on Windows the
        postmaster inherits any pipe handles, so capturing via PIPE would block
        the parent until the server exits. Redirect those calls to a log file.
        """

        try:
            if output_path is not None:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                with output_path.open("a", encoding="utf-8") as handle:
                    return subprocess.run(
                        command,
                        check=False,
                        stdout=handle,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout,
                    )
            return subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise HarnessFailure(
                f"command timed out after {timeout:g}s: {' '.join(command)}"
            ) from exc

    @staticmethod
    def _postmaster_port(data_dir: Path) -> int | None:
        try:
            lines = (data_dir / "postmaster.pid").read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        if len(lines) > 3:
            try:
                return int(lines[3].strip())
            except ValueError:
                return None
        return None

    def ensure(self) -> None:
        initdb = self._tool("initdb")
        pg_ctl = self._tool("pg_ctl")
        pg_isready = self._tool("pg_isready")
        self.data_dir.parent.mkdir(parents=True, exist_ok=True)
        if not (self.data_dir / "PG_VERSION").is_file():
            if self.data_dir.exists() and any(self.data_dir.iterdir()):
                raise HarnessFailure(
                    f"PGDATA {self.data_dir} exists but is not an initialised PostgreSQL "
                    f"cluster; remove it or pass a different --pgdata"
                )
            self.data_dir.mkdir(parents=True, exist_ok=True)
            initdb_log = self.data_dir.parent / f"{self.data_dir.name}-initdb.log"
            result = self._run(
                [
                    initdb,
                    "-D",
                    str(self.data_dir),
                    "-U",
                    "postgres",
                    "-A",
                    "trust",
                    "--encoding=UTF8",
                    "--locale=C",
                    "--no-sync",
                ],
                timeout=240,
                output_path=initdb_log,
            )
            if result.returncode != 0:
                raise HarnessFailure(
                    "initdb failed\n" + file_tail(initdb_log, 60)
                )

        status = self._run([pg_ctl, "-D", str(self.data_dir), "status"], timeout=60)
        if status.returncode == 0:
            self.port = self._postmaster_port(self.data_dir) or self.requested_port
            return
        if status.returncode not in (3, 4):
            print(
                f"[e2e] postgres: pg_ctl status returned {status.returncode}: "
                f"{(status.stderr or status.stdout).strip()[:400]}",
                file=sys.stderr,
            )

        stale_pid = self.data_dir / "postmaster.pid"
        if stale_pid.exists():
            stale_pid.unlink(missing_ok=True)

        self.port = (
            self.requested_port
            if not port_in_use("127.0.0.1", self.requested_port)
            else free_port("127.0.0.1")
        )
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        pg_ctl_log = self.data_dir.parent / f"{self.data_dir.name}-pg_ctl.log"
        started = self._run(
            [
                pg_ctl,
                "-D",
                str(self.data_dir),
                "-l",
                str(self.log_path),
                "-o",
                f"-p {self.port} -h 127.0.0.1",
                "-w",
                "-t",
                "90",
                "start",
            ],
            timeout=150,
            output_path=pg_ctl_log,
        )
        if started.returncode != 0:
            raise HarnessFailure(
                f"pg_ctl start failed on port {self.port}\n"
                + file_tail(self.log_path)
                + "\n"
                + file_tail(pg_ctl_log, 40)
            )
        self.started_here = True
        wait_for(
            "PostgreSQL readiness",
            lambda: self._run(
                [pg_isready, "-h", "127.0.0.1", "-p", str(self.port), "-U", "postgres"],
                timeout=15,
            ).returncode
            == 0,
            timeout=90,
            interval=0.25,
        )

    def stop(self) -> None:
        if not self.started_here:
            return
        pg_ctl = self._tool("pg_ctl")
        pg_ctl_log = self.data_dir.parent / f"{self.data_dir.name}-pg_ctl.log"
        result = self._run(
            [pg_ctl, "-D", str(self.data_dir), "-m", "fast", "-w", "-t", "60", "stop"],
            timeout=90,
            output_path=pg_ctl_log,
        )
        if result.returncode != 0:
            self._run(
                [pg_ctl, "-D", str(self.data_dir), "-m", "immediate", "-w", "-t", "60", "stop"],
                timeout=90,
                output_path=pg_ctl_log,
            )


def _psycopg():
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise HarnessFailure(
            "psycopg is required by the harness; run it with the project virtualenv "
            "interpreter (for example _venv-ipc/Scripts/python.exe scripts/e2e_native.py)"
        ) from exc
    return psycopg


def database_reachable(dsn: str) -> bool:
    try:
        with _psycopg().connect(dsn, connect_timeout=10) as connection:
            connection.execute("SELECT 1")
        return True
    except Exception:  # noqa: BLE001 - readiness check reports False on any driver error
        return False


def reset_public_schema(dsn: str) -> None:
    with _psycopg().connect(dsn, autocommit=True, connect_timeout=10) as connection:
        connection.execute("DROP SCHEMA IF EXISTS public CASCADE")
        connection.execute("CREATE SCHEMA public")
        connection.execute("GRANT ALL ON SCHEMA public TO PUBLIC")


def create_database(admin_dsn: str, name: str) -> None:
    from psycopg import sql

    with _psycopg().connect(admin_dsn, autocommit=True, connect_timeout=10) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def drop_database(admin_dsn: str, name: str) -> None:
    from psycopg import sql

    with _psycopg().connect(admin_dsn, autocommit=True, connect_timeout=10) as connection:
        connection.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def normalize_dsn(raw: str) -> str:
    value = raw.strip()
    if value.startswith("postgresql+psycopg://"):
        value = "postgresql://" + value.removeprefix("postgresql+psycopg://")
    elif value.startswith("postgres://"):
        value = "postgresql://" + value.removeprefix("postgres://")
    if not value.startswith("postgresql://"):
        raise HarnessFailure(
            "IPC_E2E_DATABASE_URL/--database-url must be a postgresql:// DSN"
        )
    return value



# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
class Harness:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.instance_id = f"e2e-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        default_artifacts = Path(tempfile.gettempdir()) / "ipc-e2e" / self.instance_id
        self.artifact_dir = (
            Path(args.artifact_root).expanduser().resolve()
            if args.artifact_root
            else default_artifacts
        )
        self.app_log_path = self.artifact_dir / "uvicorn.log"
        self.app: subprocess.Popen[Any] | None = None
        self.app_log_handle: Any = None
        self.platform: Any = None
        self.platform_thread: threading.Thread | None = None
        self.platform_log: list[str] = []
        self.platform_log_lock = threading.Lock()
        self.cluster: PostgresCluster | None = None
        self.database_lock: Any = None
        self.managed_database: tuple[str, str] | None = None
        self.database_mode = "unset"
        self.database_label = ""
        self.dsn = ""
        self.app_port = int(args.app_port)
        self.platform_port = int(args.platform_port)
        self.host = "127.0.0.1"
        self.app_url = f"http://{self.host}:{self.app_port}"
        self.platform_url = f"http://{self.host}:{self.platform_port}"
        self.stages: list[dict[str, Any]] = []
        self.report: dict[str, Any] = {}
        self.ok = False
        self.error = ""
        self.cleanup_notes: list[str] = []
        self.active_project_id: str | None = None
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._clock = time.monotonic()

    def log(self, stage: str, message: str) -> None:
        elapsed = time.monotonic() - self._clock
        print(f"[e2e] {elapsed:7.2f}s {stage}: {message}", flush=True)

    def _stage(self, name: str, fn: Callable[[], Any]) -> Any:
        self.log(name, "start")
        started = time.monotonic()
        try:
            result = fn()
        finally:
            self.stages.append(
                {"name": name, "seconds": round(time.monotonic() - started, 3)}
            )
        self.log(name, f"done ({time.monotonic() - started:.2f}s)")
        return result

    def execute(self) -> None:
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self._stage("database", self.prepare_database)
        self._stage("migrate", self.migrate)
        self._stage("platform", self.start_platform)
        self._stage("app", self.start_app)
        self._stage("probe", self.stage_probe)
        if not self.args.probe_only:
            self._stage("fixture", self.stage_fixture_evidence)
        if self.args.playwright != "never":
            self._stage("playwright", self.maybe_playwright)

    def prepare_database(self) -> None:
        external = (self.args.database_url or "").strip()
        if external:
            self.dsn = normalize_dsn(external)
            if not database_reachable(self.dsn):
                raise HarnessFailure(
                    f"cannot connect to IPC_E2E_DATABASE_URL {_redact_dsn(self.dsn)}; "
                    f"start PostgreSQL or pass a reachable DSN"
                )
            self.acquire_database_lock(float(self.args.db_lock_timeout))
            if not self.args.keep_database:
                reset_public_schema(self.dsn)
                self.log("database", "reset public schema of external database")
            self.database_mode = "external"
            parts = urlsplit(self.dsn)
            self.database_label = (
                f"external {parts.hostname}:{parts.port or 5432}{parts.path} "
                f"(schema {'kept' if self.args.keep_database else 'reset'})"
            )
            return

        bin_dir = Path(self.args.pg_bin).expanduser().resolve()
        data_dir = Path(self.args.pgdata).expanduser().resolve()
        self.cluster = PostgresCluster(bin_dir, data_dir, int(self.args.pg_port))
        self.cluster.ensure()
        admin_dsn = f"postgresql://postgres@127.0.0.1:{self.cluster.port}/postgres"
        name = f"ipc_e2e_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        create_database(admin_dsn, name)
        self.managed_database = (admin_dsn, name)
        self.dsn = f"postgresql://postgres@127.0.0.1:{self.cluster.port}/{name}"
        self.database_mode = "managed"
        self.database_label = (
            f"managed {data_dir} on 127.0.0.1:{self.cluster.port} database {name}"
        )
        self.log("database", self.database_label)

    def acquire_database_lock(self, timeout: float) -> None:
        """Serialize runs that share one external database (schema reset)."""

        dsn = self.dsn
        try:
            connection = _psycopg().connect(dsn, autocommit=True, connect_timeout=10)
        except Exception as exc:  # reported with connection context
            raise HarnessFailure(f"cannot open the e2e database lock connection: {exc}") from exc
        deadline = time.monotonic() + timeout
        while True:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(%s)", (E2E_DATABASE_LOCK_KEY,)
                )
                acquired = bool(cursor.fetchone()[0])
            if acquired:
                self.database_lock = connection
                self.log("database", "acquired e2e database advisory lock")
                return
            if time.monotonic() >= deadline:
                connection.close()
                raise HarnessFailure(
                    "another native e2e run is already using "
                    f"{_redact_dsn(dsn)} (waited {timeout:g}s for the advisory lock); "
                    "wait for it to finish or pass a different --database-url"
                )
            time.sleep(0.5)

    def release_database_lock(self) -> None:
        connection = self.database_lock
        self.database_lock = None
        if connection is None:
            return
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s)", (E2E_DATABASE_LOCK_KEY,)
                )
        except Exception as exc:  # noqa: BLE001 - lock is released on close too
            self.cleanup_notes.append(f"database lock release failed: {exc}")
        finally:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - closing a broken connection is best effort
                self.cleanup_notes.append("database lock connection close failed")

    def migrate(self) -> None:
        env = self.base_env()
        result = self.run_command(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            label="alembic upgrade head",
            timeout=240,
            env=env,
        )
        if result.returncode != 0:
            raise HarnessFailure(
                "alembic upgrade head failed\n"
                f"stdout:\n{result.stdout[-5000:]}\nstderr:\n{result.stderr[-5000:]}"
            )
        last = next(
            (line for line in reversed(result.stderr.splitlines()) if "Running upgrade" in line),
            "",
        )
        self.log("migrate", last.strip() or "alembic upgrade head -> ok")

    def base_env(self) -> dict[str, str]:
        env = dict(os.environ)
        pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + pythonpath if pythonpath else "")
        env["IPC_DATABASE_URL"] = self.dsn
        return env

    def run_command(
        self,
        command: list[str],
        *,
        label: str,
        timeout: float,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                command,
                check=False,
                cwd=str(cwd or REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise HarnessFailure(f"{label} timed out after {timeout:g}s") from exc

    def start_platform(self) -> None:
        require_port_free(self.host, self.platform_port, "fake platform")
        module_path = REPO_ROOT / "docker" / "e2e" / "fake_platform.py"
        if not module_path.is_file():
            raise HarnessFailure(f"missing fixture module: {module_path}")
        spec = importlib.util.spec_from_file_location("e2e_fake_platform", module_path)
        if spec is None or spec.loader is None:
            raise HarnessFailure(f"cannot load fixture module: {module_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.TSEC_FLAGS.clear()
        module.TSEC_ACTIVE = False
        module.TSEC_CLOSES = 0
        module.TSEC_HINTS = 0

        harness = self

        def _capture_log_message(self, fmt: str, *arguments: Any) -> None:
            try:
                request_line = arguments[0] if arguments else fmt
                status = arguments[1] if len(arguments) > 1 else ""
                line = f"{request_line} {status}".strip()
            except Exception:  # noqa: BLE001 - logging must never break the fixture
                line = fmt
            with harness.platform_log_lock:
                harness.platform_log.append(line)
                if len(harness.platform_log) > 400:
                    del harness.platform_log[:200]

        module.Handler.log_message = _capture_log_message
        try:
            server = module.ThreadingHTTPServer((self.host, self.platform_port), module.Handler)
        except OSError as exc:
            raise HarnessFailure(
                f"cannot bind fake platform on {self.host}:{self.platform_port}: {exc}"
            ) from exc
        server.daemon_threads = True
        self.platform = server
        self.platform_thread = threading.Thread(
            target=server.serve_forever, name="e2e-fake-platform", daemon=True
        )
        self.platform_thread.start()

        def _ready() -> bool:
            status, body = http_request("GET", f"{self.platform_url}/api/challenges", timeout=5)
            return status == 200 and isinstance(body, dict) and bool(body.get("data"))

        wait_for("fake platform readiness", _ready, timeout=30, interval=0.2)
        self.log("platform", f"listening on {self.platform_url}")


    def start_app(self) -> None:
        require_port_free(self.host, self.app_port, "uvicorn app")
        config_dir = REPO_ROOT / "docker" / "e2e" / "config"
        if not (config_dir / "config.yaml").is_file():
            raise HarnessFailure(f"missing fixture config: {config_dir / 'config.yaml'}")
        artifact_root = self.artifact_dir / "app-data"
        env = self.base_env()
        env.update(
            {
                "IPC_ROOT": str(REPO_ROOT),
                "IPC_ARTIFACT_ROOT": str(artifact_root),
                "IPC_INSTANCE_ID": self.instance_id,
                "IPC_ALLOW_LOCAL_SANDBOX": "1",
                "IPC_LOG_ENABLED": "true",
                "IPC_E2E_CONFIG_DIR": str(config_dir),
                "IPC_E2E_APP_DIR": str(REPO_ROOT / "docker" / "e2e"),
                "IPC_E2E_APP_PORT": str(self.app_port),
            }
        )
        self.app_log_handle = self.app_log_path.open("w", encoding="utf-8", buffering=1)
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            self.app = subprocess.Popen(
                [sys.executable, "-c", APP_BOOTSTRAP],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=self.app_log_handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise HarnessFailure(f"cannot start uvicorn: {exc}") from exc

        def _ready() -> bool:
            status, body = http_request("GET", f"{self.app_url}/health", timeout=5)
            return status == 200 and isinstance(body, dict) and body.get("status") == "ok"

        try:
            wait_for(
                "uvicorn /health",
                _ready,
                timeout=float(self.args.startup_timeout),
                interval=0.3,
                process=self.app,
                process_label="uvicorn",
            )
        except HarnessFailure as exc:
            raise HarnessFailure(
                f"uvicorn did not become healthy: {exc}\n"
                + file_tail(self.app_log_path)
            ) from exc
        self.log("app", f"healthy on {self.app_url} (log: {self.app_log_path})")

    def api(
        self, method: str, path: str, payload: Any = None, timeout: float = 30.0
    ) -> tuple[int, Any]:
        return http_request(method, f"{self.app_url}{path}", payload, timeout)

    def _expect(self, label: str, status: int, body: Any, allowed: tuple[int, ...]) -> Any:
        if status not in allowed:
            raise HarnessFailure(
                f"{label} returned HTTP {status} (expected {allowed}): "
                f"{json.dumps(body, ensure_ascii=False)[:2000]}"
            )
        return body

    def _workflow_payload(self, tag: str) -> dict[str, Any]:
        return {
            "name": f"Native E2E {tag} {self.instance_id}",
            "competition_id": f"e2e-native-{tag}-{self.instance_id}",
            "team_id": f"e2e-team-{tag}",
            "allow_private_networks": True,
            "challenges": {
                "platform": "http_json",
                "list_url": f"{self.platform_url}/api/challenges",
                "list_path": "data",
                "id_field": "id",
                "title_field": "name",
                "category_field": "category",
                "description_field": "description",
                "attachments_field": "files",
            },
            "submit": {
                "url": f"{self.platform_url}/api/submit",
                "method": "POST",
                "json_template": {"challenge_id": "{{external_id}}", "flag": "{{flag}}"},
                "success_path": "verdict",
                "success_values": ["correct"],
                "wrong_values": ["wrong"],
            },
        }

    def create_workflow(self, tag: str) -> str:
        status, body = self.api(
            "POST", "/api/ops/workflows", {"workflow": self._workflow_payload(tag)}
        )
        body = self._expect(f"create workflow ({tag})", status, body, (200, 201))
        if not isinstance(body, dict) or not body.get("id"):
            raise HarnessFailure(f"create workflow ({tag}) returned no id: {body!r}")
        workflow_id = str(body["id"])
        self.log("probe", f"workflow {workflow_id} created ({tag})")
        return workflow_id

    def confirm_workflow(self, workflow_id: str) -> None:
        status, body = self.api(
            "POST",
            f"/api/ops/workflows/{workflow_id}/confirm",
            {"confirmation_phrase": f"CONFIRM WORKFLOW {workflow_id}"},
        )
        self._expect(f"confirm workflow {workflow_id}", status, body, (200,))
        self.log("probe", f"workflow {workflow_id} confirmed")

    def preflight_workflow(self, workflow_id: str) -> dict[str, Any]:
        status, body = self.api("POST", f"/api/workflows/{workflow_id}/preflight")
        body = self._expect(f"preflight workflow {workflow_id}", status, body, (200,))
        if not isinstance(body, dict):
            raise HarnessFailure(f"preflight returned non-object: {body!r}")
        if int(body.get("challenge_count") or 0) < 1:
            raise HarnessFailure(f"preflight discovered no challenges: {body}")
        capabilities = body.get("capabilities") or {}
        if not capabilities.get("submit"):
            raise HarnessFailure(f"preflight reports no flag submission support: {body}")
        self.log(
            "probe",
            f"preflight ok: {body.get('challenge_count')} challenge(s), "
            f"submit={capabilities.get('submit')}",
        )
        return body

    def start_workflow(self, workflow_id: str, tag: str) -> str:
        status, body = self.api(
            "POST",
            f"/api/workflows/{workflow_id}/start",
            {"idempotency_key": f"e2e-native-{tag}-{uuid.uuid4().hex}"},
        )
        body = self._expect(f"start workflow {workflow_id}", status, body, (200, 201))
        try:
            run_id = str(body["run"]["id"])
        except (KeyError, TypeError) as exc:
            raise HarnessFailure(f"start workflow returned no run id: {body!r}") from exc
        self.log("probe", f"run {run_id} started from workflow {workflow_id} ({tag})")
        return run_id

    def run_snapshot(self, run_id: str) -> dict[str, Any]:
        status, body = self.api("GET", f"/api/runs/{run_id}")
        body = self._expect(f"get run {run_id}", status, body, (200,))
        if not isinstance(body, dict):
            raise HarnessFailure(f"run snapshot is not an object: {body!r}")
        return body

    def wait_assignment(self, run_id: str, timeout: float) -> dict[str, Any]:
        def _probe() -> dict[str, Any] | None:
            snapshot = self.run_snapshot(run_id)
            for challenge in snapshot.get("challenges") or []:
                assignments = [
                    item
                    for item in (challenge.get("assignments") or [])
                    if item.get("role") != "wp"
                ]
                if assignments:
                    return {
                        "challenge": challenge,
                        "assignment": assignments[0],
                        "snapshot": snapshot,
                    }
            return None

        return wait_for("Member seat assignment", _probe, timeout=timeout, interval=0.25)

    def project_log_errors(self, project_id: str | None = None) -> list[str]:
        log_dir = self.artifact_dir / "app-data" / "logs" / "project_logs"
        if not log_dir.is_dir():
            return []
        files = sorted(
            log_dir.glob("*.jsonl"), key=lambda path: path.stat().st_mtime, reverse=True
        )
        findings: list[str] = []
        for path in files[:6]:
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines[-300:]:
                if "member_task_failed" not in line and "member_crash" not in line:
                    continue
                if project_id and project_id not in line:
                    continue
                findings.append(f"{path.name}: {line[:1500]}")
        return findings[-10:]

    def wait_solved(
        self,
        run_id: str,
        timeout: float,
        *,
        check_member_failure: bool = False,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        def _probe() -> dict[str, Any] | None:
            snapshot = self.run_snapshot(run_id)
            if check_member_failure:
                current_project = project_id
                if not current_project:
                    for challenge in snapshot.get("challenges") or []:
                        if challenge.get("project_id"):
                            current_project = str(challenge["project_id"])
                            break
                # Only this run's project matters: earlier runs in the same
                # artifact tree keep their own (often expected) errors.
                failures = (
                    self.project_log_errors(current_project) if current_project else []
                )
                if failures:
                    raise ProbeAbort(
                        "scripted Member failed before producing a verdict:\n"
                        + "\n".join(failures)
                    )
            if any(
                challenge.get("state") == "solved"
                for challenge in snapshot.get("challenges") or []
            ):
                return snapshot
            return None

        return wait_for("challenge verdict/solved state", _probe, timeout=timeout, interval=0.25)

    def submit_candidate(
        self,
        run_id: str,
        challenge: dict[str, Any],
        assignment: dict[str, Any],
        *,
        evidence: str,
    ) -> dict[str, Any]:
        payload = {
            "run_id": run_id,
            "session_id": assignment["session_id"],
            "flag": CANDIDATE_FLAG,
            "evidence": evidence,
            "instance_generation": int(challenge.get("instance_generation") or 0),
        }
        status, body = self.api(
            "POST", f"/api/challenges/{challenge['id']}/candidates", payload, timeout=30
        )
        self._expect("submit candidate flag", status, body, (202,))
        self.log(
            "probe",
            f"candidate accepted (HTTP {status}) for session {assignment['session_id']}",
        )
        return body if isinstance(body, dict) else {"raw": body}

    def evidence(self, run_id: str) -> dict[str, Any]:
        status, body = self.api("GET", f"/e2e/runs/{run_id}/evidence")
        body = self._expect(f"get evidence for run {run_id}", status, body, (200,))
        if not isinstance(body, dict):
            raise HarnessFailure(f"evidence is not an object: {body!r}")
        return body

    @staticmethod
    def run_event_kinds(evidence: dict[str, Any]) -> set[str]:
        return {
            str(event.get("kind"))
            for event in (evidence.get("run_events") or [])
            if isinstance(event, dict)
        }

    def closeout_ready(self, evidence: dict[str, Any]) -> tuple[bool, str]:
        kinds = self.run_event_kinds(evidence)
        missing = REQUIRED_RUN_EVENTS - kinds
        if missing:
            return False, f"missing run events {sorted(missing)}"
        jobs = evidence.get("wp_jobs") or []
        if not jobs:
            return False, "no writeup job"
        bad_jobs = [job for job in jobs if job.get("status") != "done"]
        if bad_jobs:
            return False, f"writeup jobs not done: {bad_jobs}"
        if int(evidence.get("collaboration_backlog") or 0) != 0:
            return False, f"collaboration backlog {evidence.get('collaboration_backlog')}"
        active = [
            assignment
            for assignment in (evidence.get("assignments") or [])
            if assignment.get("released_at") is None
        ]
        if active:
            return False, f"{len(active)} assignment(s) still active"
        return True, ""

    def wait_closeout(self, run_id: str, timeout: float) -> dict[str, Any]:
        last_reason = ""

        def _probe() -> dict[str, Any] | None:
            nonlocal last_reason
            evidence = self.evidence(run_id)
            ready, reason = self.closeout_ready(evidence)
            last_reason = reason
            return evidence if ready else None

        try:
            return wait_for("run closeout evidence", _probe, timeout=timeout, interval=0.3)
        except HarnessFailure as exc:
            raise HarnessFailure(f"{exc} (last closeout reason: {last_reason})") from exc

    def session_events(self, session_id: str) -> list[dict[str, Any]]:
        status, body = self.api("GET", f"/api/sessions/{session_id}/events?limit=500")
        body = self._expect(f"get session events {session_id}", status, body, (200,))
        events = body.get("events") if isinstance(body, dict) else None
        if not isinstance(events, list):
            raise HarnessFailure(f"session events for {session_id} were not a list: {body!r}")
        return events


    # -- acceptance stages ------------------------------------------------ #
    def stage_probe(self) -> None:
        """Probe flow: create/confirm/preflight/start/candidate/verdict/evidence."""

        workflow_id = self.create_workflow("probe")
        self.confirm_workflow(workflow_id)
        preflight = self.preflight_workflow(workflow_id)
        run_id = self.start_workflow(workflow_id, "probe")
        seat = self.wait_assignment(run_id, timeout=float(self.args.operation_timeout))
        challenge = seat["challenge"]
        assignment = seat["assignment"]
        self.active_project_id = challenge.get("project_id") or None
        self.log(
            "probe",
            f"seat assigned: challenge={challenge['id']} member={assignment.get('member')} "
            f"session={assignment.get('session_id')}",
        )
        queued = self.submit_candidate(
            run_id,
            challenge,
            assignment,
            evidence="native deterministic acceptance candidate",
        )
        snapshot = self.wait_solved(run_id, timeout=float(self.args.operation_timeout))
        solved = [
            item for item in snapshot.get("challenges") or [] if item.get("state") == "solved"
        ]
        if not solved:
            raise HarnessFailure(f"no challenge reached solved state: {snapshot}")
        self.log("probe", f"run {run_id} solved challenge {solved[0]['id']}")

        evidence = self.wait_closeout(run_id, timeout=float(self.args.operation_timeout))
        self._write_json("probe-evidence.json", evidence)
        self._write_json("probe-run-snapshot.json", snapshot)

        if not evidence.get("assignments"):
            raise HarnessFailure("probe evidence has no seat assignments")
        if not evidence.get("wp_jobs"):
            raise HarnessFailure("probe evidence has no writeup job")
        if not evidence.get("run_events"):
            raise HarnessFailure("probe evidence has no run events")

        self.report["probe"] = {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "challenge_id": solved[0]["id"],
            "session_id": assignment.get("session_id"),
            "member": assignment.get("member"),
            "preflight_challenges": preflight.get("challenge_count"),
            "candidate": {
                "status": 202,
                "id": queued.get("id"),
                "status_value": queued.get("status"),
            },
            "solved": True,
            "run_event_kinds": sorted(self.run_event_kinds(evidence)),
            "tool_names": sorted({str(name) for name in (evidence.get("tool_names") or [])}),
            "tool_result_count": len(evidence.get("tool_results") or []),
            "wp_jobs": evidence.get("wp_jobs"),
            "collaboration_backlog": evidence.get("collaboration_backlog"),
        }

    def stage_fixture_evidence(self) -> None:
        """A second run proves the scripted Member's sandbox and MCP evidence."""

        workflow_id = self.create_workflow("fixture")
        self.confirm_workflow(workflow_id)
        self.preflight_workflow(workflow_id)
        run_id = self.start_workflow(workflow_id, "fixture")
        seat = self.wait_assignment(run_id, timeout=float(self.args.operation_timeout))
        self.active_project_id = seat["challenge"].get("project_id") or None
        self.log(
            "fixture",
            f"seat assigned: challenge={seat['challenge']['id']} "
            f"session={seat['assignment'].get('session_id')} "
            f"(no external candidate: scripted Member solves)",
        )
        snapshot = self.wait_solved(
            run_id,
            timeout=float(self.args.operation_timeout),
            check_member_failure=True,
            project_id=seat["challenge"].get("project_id"),
        )
        evidence = self.wait_closeout(run_id, timeout=float(self.args.operation_timeout))
        self._write_json("fixture-evidence.json", evidence)
        self._write_json("fixture-run-snapshot.json", snapshot)

        serialized = json.dumps(evidence, ensure_ascii=False)
        missing_markers = [
            marker
            for marker in ("e2e-sandbox-command-ok", "memory_catalog")
            if marker not in serialized
        ]
        if missing_markers:
            raise HarnessFailure(
                f"scripted Member evidence is incomplete; missing {missing_markers}\n"
                + file_tail(self.app_log_path, 120)
            )
        tool_names = {str(name) for name in (evidence.get("tool_names") or [])}
        if "bash" not in tool_names:
            raise HarnessFailure(f"session transcript has no bash tool call: {sorted(tool_names)}")
        # The MCP dispatch is recorded under the generic "mcp_tool" name in some
        # backends and under the concrete tool name in others; the serialized
        # evidence must name the fixture's memory_catalog either way.
        if "memory_catalog" not in serialized and not any(
            "memory_catalog" in name for name in tool_names
        ):
            raise HarnessFailure(
                f"session transcript has no memory_catalog tool call: {sorted(tool_names)}"
            )
        if not any(name in {"mcp_tool", "memory_catalog"} for name in tool_names):
            raise HarnessFailure(
                "session transcript has no MCP tool dispatch: " + str(sorted(tool_names))
            )

        sessions: dict[str, Any] = {}
        event_kinds: set[str] = set()
        empty_sessions: list[str] = []
        primary_session = str(seat["assignment"].get("session_id"))
        for assignment in evidence.get("assignments") or []:
            session_id = str(assignment.get("session_id"))
            if session_id in sessions:
                continue
            events = self.session_events(session_id)
            kinds = {str(event.get("kind")) for event in events}
            sessions[session_id] = {
                "role": assignment.get("role"),
                "member": assignment.get("member"),
                "events": len(events),
                "kinds": sorted(kinds),
            }
            if events:
                event_kinds.update(kinds)
            else:
                empty_sessions.append(session_id)
        if empty_sessions:
            # A helper seat can be registered and released before its transcript
            # ever starts; the primary solver transcript is the required proof.
            self.log(
                "fixture",
                f"note: {len(empty_sessions)} seat session(s) had no transcript "
                f"events: {empty_sessions}",
            )
        primary = sessions.get(primary_session)
        if not primary or not primary["events"]:
            raise HarnessFailure(
                f"primary session {primary_session} has no transcript events: {sessions}"
            )
        if not {"tool_call", "tool_result"} & event_kinds:
            raise HarnessFailure(
                f"session transcript has no tool events: {sorted(event_kinds)}"
            )
        self._write_json("fixture-sessions.json", sessions)

        self.report["fixture_evidence"] = {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "challenge_id": seat["challenge"]["id"],
            "session_id": seat["assignment"].get("session_id"),
            "solved": True,
            "sandbox_marker": True,
            "memory_catalog": True,
            "tool_names": sorted(tool_names),
            "run_event_kinds": sorted(self.run_event_kinds(evidence)),
            "wp_jobs": evidence.get("wp_jobs"),
            "collaboration_backlog": evidence.get("collaboration_backlog"),
            "sessions": sessions,
            "empty_sessions": empty_sessions,
        }

    # -- optional Playwright ---------------------------------------------- #
    def _playwright_python(self) -> list[str] | None:
        configured = os.environ.get("IPC_E2E_PLAYWRIGHT_PYTHON", "").strip()
        candidates: list[list[str]] = []
        if configured:
            candidates.append([configured])
        candidates.extend(
            [
                [sys.executable],
                ["py", "-3.13"],
                ["python"],
                ["python3"],
            ]
        )
        seen: set[tuple[str, ...]] = set()
        for candidate in candidates:
            key = tuple(candidate)
            if key in seen:
                continue
            seen.add(key)
            if _python_has_module(candidate, "playwright.sync_api", REPO_ROOT):
                return candidate
        return None

    @staticmethod
    def _edge_executable() -> Path | None:
        candidates = [
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None

    def maybe_playwright(self) -> None:
        mode = self.args.playwright
        script = REPO_ROOT / "scripts" / "playwright_e2e.py"
        if not script.is_file():
            self.report["playwright"] = {
                "status": "skipped",
                "reason": "scripts/playwright_e2e.py missing",
            }
            self.log("playwright", "skipped: scripts/playwright_e2e.py missing")
            return
        python = self._playwright_python()
        if python is None:
            reason = "no Python interpreter with the playwright module is available"
            if mode == "require":
                raise HarnessFailure(reason)
            self.report["playwright"] = {"status": "skipped", "reason": reason}
            self.log("playwright", f"skipped: {reason}")
            return
        browsers_path = Path(
            os.environ.get(
                "PLAYWRIGHT_BROWSERS_PATH",
                str(Path.home() / "AppData" / "Local" / "ms-playwright"),
            )
        )
        has_bundled = browsers_path.is_dir() and any(browsers_path.iterdir())
        channel = os.environ.get("IPC_PLAYWRIGHT_CHANNEL", "").strip()
        executable = os.environ.get("IPC_PLAYWRIGHT_EXECUTABLE", "").strip()
        if not channel and not executable and not has_bundled:
            edge = self._edge_executable()
            if edge is not None:
                # Hand Playwright the absolute executable instead of the msedge
                # channel: channel resolution needs PROGRAMFILES(X86), which a
                # trimmed environment may not export.
                executable = str(edge)
        if not channel and not executable and not has_bundled:
            reason = "no bundled Chromium, Microsoft Edge or IPC_PLAYWRIGHT_EXECUTABLE found"
            if mode == "require":
                raise HarnessFailure(reason)
            self.report["playwright"] = {"status": "skipped", "reason": reason}
            self.log("playwright", f"skipped: {reason}")
            return
        browser_mode = channel or ("msedge-executable" if executable else "bundled-chromium")

        artifact = self.artifact_dir / "playwright"
        artifact.mkdir(parents=True, exist_ok=True)
        env = self.base_env()
        env.update(
            {
                "IPC_E2E_BASE_URL": self.app_url,
                "IPC_E2E_ARTIFACT_DIR": str(artifact),
                "IPC_E2E_PLATFORM_BASE": self.platform_url,
            }
        )
        if channel:
            env["IPC_PLAYWRIGHT_CHANNEL"] = channel
        if executable:
            env["IPC_PLAYWRIGHT_EXECUTABLE"] = executable
        log_path = artifact / "playwright.log"
        self.log(
            "playwright",
            f"running {script.name} with {python[0]} (browser={browser_mode})",
        )
        with log_path.open("w", encoding="utf-8") as handle:
            try:
                result = subprocess.run(
                    [*python, str(script)],
                    check=False,
                    cwd=str(REPO_ROOT),
                    env=env,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    timeout=float(self.args.playwright_timeout),
                )
                returncode = result.returncode
            except subprocess.TimeoutExpired:
                returncode = -1
        result_json = artifact / "result.json"
        detail: Any = None
        if result_json.is_file():
            try:
                detail = json.loads(result_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                detail = None
        passed = returncode == 0 and isinstance(detail, dict) and detail.get("ok") is True
        record = {
            "status": "passed" if passed else "failed",
            "returncode": returncode,
            "channel": browser_mode,
            "artifact_dir": str(artifact),
            "error": (detail or {}).get("error") if isinstance(detail, dict) else None,
        }
        self.report["playwright"] = record
        if passed:
            self.log("playwright", f"passed (artifacts: {artifact})")
            return
        message = (
            f"Playwright UI pass failed (rc={returncode}); see {log_path}\n"
            + file_tail(log_path, 60)
        )
        if mode == "require":
            raise HarnessFailure(message)
        self.log("playwright", "WARN " + message.replace("\n", " | ")[:1500])


    # -- report / diagnostics --------------------------------------------- #
    def _write_json(self, name: str, payload: Any) -> Path:
        path = self.artifact_dir / name
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def fail(self, message: str) -> None:
        self.ok = False
        self.error = message
        print(f"\n[e2e] FAIL: {message}", file=sys.stderr, flush=True)
        if self.app is not None:
            print(
                f"\n[e2e] --- uvicorn log tail ({self.app_log_path}) ---\n"
                + file_tail(self.app_log_path, 120),
                file=sys.stderr,
                flush=True,
            )
        with self.platform_log_lock:
            platform_tail = self.platform_log[-40:]
        if platform_tail:
            print(
                "\n[e2e] --- fake_platform request tail ---\n" + "\n".join(platform_tail),
                file=sys.stderr,
                flush=True,
            )
        findings = self.project_log_errors(self.active_project_id)
        if findings:
            print(
                "\n[e2e] --- member/project log failures ---\n" + "\n".join(findings[-6:]),
                file=sys.stderr,
                flush=True,
            )

    def cleanup(self) -> None:
        app = self.app
        self.app = None
        if app is not None and app.poll() is None:
            try:
                app.terminate()
                app.wait(timeout=15)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(app.pid)],
                            check=False,
                            capture_output=True,
                            text=True,
                            timeout=30,
                            stdin=subprocess.DEVNULL,
                        )
                    else:
                        app.kill()
                        app.wait(timeout=10)
                except (OSError, subprocess.SubprocessError):
                    pass
            self.cleanup_notes.append("stopped uvicorn")
        if self.app_log_handle is not None:
            try:
                self.app_log_handle.close()
            except OSError:
                pass
            self.app_log_handle = None
        if self.platform is not None:
            try:
                self.platform.shutdown()
                self.platform.server_close()
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the verdict
                self.cleanup_notes.append(f"fake platform shutdown failed: {exc}")
            if self.platform_thread is not None:
                self.platform_thread.join(timeout=10)
            self.platform = None
            self.cleanup_notes.append("stopped fake platform")
        if self.managed_database is not None:
            admin_dsn, name = self.managed_database
            if not self.args.keep_database:
                try:
                    drop_database(admin_dsn, name)
                    self.cleanup_notes.append(f"dropped database {name}")
                except Exception as exc:  # noqa: BLE001 - cleanup is best effort
                    self.cleanup_notes.append(f"drop database {name} failed: {exc}")
            else:
                self.cleanup_notes.append(f"kept database {name}")
        self.release_database_lock()
        if self.cluster is not None:
            if self.args.keep_cluster:
                self.cleanup_notes.append("kept PostgreSQL cluster")
            else:
                try:
                    self.cluster.stop()
                    self.cleanup_notes.append("stopped PostgreSQL cluster")
                except Exception as exc:  # noqa: BLE001 - cleanup is best effort
                    self.cleanup_notes.append(f"stop PostgreSQL failed: {exc}")

    def write_report(self) -> None:
        self.report.update(
            {
                "ok": self.ok,
                "error": self.error,
                "instance_id": self.instance_id,
                "started_at": self.started_at,
                "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "elapsed_seconds": round(time.monotonic() - self._clock, 2),
                "python": sys.executable,
                "database": {
                    "mode": self.database_mode,
                    "label": self.database_label,
                    "dsn": _redact_dsn(self.dsn),
                },
                "app": {
                    "base_url": self.app_url,
                    "artifact_root": str(self.artifact_dir / "app-data"),
                    "log": str(self.app_log_path),
                },
                "platform": {"base_url": self.platform_url},
                "stages": self.stages,
                "cleanup": self.cleanup_notes,
            }
        )
        self._write_json("report.json", self.report)

    def print_pass(self) -> None:
        probe = self.report.get("probe") or {}
        fixture = self.report.get("fixture_evidence") or {}
        playwright = self.report.get("playwright") or {}
        print(flush=True)
        print("[e2e] PASS native end-to-end acceptance", flush=True)
        print(f"[e2e]   app        {self.app_url}", flush=True)
        print(f"[e2e]   platform   {self.platform_url}", flush=True)
        print(f"[e2e]   database   {self.database_label}", flush=True)
        print(
            f"[e2e]   probe      run={probe.get('run_id')} candidate=202 solved=yes "
            f"run_events={len(probe.get('run_event_kinds') or [])} "
            f"wp_jobs={len(probe.get('wp_jobs') or [])}",
            flush=True,
        )
        if fixture:
            print(
                f"[e2e]   fixture    run={fixture.get('run_id')} sandbox=yes "
                f"memory_catalog=yes tool_calls={len(fixture.get('tool_names') or [])} "
                f"wp_jobs={len(fixture.get('wp_jobs') or [])}",
                flush=True,
            )
        suffix = f" ({playwright.get('reason')})" if playwright.get("reason") else ""
        print(
            f"[e2e]   playwright {playwright.get('status', 'skipped')}{suffix}",
            flush=True,
        )
        print(f"[e2e]   artifacts  {self.artifact_dir}", flush=True)
        print(f"[e2e]   report     {self.artifact_dir / 'report.json'}", flush=True)


def _redact_dsn(dsn: str) -> str:
    if not dsn:
        return ""
    try:
        parts = urlsplit(dsn)
    except ValueError:
        return "postgresql://<redacted>"
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port else ""
    return f"postgresql://{parts.username or 'postgres'}@{host}{port}{parts.path}"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Native (Docker-free) end-to-end acceptance harness for IPC_CTFAgent."
    )
    parser.add_argument(
        "--pg-bin",
        default=os.environ.get("IPC_E2E_PG_BIN", str(DEFAULT_PG_BIN)),
        help="PostgreSQL bin directory containing initdb/pg_ctl (env IPC_E2E_PG_BIN)",
    )
    parser.add_argument(
        "--pgdata",
        default=os.environ.get("IPC_E2E_PGDATA", str(DEFAULT_PGDATA)),
        help="managed PostgreSQL data directory (env IPC_E2E_PGDATA)",
    )
    parser.add_argument(
        "--pg-port",
        type=int,
        default=int(os.environ.get("IPC_E2E_PG_PORT", "15433")),
        help="managed PostgreSQL port (default 15433)",
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("IPC_E2E_DATABASE_URL", ""),
        help=(
            "use an existing PostgreSQL server instead of managing a cluster; the public "
            "schema is reset before alembic runs (env IPC_E2E_DATABASE_URL)"
        ),
    )
    parser.add_argument(
        "--app-port",
        type=int,
        default=int(os.environ.get("IPC_E2E_APP_PORT", "18000")),
        help="uvicorn port (default 18000)",
    )
    parser.add_argument(
        "--platform-port",
        type=int,
        default=int(os.environ.get("IPC_E2E_PLATFORM_PORT", "18081")),
        help="fake platform port (default 18081)",
    )
    parser.add_argument(
        "--db-lock-timeout",
        type=float,
        default=float(os.environ.get("IPC_E2E_DB_LOCK_TIMEOUT", "600")),
        help=(
            "seconds to wait for the advisory lock that serializes runs sharing "
            "IPC_E2E_DATABASE_URL (default 600)"
        ),
    )
    parser.add_argument(
        "--artifact-root",
        default=os.environ.get("IPC_E2E_ARTIFACT_ROOT", ""),
        help="artifact directory (default <temp>/ipc-e2e/<instance-id>)",
    )
    parser.add_argument("--startup-timeout", type=float, default=120.0)
    parser.add_argument(
        "--operation-timeout",
        type=float,
        default=120.0,
        help="timeout for assignment/verdict/evidence phases",
    )
    parser.add_argument(
        "--playwright",
        choices=("auto", "never", "require"),
        default=os.environ.get("IPC_E2E_PLAYWRIGHT_MODE", "never"),
        help=(
            "optional Playwright UI pass: never (default), auto (warn on failure), "
            "require (fail on failure)"
        ),
    )
    parser.add_argument("--playwright-timeout", type=float, default=1200.0)
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="skip the scripted-Member fixture evidence run",
    )
    parser.add_argument(
        "--keep-database",
        action="store_true",
        help="do not drop the managed database / do not reset the external schema",
    )
    parser.add_argument(
        "--keep-cluster",
        action="store_true",
        help="leave a managed PostgreSQL cluster running after the run",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    harness = Harness(args)
    exit_code = 1
    try:
        harness.execute()
        harness.ok = True
        exit_code = 0
    except HarnessFailure as exc:
        harness.fail(str(exc))
        exit_code = 1
    except KeyboardInterrupt:
        harness.fail("interrupted")
        exit_code = 130
    except Exception as exc:  # noqa: BLE001 - report every unexpected failure
        harness.fail(f"unexpected {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        exit_code = 1
    finally:
        try:
            harness.cleanup()
        except Exception as exc:  # noqa: BLE001 - cleanup is best effort
            harness.cleanup_notes.append(f"cleanup error: {exc}")
        try:
            harness.write_report()
        except Exception as exc:  # noqa: BLE001 - a report failure must not mask the verdict
            print(f"[e2e] WARN could not write report: {exc}", file=sys.stderr)
    if harness.ok:
        harness.print_pass()
    else:
        print(f"\n[e2e] FAILED: {harness.error}", file=sys.stderr, flush=True)
        print(f"[e2e] artifacts: {harness.artifact_dir}", file=sys.stderr, flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

