import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pilot.runtime import IntegrityError, Runtime


FIXTURES = Path(__file__).parent / "fixtures"
IDENTITY = dict(actor_id="operator", account_id="synthetic:desk", session_id="synthetic:session")


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "original.sqlite"
        self.output = self.root / "restored"
        self.runtime = Runtime(self.source)
        self.addCleanup(self.runtime.close)

    def load(self, version, runtime=None):
        runtime = runtime or self.runtime
        rows = json.loads((FIXTURES / f"legacy-ledger-{version}.json").read_text())
        for table, records in rows.items():
            for record in records:
                runtime.db.execute(
                    f"INSERT INTO {table} VALUES ({','.join('?' for _ in record)})",
                    tuple(record.values()))
        return rows["runs"][0]["id"]

    def migrate(self, source=None):
        return subprocess.run(
            [sys.executable, "-m", "pilot.migration", str(source or self.source), str(self.output),
             "--actor", "migration-operator"], capture_output=True, text=True)

    def test_both_historical_runtimes_are_inspectable_and_fenced(self):
        for version in ("v01", "v02"):
            with self.subTest(version=version), tempfile.TemporaryDirectory(dir=self.root) as directory:
                self.output = Path(directory) / "restored"
                # Use the original published rows, including historical sequence numbers.
                source = Path(directory) / "legacy.sqlite"
                with closing(Runtime(source)) as original:
                    rid = self.load(version, original)
                    events = original.events(rid)
                    journal = list(original.db.execute("SELECT * FROM journal"))
                    result = self.migrate(source)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(original.events(rid), events)
                    with self.assertRaises(IntegrityError):
                        original.status(rid)
                with closing(Runtime(self.output / "ledger.sqlite", create=False)) as restored:
                    status = restored.status(rid)
                    self.assertEqual(status["state"], "legacy_quarantine")
                    self.assertEqual(status["effect_status"], "unknown")
                    self.assertEqual(status["allowed_actions"], [])
                    self.assertIsNone(status["approval_actor"])
                    self.assertEqual(restored.events(rid)[:-1], events)
                    self.assertEqual(json.loads(restored.events(rid)[-1]["payload"])["actor_id"],
                                     "migration-operator")
                    for action in (restored.submit, restored.readback, restored.recover, restored.revoke):
                        with self.assertRaises(PermissionError):
                            action(rid, **IDENTITY)
                    with closing(sqlite3.connect(restored.path)) as independent:
                        self.assertEqual(independent.execute("SELECT * FROM journal").fetchall(),
                                         [tuple(row) for row in journal])

    def test_mixed_store_quarantines_executable_sealed_runs_and_refuses_overwrite(self):
        rid = self.load("v02")
        observation = json.loads(self.runtime.db.execute(
            "SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0])["observation"]
        current = self.runtime.create(**IDENTITY, instrument_id=observation["instrument_id"],
                                      observation=observation, lease_until="2099-01-01T00:00:00Z",
                                      deadline="2099-01-01T00:00:00Z")
        preview = self.runtime.preview(current, **IDENTITY)
        self.runtime.approve(current, **IDENTITY, accepted=True, preview_revision=preview["revision"],
                             draft_hash=preview["draft_hash"])
        result = self.migrate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.migrate().returncode, 0)
        self.assertEqual(self.runtime.status(current)["state"], "approved")
        with closing(Runtime(self.output / "ledger.sqlite", create=False)) as copy:
            status = copy.status(current)
            self.assertEqual(status["state"], "uncertain")
            self.assertIsNone(status["approval_actor"])
            self.assertEqual(status["operation_id"], self.runtime.status(current)["operation_id"])
            with self.assertRaises(ValueError):
                copy.submit(current, **IDENTITY)

    def test_unbound_legacy_authority_never_grants_execution_and_corrupt_history_aborts(self):
        rid = self.load("v02")
        raw = self.runtime.db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()[0]
        run = json.loads(raw)
        run["owner_id"] = "changed-owner"
        self.runtime.db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(run), rid))
        result = self.migrate()
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(Runtime(self.output / "ledger.sqlite", create=False)) as copy:
            with self.assertRaises(PermissionError):
                copy.submit(rid, **{**IDENTITY, "actor_id": "changed-owner"})
        self.output = self.root / "corrupt"
        run["draft_hash"] = "broken"
        self.runtime.db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(run), rid))
        self.assertNotEqual(self.migrate().returncode, 0)
        self.assertFalse(self.output.exists())
