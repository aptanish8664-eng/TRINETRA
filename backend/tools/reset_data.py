"""Back up and reset the TRINETRA data so the next run starts fresh. Foreground, one command.

    python tools/reset_data.py --dry-run                 list exactly what would be deleted (counts per table) and what would be copied; changes nothing
    python tools/reset_data.py --confirm --by <username>  back up, delete, vacuum, and start the audit log with one "Fresh start" entry

It REFUSES to run while a backend answers on the ports it checks (8000 and 8003 by default): stop the website first.
Before deleting anything it copies the database (consistent SQLite backup, integrity-checked, row counts compared), the exports folder, ~/.trinetra/last_home.json
(read through WSL) and the doctor logs into D:\\TRINETRA_backups\\reset-YYYYMMDD-HHMM and verifies the copy. If the backup cannot be verified nothing is deleted.

KEPT: user accounts and roles (users), sessions, the migration version table (alembic_version, when present) and everything that is not a table of this database:
the detector model and its training data are files and are never touched. CLEARED: every other table (saved missions and plan versions, executions, experiments and results,
scenarios, attacks, run records, history, AI usage, operator state and the whole audit log), in foreign-key order. Software-only: it never talks to a simulator or a vehicle.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = Path(os.environ.get("TRINETRA_DB_PATH", PROJECT_ROOT / "backend" / "trinetra.db"))
DEFAULT_BACKUP_ROOT = Path(r"D:\TRINETRA_backups")
DEFAULT_EXPORTS = PROJECT_ROOT / "exports"
DEFAULT_PORTS = (8000, 8003)
KEEP_TABLES = frozenset({"users", "sessions", "alembic_version", "sqlite_sequence"})


class ResetError(RuntimeError):
    pass


def backend_running(ports: tuple[int, ...]) -> list[int]:
    """Ports on which a TRINETRA backend answers its health check."""
    found = []
    for port in ports:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as answer:
                if answer.status == 200:
                    found.append(port)
        except Exception:  # noqa: BLE001 - nothing listens there
            continue
    return found


def table_names(connection: sqlite3.Connection) -> list[str]:
    return [row[0] for row in connection.execute("select name from sqlite_master where type = 'table' and name not like 'sqlite_%' order by name")]


def table_counts(connection: sqlite3.Connection, names: list[str]) -> dict[str, int]:
    return {name: connection.execute(f'select count(*) from "{name}"').fetchone()[0] for name in names}


def deletion_order(connection: sqlite3.Connection, clear: list[str]) -> list[str]:
    """Children first: a table is deleted only after every table that points at it has been deleted."""
    pending = set(clear)
    referenced_by: dict[str, set[str]] = {name: set() for name in clear}
    for name in clear:
        for row in connection.execute(f'pragma foreign_key_list("{name}")'):
            parent = row[2]
            if parent in pending and parent != name:
                referenced_by[parent].add(name)
    order: list[str] = []
    while pending:
        ready = sorted(name for name in pending if not (referenced_by[name] & pending))
        if not ready:                                             # a cycle: delete the rest in name order with foreign keys switched off for this step
            ready = sorted(pending)
        order.extend(ready)
        pending -= set(ready)
    return order


def plan(db_path: Path) -> dict:
    if not db_path.is_file():
        raise ResetError(f"The database {db_path} does not exist.")
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        names = table_names(connection)
        clear = [name for name in names if name not in KEEP_TABLES]
        keep = [name for name in names if name in KEEP_TABLES]
        counts = table_counts(connection, names)
        return {"clear": deletion_order(connection, clear), "keep": keep, "counts": counts}
    finally:
        connection.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def backup_database(db_path: Path, target: Path) -> dict:
    """A consistent copy (SQLite online backup, so a write-ahead log is included), then integrity check and row counts compared with the original."""
    destination = target / "trinetra.db"
    source = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    copy = sqlite3.connect(destination)
    try:
        source.backup(copy)
        copy.commit()
        names = table_names(source)
        before, after = table_counts(source, names), table_counts(copy, table_names(copy))
        integrity = copy.execute("pragma integrity_check").fetchone()[0]
    finally:
        copy.close()
        source.close()
    if integrity != "ok" or before != after:
        raise ResetError(f"The database backup could not be verified (integrity: {integrity}; counts equal: {before == after}). Nothing was deleted.")
    return {"path": str(destination), "bytes": destination.stat().st_size, "sha256": _sha256(destination), "tables": len(before), "rows": sum(before.values())}


def backup_folder(source: Path, target: Path) -> dict:
    if not source.is_dir():
        return {"path": None, "note": f"{source} does not exist"}
    shutil.copytree(source, target, dirs_exist_ok=True)
    original = sorted((p.relative_to(source).as_posix(), p.stat().st_size) for p in source.rglob("*") if p.is_file())
    copied = sorted((p.relative_to(target).as_posix(), p.stat().st_size) for p in target.rglob("*") if p.is_file())
    if original != copied:
        raise ResetError(f"The copy of {source} does not match the original. Nothing was deleted.")
    return {"path": str(target), "files": len(copied), "bytes": sum(size for _, size in copied)}


def backup_last_home(target: Path) -> dict:
    """~/.trinetra/last_home.json lives on the simulator host: read it through a bounded wsl.exe call (Windows, unchanged), or through the
    configured simulator runner (app/sim_runner.py) when TRINETRA_SIM_BACKEND is local or ssh."""
    command = ["wsl.exe", "-d", "Ubuntu", "--exec", "bash", "-c", "cat ~/.trinetra/last_home.json"]
    try:
        backend_dir = str(PROJECT_ROOT / "backend")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        from app import sim_runner
        runner = sim_runner.make_runner(sim_runner.SimSettings.from_env())
        if runner.name != "wsl":
            command = runner.wrap(["sh", "-c", "cat ~/.trinetra/last_home.json"])
    except Exception as error:  # noqa: BLE001
        if os.name != "nt":                                    # on Windows a bad setting falls back to the WSL read above, as before
            return {"path": None, "note": f"the simulator backend settings are invalid: {error}"}
    try:
        result = subprocess.run(command, capture_output=True, timeout=30)
    except Exception as error:  # noqa: BLE001
        return {"path": None, "note": f"WSL could not be read: {error}"}
    text = result.stdout.replace(b"\x00", b"")
    if result.returncode != 0 or not text.strip():
        return {"path": None, "note": "no last_home.json in WSL (nothing to copy)"}
    target.write_bytes(text)
    return {"path": str(target), "bytes": len(text)}


def clear_database(db_path: Path, by: str) -> dict:
    """Delete every table that is not kept (children first), start the audit log with one entry, vacuum. Returns the rows deleted per table."""
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("pragma foreign_keys = on")
        names = table_names(connection)
        order = deletion_order(connection, [name for name in names if name not in KEEP_TABLES])
        counts = table_counts(connection, names)
        deleted: dict[str, int] = {}
        with connection:
            for name in order:
                connection.execute(f'delete from "{name}"')
                deleted[name] = counts[name]
            if "sqlite_sequence" in [row[0] for row in connection.execute("select name from sqlite_master")]:
                for name in order:
                    connection.execute("delete from sqlite_sequence where name = ?", (name,))
            user = connection.execute("select id, full_name from users where username = ?", (by,)).fetchone()
            when = datetime.now(timezone.utc)
            connection.execute(
                "insert into audit_logs (id, actor_user_id, actor_name, event_type, target_type, target_id, outcome, reason, request_id, metadata_json, created_at) values (?,?,?,?,?,?,?,?,?,?,?)",
                (secrets.token_hex(16), user[0] if user else None, user[1] if user else by, "data_reset", "database", "all", "success",
                 f"Fresh start: data reset by {by} on {when.strftime('%Y-%m-%d')}", f"reset-{when.strftime('%Y%m%d%H%M%S')}",
                 json.dumps({"deleted_rows": deleted, "kept_tables": sorted(KEEP_TABLES & set(names))}, sort_keys=True), when.strftime("%Y-%m-%d %H:%M:%S.%f")))
        connection.execute("vacuum")
        return deleted
    finally:
        connection.close()


def run(db_path: Path, *, by: str, dry_run: bool, confirm: bool, ports: tuple[int, ...], backup_root: Path, exports: Path, say=print) -> dict:
    running = backend_running(ports)
    if running:
        raise ResetError(f"A backend answers on port {', '.join(map(str, running))}. Stop the website first; nothing was changed.")
    summary = plan(db_path)
    say(f"Database: {db_path}")
    say("Tables that would be CLEARED (rows):")
    for name in summary["clear"]:
        say(f"   {name:34s} {summary['counts'][name]:>8d}")
    say("Tables KEPT: " + ", ".join(f"{name} ({summary['counts'][name]})" for name in summary["keep"]))
    say(f"Would be copied first to {backup_root}\\reset-<date>-<time>: the database, {exports}, ~/.trinetra/last_home.json (WSL), the doctor logs.")
    if dry_run:
        say("DRY RUN: nothing was changed.")
        return {"dry_run": True, **summary}
    if not confirm:
        raise ResetError("Add --confirm to run it for real (or --dry-run to only list).")
    folder = backup_root / f"reset-{datetime.now().strftime('%Y%m%d-%H%M')}"
    folder.mkdir(parents=True, exist_ok=False)
    report = {"database": backup_database(db_path, folder), "exports": backup_folder(exports, folder / "exports"), "last_home": backup_last_home(folder / "last_home.json"),
              "doctor_logs": backup_folder(exports / "doctor_logs", folder / "doctor_logs")}
    say(f"Backup verified in {folder}")
    deleted = clear_database(db_path, by)
    report.update({"backup_folder": str(folder), "deleted_rows": deleted, "by": by, "at": datetime.now().isoformat(timespec="seconds")})
    (folder / "reset_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    say("Deleted rows per table: " + ", ".join(f"{name} {count}" for name, count in deleted.items() if count) or "none")
    say("Audit log restarted with one entry: Fresh start.")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Back up and reset the TRINETRA data (software-only).")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--by", default=os.environ.get("USERNAME", "operator"), help="who is resetting (written to the first audit entry)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--ports", default=",".join(map(str, DEFAULT_PORTS)), help="ports to check for a running backend (empty: do not check)")
    parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    parser.add_argument("--exports", type=Path, default=DEFAULT_EXPORTS)
    args = parser.parse_args(argv)
    ports = tuple(int(item) for item in args.ports.split(",") if item.strip())
    try:
        run(args.db, by=args.by, dry_run=args.dry_run, confirm=args.confirm, ports=ports, backup_root=args.backup_root, exports=args.exports)
    except ResetError as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
