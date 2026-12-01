"""Copy a synthetic pilot ledger into a fresh directory and fence restored work."""
import argparse
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from pilot.runtime import (
    IntegrityError, RESTORABLE_STATES, Runtime, canonical, digest, linked_payloads, run_events,
    schema_objects, verify_schema,
)


def quarantine_legacy(runtime, run_id, run, payloads, actor):
    """Retain the historical chain without granting authority to its unsealed fields."""
    if (run.get("id") != run_id or run.get("runtime_version") not in ("0.1.0", "0.2.0")
            or any("snapshot_sha256" in entry for entry in payloads)
            or not str(run.get("account_id", "")).startswith("synthetic:")):
        raise IntegrityError("Unrecognized legacy run")
    last = payloads[-1]
    bound_fields = ("revision", "state", "effect_status", "operation_id", "artifact_hash", "draft_hash")
    if (any(key not in last or key not in run or last[key] != run[key] for key in bound_fields)
            or run["artifact_hash"] != digest(canonical(run["observation"]))
            or run["draft_hash"] != (digest(canonical(run["draft"])) if run["draft"] else None)):
        raise IntegrityError("Legacy event and recorded artifact disagree")
    source_hash = digest(canonical(run["source_receipt"])) if run.get("source_receipt") else None
    receipts = run.get("destination_receipts", [])
    receipts_hash = digest(canonical(receipts)) if receipts or "destination_receipts_hash" in last else None
    if last.get("source_receipt_hash") != source_hash or last.get("destination_receipts_hash") != receipts_hash:
        raise IntegrityError("Legacy receipts disagree with the final event")
    run["legacy_snapshot_sha256"] = digest(canonical(run))
    run["state"] = "legacy_quarantine"
    run["effect_status"] = "unknown"
    run["approval_actor"] = None
    run["allowed_actions"] = []
    with runtime._transaction():
        runtime._write(run, "quarantine_legacy_snapshot", actor)


def fence_copy(staged, actor):
    runtime = Runtime(staged, create=False)
    try:
        if runtime.db.execute("PRAGMA foreign_key_check").fetchone():
            raise IntegrityError("Ledger contains an orphaned record")
        for run_id, raw in runtime.db.execute("SELECT id,data FROM runs ORDER BY id").fetchall():
            run = json.loads(raw)
            payloads = linked_payloads(run_events(runtime.db, run_id))
            if not isinstance(run, dict) or not payloads:
                raise IntegrityError("Missing run history")
            if "snapshot_sha256" not in payloads[-1]:
                quarantine_legacy(runtime, run_id, run, payloads, actor)
            else:
                run = runtime.status(run_id)
                if run["state"] in RESTORABLE_STATES:
                    with runtime._transaction():
                        runtime._quarantine_restored_run(run, actor)
            runtime.status(run_id)
        # Publish a self-contained database with no outstanding WAL frames.
        runtime.db.execute("PRAGMA journal_mode=DELETE")
    finally:
        runtime.close()


def migrate(source, output_directory, actor):
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("A migration operator is required")
    source = Path(source)
    output_directory = Path(output_directory)
    if os.path.lexists(output_directory):
        raise FileExistsError(output_directory)
    with tempfile.TemporaryDirectory(dir=output_directory.parent) as scratch:
        staged = Path(scratch) / "ledger.sqlite"
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(staged)) as target:
                original.backup(target)
                verify_schema(target, schema_objects(target))
                if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise IntegrityError("SQLite integrity check failed")
        fence_copy(staged, actor)
        staged.chmod(0o600)
        output_directory.mkdir(mode=0o700)
        destination = output_directory / "ledger.sqlite"
        try:
            os.link(staged, destination)
        except BaseException:
            output_directory.rmdir()
            raise
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("new_directory", type=Path)
    parser.add_argument("--actor", required=True)
    args = parser.parse_args()
    try:
        print(migrate(args.source, args.new_directory, args.actor))
    except (IntegrityError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        parser.exit(1, f"Could not prepare recovery copy: {exc}\n")


if __name__ == "__main__":
    main()
