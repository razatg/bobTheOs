"""Bob records what plugin runs write and clears what is old, only when asked (server.cleanup): never settings or
logs, never a folder a run is working on, and with --dry-run nothing at all."""

import contextlib
import io
import os
import sqlite3
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from kernel.runtime import data_log
from server import cleanup
from server.models import Store

OLD = time.time() - 40 * 86400


def _age(path: Path) -> None:
    os.utime(path, (OLD, OLD))


class CleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = str(self.root / "metadata.sqlite3")
        Store(self.db).close()
        self.state = self.root / "state"
        self.account = self.state / "resources" / "c1" / "r1"
        self.data = self.account / "data"
        self.data.mkdir(parents=True)

    def run_plugin(self, files: dict[str, str], command: str = "fetch") -> None:
        """A run that writes `files` in the data folder, watched as run_command watches it."""
        with data_log.watching(self.data, "ads", command, "run1", self.db, "c1"):
            for name, text in files.items():
                (self.data / name).parent.mkdir(parents=True, exist_ok=True)
                (self.data / name).write_text(text)

    def rows(self) -> dict[str, str]:
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            return dict(db.execute("SELECT path, status FROM data_files"))

    def clear(self, dry_run: bool = False) -> list[str]:
        return cleanup.clear(self.db, self.state, 30, dry_run).lines({"c1": "Acme"}, "deleted")

    def test_a_run_records_what_it_wrote_but_never_settings_or_logs(self):
        (self.data / "kept.csv").write_text("before the run")             # untouched by the run: not recorded
        self.run_plugin({"raw/a.csv": "1", ".bob/profile.json": "{}", "logs/pull-log.jsonl": "{}",
                         "notes.log": "x"})
        self.assertEqual(self.rows(), {"raw/a.csv": "kept"})
        self.run_plugin({"kept.csv": "rewritten"})                         # a change is recorded too
        self.assertEqual(self.rows(), {"raw/a.csv": "kept", "kept.csv": "kept"})

    def test_old_data_goes_and_its_record_says_so_while_recent_data_settings_and_logs_stay(self):
        self.run_plugin({"raw/old.csv": "o" * 1000, "raw/new.csv": "n", ".bob/profile.json": "{}",
                         "logs/pull-log.jsonl": "{}"})
        _age(self.data / "raw/old.csv")
        _age(self.data / ".bob/profile.json")
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE data_files SET written_at='2026-01-01T00:00:00+00:00' WHERE path='raw/old.csv'")
        self.assertEqual(self.clear(dry_run=True), ["Acme · ads · 1 file · 0.0 MB deleted"])
        self.assertTrue((self.data / "raw/old.csv").exists())              # a dry run deletes nothing
        self.clear()
        self.assertFalse((self.data / "raw/old.csv").exists())
        self.assertTrue((self.data / "raw/new.csv").exists())
        self.assertTrue((self.data / ".bob/profile.json").exists())        # old, but a setting
        self.assertTrue((self.data / "logs/pull-log.jsonl").exists())
        self.assertEqual(self.rows(), {"raw/old.csv": "deleted", "raw/new.csv": "kept"})
        self.run_plugin({"raw/old.csv": "pulled again"})                    # fetched again: kept again
        self.assertEqual(self.rows()["raw/old.csv"], "kept")

    def test_a_folder_a_run_is_working_on_is_left_alone(self):
        self.run_plugin({"raw/old.csv": "o"})
        _age(self.data / "raw/old.csv")
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE data_files SET written_at='2026-01-01T00:00:00+00:00'")
        with data_log.watching(self.data, "ads", "aggregate", "run2", self.db, "c1"):
            self.assertEqual(self.clear(), ["Nothing to clear."])
        self.assertTrue((self.data / "raw/old.csv").exists())

    def test_old_run_results_and_idle_conversations_workspaces_go_but_not_one_with_a_job_going(self):
        results = self.account / "results" / "run1"
        results.mkdir(parents=True)
        (results / "out.json").write_text("{}")
        for path in (results / "out.json", results):
            _age(path)
        store = Store(self.db)
        store.run("INSERT INTO client_instances (id,slug,display_name,worker_ref,created_at) VALUES ('c1','a','Acme','c1','x')")
        store.run("INSERT INTO users (id,email_or_identifier,password_hash,created_at) VALUES ('u1','u','x','x')")
        for conversation, workspace, job in (("idle", "w1", None), ("busy", "w2", "running")):
            store.run("INSERT INTO conversations (id,user_id,client_instance_id,workspace_id,created_at,last_activity_at) "
                      "VALUES (?,?,?,?,?,?)", (conversation, "u1", "c1", workspace, "2026-01-01", "2026-01-01"))
            (self.state / "runtime" / "conversations" / workspace / "workspace").mkdir(parents=True)
            if job:
                store.run("INSERT INTO messages (id,conversation_id,role,content,created_at) VALUES ('m','busy','user','x','x')")
                store.run("INSERT INTO jobs (id,conversation_id,message_id,status,created_at) VALUES ('j','busy','m',?,'x')", (job,))
        store.close()
        cleared = self.clear()
        self.assertIn("Acme · chat workspaces · 1 folder · 0.0 MB deleted", cleared)
        self.assertIn("Acme · run results · 1 folder · 0.0 MB deleted", cleared)
        self.assertFalse(results.exists())
        self.assertFalse((self.state / "runtime" / "conversations" / "w1").exists())
        self.assertTrue((self.state / "runtime" / "conversations" / "w2").exists())

    def test_data_from_before_bob_recorded_it_is_cleared_by_its_own_age(self):
        store = Store(self.db)
        store.run("INSERT INTO client_instances (id,slug,display_name,worker_ref,created_at) VALUES ('c1','a','Acme','c1','x')")
        store.run("INSERT INTO resources (id,client_instance_id,package_name,name,created_by,created_at) "
                  "VALUES ('r1','c1','google-ads','Main','u','x')")
        store.close()
        for name in ("raw/old.csv", "raw/new.csv", ".bob/profile.json"):
            (self.data / name).parent.mkdir(parents=True, exist_ok=True)
            (self.data / name).write_text("x")
        _age(self.data / "raw/old.csv")
        _age(self.data / ".bob/profile.json")
        self.assertEqual(self.clear(), ["Acme · google-ads · 1 file · 0.0 MB deleted"])
        self.assertEqual(sorted(p.relative_to(self.data).as_posix() for p in self.data.rglob("*") if p.is_file()),
                         [".bob/profile.json", "raw/new.csv"])

    def test_the_command_needs_days_and_bobs_paths(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cleanup.main(["--days", "0"])
        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {"BOB_METADATA_DB": self.db, "BOB_STATE_ROOT": str(self.state)}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(cleanup.main(["--days", "30", "--dry-run"]), 0)
        self.assertIn("Nothing to clear.", out.getvalue())


class StorageCardTests(unittest.TestCase):
    """The Admin dashboard's STORAGE card shows old downloaded data and clears it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        env = unittest.mock.patch.dict(os.environ, {
            "BOB_METADATA_DB": str(base / "metadata.sqlite3"), "BOB_STATE_ROOT": str(base / "state"),
            "BOB_SECRET_ROOT": str(base / "secrets"), "ADMIN_BOOTSTRAP_SECRET": "test-bootstrap",
            "ADMIN_IDENTIFIER": "", "ADMIN_PASSWORD": ""})
        env.start()
        self.addCleanup(env.stop)
        from fastapi.testclient import TestClient
        from server import app as gateway
        state = unittest.mock.patch.object(gateway, "STATE_ROOT", base / "state")
        state.start()
        self.addCleanup(state.stop)
        self.client = TestClient(gateway.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        r = self.client.post("/auth/bootstrap", json={"secret": "test-bootstrap", "identifier": "admin",
                                                       "password": "a-secure-password", "client_name": "Test"})
        self.h = {"X-CSRF-Token": r.json()["csrf"]}
        self.results = base / "state" / "resources" / "c1" / "r1" / "results"
        for run, size in (("old", 3000), ("new", 10)):
            (self.results / run).mkdir(parents=True)
            (self.results / run / "out.csv").write_text("x" * size)
        _age(self.results / "old" / "out.csv")
        _age(self.results / "old")

    def test_it_shows_only_old_data_and_clear_removes_only_that(self):
        card = self.client.get("/api/admin/storage", headers=self.h).json()
        self.assertEqual((card["old_data"], card["days"]), (3000, 30))
        self.assertGreater(card["total"], card["used"])
        self.assertTrue((self.results / "old").exists())                     # looking deletes nothing
        self.assertEqual(self.client.post("/api/admin/storage/clear", headers=self.h).json(), {"freed": 3000, "days": 30})
        self.assertFalse((self.results / "old").exists())
        self.assertTrue((self.results / "new").exists())
        self.assertEqual(self.client.get("/api/admin/storage", headers=self.h).json()["old_data"], 0)

    def test_the_admin_picks_the_age_and_only_7_14_21_or_30_days_are_accepted(self):
        week_old = time.time() - 10 * 86400
        (self.results / "recent").mkdir()
        (self.results / "recent" / "out.csv").write_text("y" * 500)
        os.utime(self.results / "recent" / "out.csv", (week_old, week_old))
        os.utime(self.results / "recent", (week_old, week_old))
        self.assertEqual(self.client.get("/api/admin/storage?days=30", headers=self.h).json()["old_data"], 3000)
        self.assertEqual(self.client.get("/api/admin/storage?days=7", headers=self.h).json()["old_data"], 3500)
        for bad in (0, 1, 20, 365):
            self.assertEqual(self.client.get(f"/api/admin/storage?days={bad}", headers=self.h).status_code, 400)
            self.assertEqual(self.client.post("/api/admin/storage/clear", headers=self.h, json={"days": bad}).status_code, 400)
        self.assertTrue((self.results / "old").exists())                     # a refused age clears nothing
        self.assertEqual(self.client.post("/api/admin/storage/clear", headers=self.h, json={"days": 7}).json(),
                         {"freed": 3500, "days": 7})
        self.assertEqual(sorted(p.name for p in self.results.iterdir()), ["new"])

    def test_only_the_admin_sees_or_clears_it(self):
        self.client.post("/auth/logout", headers=self.h)
        self.assertIn(self.client.get("/api/admin/storage").status_code, (401, 403))
        self.assertIn(self.client.post("/api/admin/storage/clear").status_code, (401, 403))
        self.assertTrue((self.results / "old").exists())


if __name__ == "__main__":
    unittest.main()
