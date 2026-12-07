import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import transcripts
from archive_queue import project_stamp
from knowledge_writer import KnowledgeError


class HistoricalAcceptanceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="icontext-history-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.host = "codex-cli"
        self.settings = {
            "projects": {str(self.project): {"agents": [self.host], "checkout": project_stamp(self.project)}},
            "transcript_roots": {self.host: [str(self.sessions)]},
        }

    def write_session(self, relative, session_id, *, cwd=None, suffix=b""):
        path = self.sessions / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        metadata = {"type": "session_meta", "payload": {"id": session_id, "cwd": str(cwd or self.project)}}
        path.write_bytes(json.dumps(metadata).encode() + b"\n" + suffix)
        return path

    def scan(self, **kwargs):
        return transcripts.historical(self.settings, self.host, self.project, **kwargs)

    def test_metadata_identity_filter_reports_mixed_failures_without_reading_messages(self):
        expected = self.write_session("opaque-name.jsonl", "selected", suffix=b"unparsed invalid message body\n")
        self.write_session("selected-in-filename.jsonl", "other")
        (self.sessions / "bad.jsonl").write_bytes(b"bad metadata\n")
        (self.sessions / "empty.jsonl").touch()
        missing = self.root / "missing-root"
        self.settings["transcript_roots"][self.host].append(str(missing))

        found, coverage = self.scan(session_id="selected")

        self.assertEqual(found, [("selected", expected)])
        self.assertEqual(coverage["scanned_files"], 4)
        self.assertEqual(coverage["identified_files"], 2)
        self.assertEqual(coverage["matched"], 1)
        self.assertEqual(coverage["project_identity_unknown"], 1)
        self.assertEqual({(Path(item["path"]).name, item["kind"], item["reason"]) for item in coverage["failures"]}, {
            ("bad.jsonl", "transcript", "invalid_transcript_record"),
            ("empty.jsonl", "transcript", "source_identity_missing"),
            ("missing-root", "directory", "directory_missing"),
        })
        self.assertEqual(expected.read_bytes().splitlines()[-1], b"unparsed invalid message body")

    def test_denied_directory_is_reported_and_remaining_files_are_reachable(self):
        denied = self.sessions / "b-denied"
        denied.mkdir()
        marker = denied.stat().st_ino
        expected = self.write_session("c-readable.jsonl", "readable")
        real_scandir = os.scandir

        def scandir(descriptor):
            info = os.fstat(descriptor) if isinstance(descriptor, int) else os.stat(descriptor)
            if info.st_ino == marker:
                raise PermissionError("fixture permission denied")
            return real_scandir(descriptor)

        with mock.patch.object(transcripts.os, "scandir", side_effect=scandir):
            found, coverage = self.scan()

        self.assertEqual(found, [("readable", expected)])
        self.assertEqual(coverage["failures"], [
            {"path": str(denied), "kind": "directory", "reason": "directory_permission_denied"}
        ])
        self.assertEqual(coverage["unreadable"], 1)

    def test_time_filter_duplicate_session_and_cursor_different_batch_types(self):
        old = self.write_session("a-old.jsonl", "old")
        os.utime(old, (1, 1))
        first = self.write_session("b-first.jsonl", "first")
        second_copy = self.write_session("c-copy.jsonl", "first")
        last = self.write_session("d-last.jsonl", "last")
        for path in (first, second_copy, last):
            os.utime(path, (100, 100))
        found, coverage = self.scan(start=50, end=150, limit=2)
        self.assertEqual(found, [("first", first), ("last", last)])
        self.assertEqual(coverage["date_filtered_files"], 1)
        self.assertEqual(coverage["duplicate_files"], 1)
        found, coverage = self.scan(start=50, end=150, limit=1)
        self.assertEqual(found, [("first", first)])
        self.assertEqual(coverage["limit_reason"], "matched_sessions")
        found, later = self.scan(start=50, end=150, limit=3, after=coverage["next_cursor"])
        self.assertEqual(found[-1], ("last", last))
        self.assertFalse(later["limit_reached"])

    def test_sparse_selection_stays_bounded_and_resumes_after_scan_limit(self):
        for index in range(101):
            self.write_session(f"a-{index:04d}.jsonl", f"not-requested-{index}")
        last = self.write_session("z-later.jsonl", "requested")
        found, coverage = self.scan(session_id="requested", limit=1)
        self.assertFalse(found)
        self.assertEqual(coverage["limit_reason"], "examined_entries")
        self.assertEqual(coverage["examined_entries"], 100)
        found, coverage = self.scan(session_id="requested", limit=1, after=coverage["next_cursor"])
        self.assertEqual(found, [("requested", last)])
        self.assertFalse(coverage["limit_reached"])

    def test_stale_project_authorization_stops_before_scanning(self):
        self.settings["projects"][str(self.project)]["checkout"] = {}
        with mock.patch.object(transcripts.os, "scandir") as scan:
            with self.assertRaises(KnowledgeError):
                self.scan()
        scan.assert_not_called()

    def test_outside_directory_link_is_reported_without_enumerating_its_contents(self):
        external = self.root / "external"
        external.mkdir()
        private = external / "private.jsonl"
        private.write_bytes(b"private")
        linked = self.sessions / "linked"
        linked.symlink_to(external, target_is_directory=True)
        found, coverage = self.scan()
        self.assertFalse(found)
        self.assertEqual(coverage["scanned_files"], 0)
        self.assertEqual(coverage["failures"], [
            {"path": str(linked), "kind": "path", "reason": "symlink_not_scanned"},
        ])
        self.assertEqual(private.read_bytes(), b"private")


if __name__ == "__main__":
    unittest.main()
