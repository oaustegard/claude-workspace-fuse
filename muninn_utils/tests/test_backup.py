"""Tests for muninn_utils.backup's credential checks — no network, no Turso."""
import json
import unittest
from unittest import mock

from muninn_utils import backup, gh_proxy

REAL_PAT = "github_pat_" + "x" * 40
TICKET = "1798720200." + "ab" * 16 + "." + "cd" * 32


class TestCheckTokenLive(unittest.TestCase):
    def test_200_passes(self):
        backup.check_token_live("o/r", lambda p: (200, {"full_name": "o/r"}))

    def test_401_names_github_env(self):
        with self.assertRaises(backup.BackupError) as cm:
            backup.check_token_live("o/r", lambda p: (401, {"message": "Bad credentials"}))
        msg = str(cm.exception)
        self.assertIn("401", msg)
        self.assertIn("GitHub.env", msg)

    def test_other_status_raises(self):
        with self.assertRaises(backup.BackupError) as cm:
            backup.check_token_live("o/r", lambda p: (404, {"message": "Not Found"}))
        self.assertIn("HTTP 404", str(cm.exception))


class TestRunBackupStopsBeforeDump(unittest.TestCase):
    """A revoked token must fail before the full table dump, not after it."""

    def test_revoked_token_skips_dump(self):
        with (
            mock.patch.dict("os.environ", {"GH_TOKEN": REAL_PAT}),
            mock.patch.object(backup, "days_since_last_backup", return_value=8.0),
            mock.patch.object(gh_proxy, "rest",
                              return_value=(401, {"message": "Bad credentials"})),
            mock.patch.object(backup, "dump_tables") as dump,
            self.assertRaises(backup.BackupError),
        ):
            backup.run_backup(store=False)
        dump.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestStageUpload(unittest.TestCase):
    BLOB = b"\x1f\x8b fake gzip"

    def _sha(self):
        import hashlib
        return hashlib.sha256(self.BLOB).hexdigest()

    def test_returns_stage_ref_when_sha_matches(self):
        body = json.dumps({"id": "11111111-2222-3333-4444-555555555555",
                           "sha256": self._sha(), "size": len(self.BLOB)}).encode()
        with mock.patch("urllib.request.urlopen", return_value=_Resp(200, body)):
            ref = backup.stage_upload(self.BLOB, TICKET)
        self.assertEqual(ref, f"@stage:11111111-2222-3333-4444-555555555555:{self._sha()}")

    def test_ticket_is_sent_from_the_whole_reply(self):
        body = json.dumps({"id": "i", "sha256": self._sha()}).encode()
        reply = f"Upload ticket:\n\ncurl -s -H 'x-stage-ticket: {TICKET}' --data-binary @FILE https://w/stage"
        with mock.patch("urllib.request.urlopen", return_value=_Resp(200, body)) as up:
            backup.stage_upload(self.BLOB, reply)
        self.assertEqual(up.call_args[0][0].get_header("X-stage-ticket"), TICKET)

    def test_missing_ticket_never_uploads(self):
        for bad in (None, "", "not a ticket"):
            with (mock.patch("urllib.request.urlopen") as up,
                  self.assertRaises(backup.BackupError) as cm):
                backup.stage_upload(self.BLOB, bad)
            up.assert_not_called()
            self.assertIn("stage-ticket", str(cm.exception))

    def test_refused_ticket_says_how_to_get_one(self):
        with (mock.patch("urllib.request.urlopen",
                         return_value=_Resp(401, b'{"error":"upload ticket expired"}')),
              self.assertRaises(backup.BackupError) as cm):
            backup.stage_upload(self.BLOB, TICKET)
        self.assertIn("expired", str(cm.exception))
        self.assertIn("stage-ticket", str(cm.exception))

    def test_sha_mismatch_raises(self):
        body = json.dumps({"id": "x", "sha256": "0" * 64}).encode()
        with (mock.patch("urllib.request.urlopen", return_value=_Resp(200, body)),
              self.assertRaises(backup.BackupError)):
            backup.stage_upload(self.BLOB, TICKET)

    def test_over_cap_refused_without_upload(self):
        with (mock.patch.object(backup, "STAGE_MAX_BYTES", 4),
              mock.patch("urllib.request.urlopen") as up,
              self.assertRaises(backup.BackupError) as cm):
            backup.stage_upload(self.BLOB, TICKET)
        up.assert_not_called()
        self.assertIn("stage cap", str(cm.exception))

    def test_unreachable_host_names_network(self):
        import urllib.error
        with (mock.patch("urllib.request.urlopen",
                         side_effect=urllib.error.URLError("Forbidden")),
              self.assertRaises(backup.BackupError) as cm):
            backup.stage_upload(self.BLOB, TICKET)
        self.assertIn("network", str(cm.exception))


class TestPrepareAndRecord(unittest.TestCase):
    """The App path needs no GH_TOKEN and records only after the commit."""

    def test_prepare_needs_no_token(self):
        dump = {"memories": {"columns": ["id"], "rows": [{"id": 1}]}}
        with (mock.patch.dict("os.environ", {"GH_TOKEN": "proxy-injected"}),
              mock.patch.object(backup, "days_since_last_backup", return_value=13.0),
              mock.patch.object(backup, "dump_tables", return_value=dump),
              mock.patch.object(backup, "stage_upload", return_value="@stage:i:s")):
            prep = backup.prepare_backup(TICKET)
        self.assertEqual(prep["status"], "staged")
        self.assertEqual(prep["stage_ref"], "@stage:i:s")
        self.assertTrue(prep["path"].startswith("snapshots/muninn-memory-backup-"))
        self.assertIn("memories: 1", prep["message"])

    def test_due_backup_without_ticket_raises_before_dump(self):
        with (mock.patch.object(backup, "days_since_last_backup", return_value=13.0),
              mock.patch.object(backup, "dump_tables") as dump,
              self.assertRaises(backup.BackupError)):
            backup.prepare_backup()
        dump.assert_not_called()

    def test_prepare_skips_inside_cadence(self):
        with (mock.patch.object(backup, "days_since_last_backup", return_value=2.0),
              mock.patch.object(backup, "dump_tables") as dump):
            self.assertEqual(backup.prepare_backup()["status"], "skipped")
        dump.assert_not_called()

    def test_record_refuses_without_commit(self):
        prep = {"status": "staged"}
        with (mock.patch.object(backup, "_store_record") as store,
              self.assertRaises(backup.BackupError)):
            backup.record_backup(prep, "")
        store.assert_not_called()

    def test_record_writes_memory(self):
        prep = {"status": "staged", "name": "n", "repo": "o/r", "path": "snapshots/n",
                "bytes": 10, "counts": {"memories": 1}, "days_since_last": 13.0}
        with mock.patch.object(backup, "_store_record") as store:
            out = backup.record_backup(prep, "abcdef1234")
        store.assert_called_once()
        self.assertEqual(out["commit"], "abcdef1234")
