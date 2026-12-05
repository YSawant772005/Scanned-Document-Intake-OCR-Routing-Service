from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from sqlalchemy import create_engine, text

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TABLES = (
    "documents",
    "jobs",
    "pages",
    "processing_attempts",
    "outbox_events",
    "admission_state",
)


def _run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    stdin_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        cmd,
        cwd=str(PROJECT_ROOT),
        env=env,
        input=stdin_bytes,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout: {stdout}\nstderr: {stderr}"
        )
    return proc


def _is_compose_service_running(compose_service: str) -> bool:
    if not shutil.which("docker"):
        return False
    proc = _run_cmd(
        ["docker", "compose", "ps", "--status", "running", "--services"],
        check=False,
    )
    if proc.returncode != 0:
        return False
    running = {
        line.strip()
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    }
    return compose_service in running


def _resolve_backend(mode: str, *, host: str, compose_service: str) -> str:
    if mode == "never":
        return "local"
    if mode == "always":
        return "docker"
    if host in ("127.0.0.1", "localhost") and _is_compose_service_running(compose_service):
        return "docker"
    if shutil.which("pg_dump") and shutil.which("psql"):
        return "local"
    return "docker"


def _dump_db(
    backend: str,
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    db_name: str,
    compose_service: str,
    dump_path: Path,
) -> None:
    if backend == "local":
        env = os.environ.copy()
        env["PGPASSWORD"] = password
        proc = _run_cmd(
            [
                "pg_dump",
                "-h",
                host,
                "-p",
                str(port),
                "-U",
                user,
                "--no-owner",
                "--no-privileges",
                "-d",
                db_name,
            ],
            env=env,
        )
        dump_path.write_bytes(proc.stdout)
        return

    proc = _run_cmd(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "-e",
            f"PGPASSWORD={password}",
            compose_service,
            "pg_dump",
            "-h",
            "127.0.0.1",
            "-p",
            "5432",
            "-U",
            user,
            "--no-owner",
            "--no-privileges",
            "-d",
            db_name,
        ]
    )
    dump_path.write_bytes(proc.stdout)


def _exec_psql(
    backend: str,
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    db_name: str,
    compose_service: str,
    sql: str | None = None,
    sql_file: Path | None = None,
) -> None:
    stdin_bytes = sql_file.read_bytes() if sql_file is not None else None
    if backend == "local":
        env = os.environ.copy()
        env["PGPASSWORD"] = password
        cmd = [
            "psql",
            "-h",
            host,
            "-p",
            str(port),
            "-U",
            user,
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db_name,
        ]
        if sql is not None:
            cmd.extend(["-c", sql])
        _run_cmd(cmd, env=env, stdin_bytes=stdin_bytes)
        return

    cmd = [
        "docker",
        "compose",
        "exec",
        "-T",
        "-e",
        f"PGPASSWORD={password}",
        compose_service,
        "psql",
        "-h",
        "127.0.0.1",
        "-p",
        "5432",
        "-U",
        user,
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db_name,
    ]
    if sql is not None:
        cmd.extend(["-c", sql])
    _run_cmd(cmd, stdin_bytes=stdin_bytes)


def _collect_row_counts(url: str) -> dict[str, int]:
    engine = create_engine(url, connect_args={"prepare_threshold": None})
    try:
        counts: dict[str, int] = {}
        with engine.connect() as conn:
            for table in EXPECTED_TABLES:
                val = conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
                counts[table] = int(val)
        return counts
    finally:
        engine.dispose()


def _verify_alembic_head(url: str) -> tuple[str, str]:
    env = os.environ.copy()
    env["DATABASE_DIRECT_URL"] = url
    env["DATABASE_SYNC_URL"] = url

    cur_proc = _run_cmd([sys.executable, "-m", "alembic", "current"], env=env)
    heads_proc = _run_cmd([sys.executable, "-m", "alembic", "heads"], env=env)

    cur_out = cur_proc.stdout.decode("utf-8", errors="replace").strip()
    heads_out = heads_proc.stdout.decode("utf-8", errors="replace").strip()

    cur_rev = cur_out.splitlines()[-1].split()[0] if cur_out else ""
    head_rev = heads_out.splitlines()[-1].split()[0] if heads_out else ""
    if not cur_rev or not head_rev or cur_rev != head_rev:
        raise RuntimeError(
            f"Alembic revision mismatch on restored DB: current={cur_out!r}, heads={heads_out!r}"
        )
    return cur_rev, head_rev


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify pg_dump backup and clean-DB restore parity for AP-0086."
    )
    parser.add_argument("--host", default=os.getenv("PG_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PG_HOST_PORT", "15432")))
    parser.add_argument("--user", default=os.getenv("PG_USER", "app_user"))
    parser.add_argument("--password", default=os.getenv("PG_PASSWORD", "app_password"))
    parser.add_argument("--db", default=os.getenv("PG_DB", "ap0086"))
    parser.add_argument("--compose-service", default="postgres")
    parser.add_argument(
        "--use-docker",
        choices=("auto", "always", "never"),
        default="auto",
        help="Use local pg_dump/psql or docker compose exec fallback",
    )
    args = parser.parse_args()

    backend = _resolve_backend(
        args.use_docker, host=args.host, compose_service=args.compose_service
    )
    temp_db = f"{args.db}_restore_verify_{int(time.time())}"
    source_url = f"postgresql+psycopg://{args.user}:{args.password}@{args.host}:{args.port}/{args.db}"
    temp_url = f"postgresql+psycopg://{args.user}:{args.password}@{args.host}:{args.port}/{temp_db}"

    with tempfile.TemporaryDirectory(prefix="ap0086_backup_") as tmp_dir:
        dump_path = Path(tmp_dir) / "backup.sql"
        try:
            print(f"[backup-verify] Backend={backend} source={args.db} temp_db={temp_db}")
            source_counts = _collect_row_counts(source_url)
            print(f"[backup-verify] Source row counts: {source_counts}")

            _dump_db(
                backend,
                host=args.host,
                port=args.port,
                user=args.user,
                password=args.password,
                db_name=args.db,
                compose_service=args.compose_service,
                dump_path=dump_path,
            )
            print(f"[backup-verify] Dumped {dump_path.stat().st_size} bytes to {dump_path.name}")

            _exec_psql(
                backend,
                host=args.host,
                port=args.port,
                user=args.user,
                password=args.password,
                db_name="postgres",
                compose_service=args.compose_service,
                sql=f'CREATE DATABASE "{temp_db}";',
            )
            _exec_psql(
                backend,
                host=args.host,
                port=args.port,
                user=args.user,
                password=args.password,
                db_name=temp_db,
                compose_service=args.compose_service,
                sql_file=dump_path,
            )

            restored_counts = _collect_row_counts(temp_url)
            print(f"[backup-verify] Restored row counts: {restored_counts}")

            if source_counts != restored_counts:
                raise RuntimeError(
                    f"Row count mismatch! source={source_counts} vs restored={restored_counts}"
                )

            cur_rev, head_rev = _verify_alembic_head(temp_url)
            print(f"[backup-verify] Alembic verified: current={cur_rev} == head={head_rev}")
            print("[backup-verify] SUCCESS: backup/restore verification passed.")
            return 0
        finally:
            try:
                _exec_psql(
                    backend,
                    host=args.host,
                    port=args.port,
                    user=args.user,
                    password=args.password,
                    db_name="postgres",
                    compose_service=args.compose_service,
                    sql=(
                        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        f"WHERE datname = '{temp_db}' AND pid <> pg_backend_pid();"
                    ),
                )
            except Exception:
                pass
            try:
                _exec_psql(
                    backend,
                    host=args.host,
                    port=args.port,
                    user=args.user,
                    password=args.password,
                    db_name="postgres",
                    compose_service=args.compose_service,
                    sql=f'DROP DATABASE IF EXISTS "{temp_db}";',
                )
            except Exception as exc:
                print(f"[backup-verify] Warning: failed dropping {temp_db}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
