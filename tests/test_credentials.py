"""B3: Google Ads credentials stay out of conversation folders, and writes check the live grant."""

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kernel.identity import resources as res
from packages.google_ads.tools import google_ads as tools


class LiveGrantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "metadata.sqlite3"
        db = sqlite3.connect(self.db_path)
        db.executescript("""
          CREATE TABLE client_instances (id TEXT PRIMARY KEY);
          CREATE TABLE users (id TEXT PRIMARY KEY, role TEXT);
          CREATE TABLE client_memberships (user_id TEXT, client_instance_id TEXT, status TEXT);
          INSERT INTO client_instances VALUES ('c1');
          INSERT INTO users VALUES ('admin', 'admin'), ('ana', 'member');
          INSERT INTO client_memberships VALUES ('ana', 'c1', 'approved');
        """ + res.SCHEMA + """
          INSERT INTO client_packages VALUES ('c1', 'google-ads', 'test', 'now');
          INSERT INTO resources (id,client_instance_id,package_name,name,external_id,is_active,created_by,created_at)
            VALUES ('acct', 'c1', 'google-ads', 'Demand', '1234567890', 1, 'test', 'now');
          INSERT INTO resource_grants VALUES ('ana', 'acct', 'read_write', 'test', 'now');
        """)
        db.commit()
        db.close()

    def tearDown(self):
        self.tmp.cleanup()

    def sql(self, statement):
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.execute(statement)
            db.commit()

    def permission(self, user="ana", account="123-456-7890"):
        return res.current_permission(self.db_path, user, "c1", "google-ads", account)

    def test_reads_the_grant_as_it_is_now(self):
        self.assertEqual(self.permission(), "read_write")
        self.sql("UPDATE resource_grants SET permission='read'")
        self.assertEqual(self.permission(), "read")
        self.assertEqual(self.permission(user="admin"), "read_write")

    def test_revoked_inactive_switched_off_or_unknown_is_refused(self):
        for statement in ("DELETE FROM resource_grants", "UPDATE resources SET is_active=0",
                          "DELETE FROM client_packages"):
            with self.subTest(statement=statement):
                self.setUp()
                self.sql(statement)
                with self.assertRaises(res.AccessError):
                    self.permission()
        with self.assertRaises(res.AccessError):
            self.permission(account="999")

    def hosted(self, **extra):
        env = {"BOB_METADATA_DB": str(self.db_path), "BOB_SCHEDULE_USER_ID": "ana", "BOB_CLIENT_INSTANCE_ID": "c1",
               "BOB_SELECTED_CUSTOMER_ID": "1234567890", "BOB_ACCOUNT_PERMISSION": "read_write", **extra}
        return mock.patch.dict(os.environ, env, clear=False)

    def test_apply_is_refused_when_the_grant_was_lowered_after_the_job_started(self):
        from kernel.runtime.make_live import MakeLiveError, check_permission
        with self.hosted():
            check_permission(dict(os.environ), "google-ads", "1234567890")
            self.sql("UPDATE resource_grants SET permission='read'")
            with self.assertRaises(MakeLiveError):
                check_permission(dict(os.environ), "google-ads", "1234567890")

    def test_apply_on_another_account_checks_that_account(self):
        from kernel.runtime.make_live import MakeLiveError, check_permission
        self.sql("INSERT INTO resources (id,client_instance_id,package_name,name,external_id,is_active,created_by,"
                 "created_at) VALUES ('other','c1','google-ads','Other','5555555555',1,'test','now')")
        with self.hosted(), self.assertRaises(MakeLiveError):
            check_permission(dict(os.environ), "google-ads", "5555555555")


class NoCredentialCopiesTests(unittest.TestCase):
    def test_hosted_runtime_config_is_never_copied_into_the_account_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "secrets" / "google-ads-ana.yaml"
            config.parent.mkdir()
            config.write_text("refresh_token: x\n")
            profile = {"google_ads_customer_id": "1234567890", "google_ads_read_config_path": str(config)}
            with mock.patch.dict(os.environ, {"BOB_GOOGLE_ADS_RUNTIME_CONFIG": str(config)}), \
                    mock.patch.object(tools, "ACCOUNTS_DIR", Path(tmp) / "accounts"):
                self.assertEqual(tools._normalize_account_config_files(profile), [])
            self.assertFalse((Path(tmp) / "accounts").exists())

    def test_leftover_configs_in_a_conversation_are_removed(self):
        from packages.google_ads.web import remove_conversation_credentials

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            left = [state / ".bob" / "runtime" / "google-ads-ana.yaml",
                    state / ".bob" / "accounts" / "1234567890" / "google-ads-garf.yaml",
                    state / ".bob" / "accounts" / "1234567890" / "profile.json", state / ".bob" / "accounts.json"]
            keep = state / ".bob" / "creative-briefs" / "run-edit.json"   # the conversation's own state stays
            for path in [*left, keep]:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x")
            remove_conversation_credentials(state)
            self.assertEqual([p.exists() for p in left], [False] * 4)
            self.assertTrue(keep.exists())


if __name__ == "__main__":
    unittest.main()
